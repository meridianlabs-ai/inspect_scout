import asyncio
import json
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from logging import getLogger
from typing import Any, Literal

import pandas as pd
from inspect_ai._util._async import run_coroutine
from inspect_ai._util.json import to_json_str_safe
from inspect_ai.log import expand_events
from upath import UPath

from ._query import Column
from ._recorder.factory import scan_recorder_type_for_location
from ._recorder.file import LazyScannerMapping, _cast_value_column
from ._recorder.recorder import (
    ScanResultsArrow,
    ScanResultsDB,
    ScanResultsDF,
    Status,
)
from ._transcript.factory import _location_type, transcripts_from
from ._transcript.json.reducer import (
    ATTACHMENT_PREFIX,
    ATTACHMENT_PREFIX_LEN,
    ATTACHMENT_REF_LEN,
)
from ._transcript.types import Transcript, TranscriptContent
from ._transcript.util import filter_transcript
from ._validation.validate import is_positive_value

logger = getLogger(__name__)


def _cell(row: "Mapping[str, Any] | pd.Series[Any]", column: str) -> Any:
    """A row's value, reading the NA or NaN a DataFrame row holds for NULL as None."""
    value = row.get(column)
    return None if pd.api.types.is_scalar(value) and pd.isna(value) else value


def resolve_input_reference(
    row: "Mapping[str, Any] | pd.Series[Any]", transcripts: str | None = None
) -> Transcript:
    """Resolve a reference result row back into the transcript the scanner saw.

    Re-reads the transcript from `transcript_source_uri`, selecting the sample
    by `transcript_id` (the sample uuid) and applying the content filters in
    `input_content`. A NULL `input_content` resolves to full content; filters
    that are all `null` resolve to an empty transcript, as the scan saw it.
    The row must have the `input_content` column, NULL or not.
    The transcript is read as the source stores it, without any change a
    scanner made to it in memory.
    A transcript yielded by a custom loader is recorded as a copy, so its row
    is not a reference. The exception is one too large to store inline: its
    row resolves to the source transcript, not the item the loader yielded.

    Args:
        row: A result row: a mapping of column name to value, or a row of a
            data frame.
        transcripts: Transcripts location to resolve from instead of the
            row's `transcript_source_uri`. Pass the scan's transcripts
            database location when the scan read a transcript database:
            there `transcript_source_uri` is the transcript's original
            source (e.g. the `.eval` it was imported from), which may have
            moved or not be readable as a transcripts location at all.
            When the location holds `transcript_id` in more than one source
            (an eval-set retry log carries completed samples forward under
            their uuids), the one whose `source_uri` equals the row's
            `transcript_source_uri` is read.

    Raises:
        ValueError: If `row` is not a reference row (`input_storage !=
            "reference"`), the row has no `transcript_id` or
            `transcript_source_uri` to resolve from, the row has no
            `input_content` column (e.g. the query that produced it left
            the column out) or holds anything there but the stored JSON
            string or NULL, or `transcript_id` is not found in the source
            (e.g. the source was replaced since the scan ran; a process that
            opened that eval log before it was replaced still reads it
            through its cached index, so there the read fails with a decode
            error or returns the replacement's content instead; or the
            source is a local transcript database location that does not
            exist, which is not created), or `transcript_id` is in several
            sources at the location and the row's `transcript_source_uri` is
            not exactly one of them. Genuine read errors from the source
            (missing log file, credentials, etc.) propagate as themselves.
    """
    return run_coroutine(resolve_input_reference_async(row, transcripts))


async def resolve_input_reference_async(
    row: "Mapping[str, Any] | pd.Series[Any]", transcripts: str | None = None
) -> Transcript:
    """Resolve a reference result row back into the transcript the scanner saw.

    Re-reads the transcript from `transcript_source_uri`, selecting the sample
    by `transcript_id` (the sample uuid) and applying the content filters in
    `input_content`. A NULL `input_content` resolves to full content; filters
    that are all `null` resolve to an empty transcript, as the scan saw it.
    The row must have the `input_content` column, NULL or not.
    The transcript is read as the source stores it, without any change a
    scanner made to it in memory.
    A transcript yielded by a custom loader is recorded as a copy, so its row
    is not a reference. The exception is one too large to store inline: its
    row resolves to the source transcript, not the item the loader yielded.

    Args:
        row: A result row: a mapping of column name to value, or a row of a
            data frame.
        transcripts: Transcripts location to resolve from instead of the
            row's `transcript_source_uri`. Pass the scan's transcripts
            database location when the scan read a transcript database:
            there `transcript_source_uri` is the transcript's original
            source (e.g. the `.eval` it was imported from), which may have
            moved or not be readable as a transcripts location at all.
            When the location holds `transcript_id` in more than one source
            (an eval-set retry log carries completed samples forward under
            their uuids), the one whose `source_uri` equals the row's
            `transcript_source_uri` is read.

    Raises:
        ValueError: If `row` is not a reference row (`input_storage !=
            "reference"`), the row has no `transcript_id` or
            `transcript_source_uri` to resolve from, the row has no
            `input_content` column (e.g. the query that produced it left
            the column out) or holds anything there but the stored JSON
            string or NULL, or `transcript_id` is not found in the source
            (e.g. the source was replaced since the scan ran; a process that
            opened that eval log before it was replaced still reads it
            through its cached index, so there the read fails with a decode
            error or returns the replacement's content instead; or the
            source is a local transcript database location that does not
            exist, which is not created), or `transcript_id` is in several
            sources at the location and the row's `transcript_source_uri` is
            not exactly one of them. Genuine read errors from the source
            (missing log file, credentials, etc.) propagate as themselves.
    """
    if _cell(row, "input_storage") != "reference":
        raise ValueError("row is not a reference (input_storage != 'reference')")
    source_uri = transcripts or _cell(row, "transcript_source_uri")
    if not source_uri:
        raise ValueError("reference row has no transcript_source_uri to resolve from")
    transcript_id = _cell(row, "transcript_id")
    if not transcript_id:
        raise ValueError("reference row has no transcript_id to resolve from")
    if "input_content" not in row:
        # Not NULL: without the filters, full content would be more than the
        # scanner read.
        raise ValueError(
            "reference row has no input_content column, so the content the "
            "scanner read is unknown. Select input_content in the query that "
            "produced the row (the results functions return it unless "
            "exclude_columns names it)."
        )
    content_json = _cell(row, "input_content")
    if isinstance(content_json, str) and content_json:
        content = TranscriptContent.from_json(content_json)
    elif content_json is None:
        content = TranscriptContent(messages="all", events="all", timeline="all")
    else:
        # Not NULL either: full content would be more than the scanner read.
        # The type, not the value: repr() of a deeply nested value can exceed
        # the recursion limit. The one string that gets here is the empty one.
        got = "''" if isinstance(content_json, str) else type(content_json).__name__
        raise ValueError(
            "reference row's input_content is neither a JSON string nor NULL "
            f"(got {got}), so the content the scanner read is unknown. Pass "
            "the column's value as stored."
        )
    location = str(source_uri)
    source = transcripts_from(location).where(Column("transcript_id") == transcript_id)
    # A database reader creates a local location that does not exist. (A
    # missing log raises FileNotFoundError when it is read.)
    path = UPath(location)
    if (
        path.protocol in ("", "file", "local")
        and not path.exists()
        and _location_type(location) == "database"
    ):
        raise ValueError(
            f"transcript {transcript_id} not found in {source_uri} "
            "(the path does not exist)"
        )
    async with source.reader() as reader:
        # Read the index to its end: an index left open is closed later by
        # the garbage collector, in some other task.
        infos = [info async for info in reader.index()]
        if not infos:
            raise ValueError(
                f"transcript {transcript_id} not found in {source_uri} "
                "(the source may have been replaced)"
            )
        if len(infos) > 1:
            # Several sources at the location hold the id (an eval-set retry
            # log carries completed samples forward): read the row's own, and
            # never another one in its place.
            row_uri = _cell(row, "transcript_source_uri")
            own = [info for info in infos if row_uri and info.source_uri == row_uri]
            if len(own) != 1:
                sources = ", ".join(str(info.source_uri) for info in infos)
                raise ValueError(
                    f"transcript {transcript_id} is in several sources at "
                    f"{source_uri}: {sources}. The row's transcript_source_uri "
                    f"({row_uri!r}) does not single one of them out; pass a "
                    "narrower transcripts location."
                )
            infos = own
        # A read can return more than `content` asks for (an eval log's
        # stored timelines); the scan filtered that out.
        return filter_transcript(await reader.read(infos[0], content), content)


def scan_status(scan_location: str) -> Status:
    """Status of scan.

    Args:
        scan_location: Location to get status for (e.g. directory or s3 bucket)

    Returns:
        ScanStatus: Status of scan (spec, summary, errors, etc.)
    """
    return run_coroutine(scan_status_async(scan_location))


async def scan_status_async(scan_location: str) -> Status:
    """Status of scan.

    Args:
        scan_location: Location to get status for (e.g. directory or s3 bucket)

    Returns:
        ScanStatus: Status of scan (spec, summary, errors, etc.)
    """
    recorder = scan_recorder_type_for_location(scan_location)
    return await recorder.status(scan_location)


def scan_results_arrow(
    scan_location: str,
) -> ScanResultsArrow:
    """Scan results as Arrow.

    Args:
        scan_location: Location of scan (e.g. directory or s3 bucket).

    Returns:
        ScanResultsArrow: Results as Arrow record batches.
    """
    return run_coroutine(scan_results_arrow_async(scan_location))


async def scan_results_arrow_async(scan_location: str) -> ScanResultsArrow:
    """Scan results as Arrow.

    Args:
        scan_location: Location of scan (e.g. directory or s3 bucket).

    Returns:
        ScanResultsArrow: Results as Arrow record batches.
    """
    recorder = scan_recorder_type_for_location(scan_location)
    return await recorder.results_arrow(scan_location)


def scan_results_df(
    scan_location: str,
    *,
    scanner: str | None = None,
    rows: Literal["results", "transcripts"] = "results",
    exclude_columns: Sequence[str] | None = None,
) -> ScanResultsDF:
    """Scan results as Pandas data frames.

    Args:
        scan_location: Location of scan (e.g. directory or s3 bucket).
        scanner: Scanner name (defaults to all scanners).
        rows: Row granularity. Specify "results" to yield a row for each scanner result
            (potentially multiple per transcript); Specify "transcript" to yield a row
            for each transcript (in which case multiple results will be packed
            into the `value` field as a JSON list of `Result`).
        exclude_columns: Column names to exclude when reading parquet files.
            Defaults to `None`, which excludes the heavy columns (`input`,
            `input_data`, and `scan_events`, available as `HEAVY_COLUMNS`)
            that dominate file size and memory usage. Pass `[]` to include
            all columns, or an explicit sequence to exclude exactly those
            columns. Use `scan_results_arrow()` field
            accessors for per-row access to heavy columns.

    Returns:
         ScanResults: Results as pandas data frames.
    """
    return run_coroutine(
        scan_results_df_async(
            scan_location, scanner=scanner, rows=rows, exclude_columns=exclude_columns
        )
    )


async def scan_results_df_async(
    scan_location: str,
    *,
    scanner: str | None = None,
    rows: Literal["results", "transcripts"] = "results",
    exclude_columns: Sequence[str] | None = None,
) -> ScanResultsDF:
    """Scan results as Pandas data frames.

    Args:
        scan_location: Location of scan (e.g. directory or s3 bucket).
        scanner: Scanner name (defaults to all scanners).
        rows: Row granularity. Specify "results" to yield a row for each scanner result
            (potentially multiple per transcript); Specify "transcript" to yield a row
            for each transcript (in which case multiple results will be packed
            into the `value` field as a JSON list of `Result`).
        exclude_columns: Column names to exclude when reading parquet files.
            Defaults to `None`, which excludes the heavy columns (`input`,
            `input_data`, and `scan_events`, available as `HEAVY_COLUMNS`)
            that dominate file size and memory usage. Pass `[]` to include
            all columns, or an explicit sequence to exclude exactly those
            columns. Use `scan_results_arrow()` field
            accessors for per-row access to heavy columns.

    Returns:
         ScanResults: Results as Pandas data frames.
    """
    recorder = scan_recorder_type_for_location(scan_location)
    results = await recorder.results_df(
        scan_location, scanner=scanner, exclude_columns=exclude_columns
    )

    # Always expand condensed event refs (storage optimization, not consumer-visible)
    if rows == "results":
        transformer = lambda df: _expand_resultset_rows(_expand_events_in_df(df))  # noqa: E731
    else:
        transformer = _expand_events_in_df

    scanners = LazyScannerMapping(
        scanner_names=list(results.scanners.keys()),
        loader=lambda name: results.scanners[name],
        transformer=transformer,
    )
    return ScanResultsDF(
        complete=results.complete,
        spec=results.spec,
        location=results.location,
        summary=results.summary,
        errors=results.errors,
        scanners=scanners,
    )


def scan_results_batches(
    scan_location: str,
    scanner: str,
    *,
    batch_size: int = 1024,
    exclude_columns: Sequence[str] | None = None,
    rows: Literal["results", "transcripts"] = "results",
) -> Iterator[pd.DataFrame]:
    """Stream a scanner's results as pandas DataFrame batches.

    Concatenating all batches yields the same rows as
    `scan_results_df(scan_location, scanner=scanner, rows=rows)`, but memory
    remains bounded by `batch_size` rather than scaling with the size of the
    scanner's results. This holds for local paths and for cloud locations
    PyArrow can read natively (`s3://`, `gs://`, `abfs://`), which are read
    with HTTP range requests. Remote protocols PyArrow has no native
    filesystem for (e.g. `az://`) are the exception: the parquet file is
    downloaded in full before batching, so memory scales with file size.

    Note that batches are produced with synchronous parquet I/O. To consume
    from async code, drive the iterator from a worker thread or use
    `scan_results_batches_async()`.

    Args:
        scan_location: Location of scan (e.g. directory or s3 bucket).
        scanner: Scanner name.
        batch_size: Maximum number of parquet rows read per batch (note that
            resultset expansion can yield more than `batch_size` rows per batch).
        exclude_columns: Column names to exclude when reading parquet files.
            Defaults to `None`, which excludes the heavy columns (`input`,
            `input_data`, and `scan_events`, available as `HEAVY_COLUMNS`)
            that dominate file size and memory usage. Pass `[]` to include
            all columns, or an explicit sequence to exclude exactly those
            columns. Use `scan_results_arrow()` field
            accessors for per-row access to heavy columns.
        rows: Row granularity. Specify "results" to yield a row for each scanner result
            (potentially multiple per transcript); Specify "transcript" to yield a row
            for each transcript (in which case multiple results will be packed
            into the `value` field as a JSON list of `Result`).

    Yields:
        DataFrames of (up to expansion) `batch_size` result rows.
    """
    recorder = scan_recorder_type_for_location(scan_location)
    results = recorder.results_batches(
        scan_location, scanner, batch_size=batch_size, exclude_columns=exclude_columns
    )

    # same transformations (and order) as scan_results_df(), with file-scoped
    # decisions supplied by the recorder's pre-pass
    for df in results.batches:
        df = _expand_events_in_df(df)
        if rows == "results":
            df = _expand_resultset_rows(
                df, value_types_uniform=results.resultset_value_types_uniform
            )
        yield df


async def scan_results_batches_async(
    scan_location: str,
    scanner: str,
    *,
    batch_size: int = 1024,
    exclude_columns: Sequence[str] | None = None,
    rows: Literal["results", "transcripts"] = "results",
) -> AsyncIterator[pd.DataFrame]:
    """Stream a scanner's results as pandas DataFrame batches.

    Async variant of `scan_results_batches()`: each batch (synchronous parquet
    I/O and pandas conversion) is pulled in a worker thread so the event loop
    is not blocked.

    Args:
        scan_location: Location of scan (e.g. directory or s3 bucket).
        scanner: Scanner name.
        batch_size: Maximum number of parquet rows read per batch (note that
            resultset expansion can yield more than `batch_size` rows per batch).
        exclude_columns: Column names to exclude when reading parquet files.
            Defaults to `None`, which excludes the heavy columns (`input`,
            `input_data`, and `scan_events`, available as `HEAVY_COLUMNS`)
            that dominate file size and memory usage. Pass `[]` to include
            all columns, or an explicit sequence to exclude exactly those
            columns. Use `scan_results_arrow()` field
            accessors for per-row access to heavy columns.
        rows: Row granularity. Specify "results" to yield a row for each scanner result
            (potentially multiple per transcript); Specify "transcript" to yield a row
            for each transcript (in which case multiple results will be packed
            into the `value` field as a JSON list of `Result`).

    Yields:
        DataFrames of (up to expansion) `batch_size` result rows.
    """
    batches = scan_results_batches(
        scan_location,
        scanner,
        batch_size=batch_size,
        exclude_columns=exclude_columns,
        rows=rows,
    )
    while True:
        batch = await asyncio.to_thread(next, batches, None)
        if batch is None:
            return
        yield batch


def scan_results_db(
    scan_location: str,
    *,
    rows: Literal["results", "transcripts"] = "results",
) -> ScanResultsDB:
    """Scan results as DuckDB database.

    Args:
        scan_location: Location of scan (e.g. directory or s3 bucket).
        rows: Row granularity. Specify "results" to yield a row for each scanner result
            (potentially multiple per transcript); Specify "transcript" to yield a row
            for each transcript (in which case multiple results (if any) will be packed
            into the `value` field as a JSON list of `Result`).

    Returns:
        ScanResultsDB: Results as DuckDB database.
    """
    return run_coroutine(scan_results_db_async(scan_location, rows=rows))


async def scan_results_db_async(
    scan_location: str,
    *,
    rows: Literal["results", "transcripts"] = "results",
) -> ScanResultsDB:
    """Scan results as DuckDB database.

    Args:
        scan_location: Location of scan (e.g. directory or s3 bucket).
        rows: Row granularity. Specify "results" to yield a row for each scanner result
            (potentially multiple per transcript); Specify "transcript" to yield a row
            for each transcript (in which case multiple results (if any) will be packed
            into the `value` field as a JSON list of `Result`).

    Returns:
        ScanResultsDB: Results as DuckDB database.
    """
    recorder = scan_recorder_type_for_location(scan_location)
    return await recorder.results_db(scan_location, rows=rows)


def remove_scan_results(scan_location: str) -> None:
    scan_path = UPath(scan_location)
    if scan_path.exists():
        scan_path.rmdir(recursive=True)


_RESULTSET_INDEX = "_resultset_index"
"""Temporary column tying expanded rows back to their originating resultset row."""


def _parse_json_dict(value: Any) -> dict[str, Any] | None:
    """Parse a value as a JSON object, returning None if it isn't one."""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _handle_label_validation(
    expanded: pd.DataFrame, resultset_rows: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Handle label-based validation for expanded resultset rows.

    This function:
    1. Propagates per-label validation results to individual expanded rows
    2. Creates synthetic rows for missing labels (where expected value is negative)

    Args:
        expanded: DataFrame of expanded result rows
        resultset_rows: Original resultset rows before expansion

    Returns:
        Tuple of (expanded DataFrame with validation, synthetic rows DataFrame)
    """
    # Check if we have validation columns
    if (
        "validation_target" not in resultset_rows.columns
        or "validation_result" not in resultset_rows.columns
    ):
        return expanded, pd.DataFrame()

    # Propagate per-label results to rows whose own validation is label-based
    # (i.e. their validation_target is a JSON dict keyed by label). Only the
    # validation_result column is modified (a whole-row apply would let pandas
    # re-infer dtypes of untouched columns, e.g. object -> bool).
    def assign_label_validation(row: "pd.Series[Any]") -> Any:
        """Validation result for this row based on its label."""
        result = row["validation_result"]
        label = row.get("label")
        if pd.isna(label):
            return result

        if _parse_json_dict(row.get("validation_target")) is None:
            return result

        val_results_dict = _parse_json_dict(result)
        if val_results_dict is not None and label in val_results_dict:
            # Replace overall validation_result with this label's specific result
            return val_results_dict[label]

        return result

    if not expanded.empty:
        expanded["validation_result"] = expanded.apply(assign_label_validation, axis=1)

    # Labels present in each resultset row's own expansion
    present_labels: dict[Any, set[str]] = {}
    if not expanded.empty and "label" in expanded.columns:
        for resultset_index, labels in expanded.groupby(_RESULTSET_INDEX)["label"]:
            present_labels[resultset_index] = set(labels.dropna().unique())

    # Create synthetic rows for each resultset row's missing labels with
    # negative expected values
    synthetic_rows_list: list["pd.Series[Any]"] = []
    for _, resultset_row in resultset_rows.iterrows():
        parsed_target = _parse_json_dict(resultset_row.get("validation_target"))
        if parsed_target is None:
            # Not label-based validation for this row
            continue
        parsed_results = _parse_json_dict(resultset_row.get("validation_result"))
        if parsed_results is None:
            # Label validation always stores a dict result at scan time; if
            # it's absent (e.g. the scan errored), don't synthesize rows for
            # verdicts that were never computed
            continue

        present = present_labels.get(resultset_row[_RESULTSET_INDEX], set())
        missing_labels = set(parsed_target.keys()) - present

        for label in sorted(missing_labels):
            expected_value = parsed_target[label]
            # Only create synthetic row if expected value is negative
            if is_positive_value(expected_value):
                continue

            # Template the synthetic row on this row (its own transcript/case)
            template_row = resultset_row.copy()

            # Set result-specific fields for the synthetic row
            template_row["label"] = label
            template_row["value"] = expected_value
            template_row["value_type"] = (
                "boolean" if isinstance(expected_value, bool) else "null"
            )
            template_row["answer"] = None
            template_row["explanation"] = None
            template_row["metadata"] = json.dumps({})
            template_row["message_references"] = "[]"
            template_row["event_references"] = "[]"
            template_row["uuid"] = None  # Will be assigned by system if needed

            # Set validation result for this synthetic row
            template_row["validation_result"] = parsed_results.get(label, None)
            # Note: validation_target, validation_predicate, validation_split
            # are preserved from template_row (same for all results from the
            # same case)

            template_row["scan_error"] = None
            template_row["scan_error_traceback"] = None
            template_row["scan_error_type"] = None

            # NULL out scan execution fields
            template_row["scan_total_tokens"] = None
            template_row["scan_model_usage"] = None

            synthetic_rows_list.append(template_row)

    synthetic_rows = (
        pd.DataFrame(synthetic_rows_list) if synthetic_rows_list else pd.DataFrame()
    )

    return expanded, synthetic_rows


def _expand_events_in_df(df: pd.DataFrame) -> pd.DataFrame:
    """Expand condensed event refs in the input column, then drop input_data."""
    if (
        "input" not in df.columns
        or "input_data" not in df.columns
        or df["input_data"].isna().all()
    ):
        return df.drop(columns=["input_data"], errors="ignore")

    df = df.copy()
    mask = df["input_data"].notna()

    new_input = df["input"].astype(object).to_list()

    for pos in mask.to_numpy().nonzero()[0]:
        input_json = str(new_input[pos])
        input_data_json = str(df["input_data"].iloc[pos])
        input_type = str(df["input_type"].iloc[pos])

        # One row the installed inspect_ai cannot validate (an event kind
        # newer than this environment, say) must not make the whole file
        # unreadable. The trade: `input_data` is dropped from the frame below,
        # so this row keeps its pool refs with nothing left to resolve them
        # against -- a degraded row rather than no rows at all.
        try:
            attachments = _input_data_attachments(input_data_json)

            if input_type == "transcript":
                transcript = json.loads(input_json)
                events_json = json.dumps(transcript.get("events", []))
                expanded = expand_events(events_json, input_data_json)
                transcript["events"] = [e.model_dump() for e in expanded]
                new_input[pos] = json.dumps(
                    _resolve_attachment_refs(transcript, attachments)
                )
            elif input_type == "events":
                expanded = expand_events(input_json, input_data_json)
                new_input[pos] = json.dumps(
                    _resolve_attachment_refs(
                        [e.model_dump() for e in expanded], attachments
                    )
                )
        except Exception as ex:
            logger.warning(
                "Unable to expand events for input row %d (%s); "
                "returning it in condensed form: %s",
                pos,
                input_type,
                ex,
            )

    df["input"] = pd.Series(new_input, index=df.index, dtype=df["input"].dtype)
    return df.drop(columns=["input_data"])


def _input_data_attachments(input_data_json: str) -> dict[str, str]:
    """The `attachments` lookup table carried inside an `input_data` value.

    The pooled-passthrough record path leaves `attachment://<hash>` refs in
    `input` and ships their contents here. `expand_events` reads only
    `messages`/`calls`, so the refs have to be resolved separately or every
    value inspect_ai chose to externalize (any text over 100 chars) reaches
    the caller as a dangling hash.
    """
    data = json.loads(input_data_json)
    attachments = data.get("attachments") if isinstance(data, dict) else None
    if not isinstance(attachments, dict):
        return {}
    return {k: v for k, v in attachments.items() if isinstance(v, str)}


def _resolve_attachment_refs(value: Any, attachments: dict[str, str]) -> Any:
    """Recursively replace `attachment://<id>` values with their content.

    A ref is the whole string or it is not a ref, as on both load paths:
    `create_attachment` replaces the entire field and inspect_ai reads refs
    back with `startswith`. Unknown ids are left as-is.

    Walks the whole value, metadata included, where the materialized loader
    resolves only messages and events. Deliberate: `condense_sample` writes
    refs nowhere else, and an unknown id is left alone, so the wider walk can
    only differ on a hand-written ref that names a real attachment.
    """
    if not attachments:
        return value
    if isinstance(value, str):
        if len(value) != ATTACHMENT_REF_LEN or not value.startswith(ATTACHMENT_PREFIX):
            return value
        return attachments.get(value[ATTACHMENT_PREFIX_LEN:], value)
    if isinstance(value, dict):
        return {k: _resolve_attachment_refs(v, attachments) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_attachment_refs(v, attachments) for v in value]
    return value


def _expand_resultset_rows(
    df: pd.DataFrame, *, value_types_uniform: bool | None = None
) -> pd.DataFrame:
    """
    Expand rows where value_type == "resultset" into multiple rows.

    For rows with value_type == "resultset", the value field contains a JSON-encoded
    list of Result objects. This function:
    1. Parses the JSON value into a list
    2. Explodes each list element into its own row
    3. Normalizes the Result fields into columns (uuid, label, value, etc.)
    4. Applies type casting to the expanded value column

    Args:
        df: DataFrame potentially containing resultset rows
        value_types_uniform: Whether the expanded result value types are
            uniform. Streaming callers supply this as a file-level decision
            (a batch is a subset of the file, so deciding per batch could
            cast where the whole-file path would not). None (the default)
            decides from this DataFrame.

    Returns:
        DataFrame with resultset rows expanded
    """
    # Check if we have any resultset rows
    if "value_type" not in df.columns or df.empty:
        return df

    has_resultsets = (df["value_type"] == "resultset").any()
    if not has_resultsets:
        return df

    # Split into resultset and non-resultset rows
    resultset_mask = df["value_type"] == "resultset"
    resultset_rows = df[resultset_mask].copy()
    other_rows = df[~resultset_mask].copy()

    # Tag each resultset row so expanded rows can be tied back to it (label
    # validation is scoped per resultset row)
    resultset_rows[_RESULTSET_INDEX] = range(len(resultset_rows))

    # Parse JSON strings in value column to lists. Keep the column object
    # dtype: pandas 3.1 infers an Arrow list type from the parsed lists, and
    # exploding an Arrow list<null> column (every resultset empty) raises
    # ArrowNotImplementedError.
    resultset_rows["value"] = pd.Series(
        [
            json.loads(x) if isinstance(x, str) and x else []
            for x in resultset_rows["value"]
        ],
        index=resultset_rows.index,
        dtype=object,
    )

    # Explode the value column to create one row per Result
    expanded = resultset_rows.explode("value", ignore_index=True)

    # Filter out any empty results (from empty resultsets)
    expanded = expanded[expanded["value"].notna()]

    if expanded.empty:
        # No actual results to expand, but synthetic missing-label rows may
        # still apply (e.g. empty resultsets with negative label expectations)
        _, synthetic_rows = _handle_label_validation(expanded, resultset_rows)
        if synthetic_rows.empty:
            return other_rows.reset_index(drop=True)
        synthetic_rows = synthetic_rows.drop(columns=[_RESULTSET_INDEX])
        return _concat_aligned([other_rows, synthetic_rows])

    # Normalize the Result objects into columns
    # Each Result has: uuid, label, value, type, answer, explanation, metadata
    # Use max_level=1 to prevent deep flattening of nested structures within value
    result_fields = pd.json_normalize(expanded["value"].tolist(), max_level=1)

    # Handle case where value field is an object/dict that got flattened.
    # Even with max_level=1, pd.json_normalize flattens first-level dicts,
    # creating columns like value.confidence, value.message_numbers. Take the
    # value column straight from the parsed Result dicts instead: normalize
    # only reliably produces a plain "value" column when no result in the
    # frame is dict-valued, and when results mix dict and scalar values it
    # leaves the dict rows' "value" as NaN (their contents stranded in the
    # flattened columns), which would otherwise be inferred as "number".
    value_cols = [col for col in result_fields.columns if col.startswith("value.")]
    if value_cols:
        result_fields["value"] = [
            result.get("value") if isinstance(result, dict) else None
            for result in expanded["value"]
        ]
        # Drop the flattened columns now that we've restored value
        result_fields = result_fields.drop(columns=value_cols)

    # Drop the old result-related columns from expanded dataframe
    columns_to_drop = [
        "uuid",
        "label",
        "value",
        "value_type",
        "answer",
        "explanation",
        "metadata",
    ]
    for col in columns_to_drop:
        if col in expanded.columns:
            expanded = expanded.drop(columns=[col])

    # Combine the preserved columns with the normalized result fields
    expanded = pd.concat([expanded.reset_index(drop=True), result_fields], axis=1)

    # Rename 'type' column from Result to 'value_type' and handle missing types
    if "type" in expanded.columns:
        expanded = expanded.rename(columns={"type": "value_type"})

    # Ensure value_type column exists and infer types for missing values
    if "value_type" not in expanded.columns:
        expanded["value_type"] = None

    # Infer value_type from value when not specified
    def infer_value_type(row: pd.Series) -> str:
        vtype = row.get("value_type")
        if pd.notna(vtype):
            return str(vtype)
        value = row.get("value")
        if isinstance(value, bool):
            return "boolean"
        elif isinstance(value, (int, float)):
            return "number"
        elif isinstance(value, str):
            return "string"
        elif isinstance(value, list):
            return "array"
        elif isinstance(value, dict):
            return "object"
        else:
            return "null"

    expanded["value_type"] = expanded.apply(infer_value_type, axis=1)

    # Handle metadata: convert to JSON string and handle None values
    if "metadata" not in expanded.columns:
        expanded["metadata"] = None

    expanded["metadata"] = expanded["metadata"].apply(
        lambda x: (
            json.dumps(x)
            if isinstance(x, dict)
            else (json.dumps({}) if pd.isna(x) else x)
        )
    )

    # Handle references: split by type into message_references and event_references
    if "references" in expanded.columns:
        # Filter references by type (matching ResultReport.to_df_columns logic)
        expanded["message_references"] = expanded["references"].apply(
            lambda refs: (
                to_json_str_safe(
                    [
                        r
                        for r in refs
                        if isinstance(r, dict) and r.get("type") == "message"
                    ]
                )
                if isinstance(refs, list)
                else "[]"
            )
        )
        expanded["event_references"] = expanded["references"].apply(
            lambda refs: (
                to_json_str_safe(
                    [
                        r
                        for r in refs
                        if isinstance(r, dict) and r.get("type") == "event"
                    ]
                )
                if isinstance(refs, list)
                else "[]"
            )
        )
        # Drop the references column as it's been split
        expanded = expanded.drop(columns=["references"])
    else:
        # No references field, set both to empty arrays
        expanded["message_references"] = "[]"
        expanded["event_references"] = "[]"

    # Apply type casting to the value column based on value_type (skipped
    # when a file-level decision says types are mixed overall; when uniform,
    # this frame is a uniform subset so the cast is identical)
    if value_types_uniform is not False:
        expanded = _cast_value_column(expanded)

    # NULL out scan execution fields to avoid incorrect aggregation
    # (these represent the scan execution, not individual results)
    if "scan_total_tokens" in expanded.columns:
        expanded["scan_total_tokens"] = None
    if "scan_model_usage" in expanded.columns:
        expanded["scan_model_usage"] = None

    # Handle label-based validation: propagate per-label results and add synthetic rows
    expanded, synthetic_rows = _handle_label_validation(expanded, resultset_rows)

    # Drop the resultset index now that label validation is done
    expanded = expanded.drop(columns=[_RESULTSET_INDEX])
    if not synthetic_rows.empty:
        synthetic_rows = synthetic_rows.drop(columns=[_RESULTSET_INDEX])

    # Combine with other rows (including synthetic rows)
    return _concat_aligned([other_rows, expanded, synthetic_rows])


def _concat_aligned(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Concatenate DataFrames after aligning columns and dtypes."""
    # Filter out empty DataFrames
    all_rows = [df for df in frames if not df.empty]

    if not all_rows:
        # All dataframes are empty, return an empty dataframe with the right structure
        return pd.DataFrame()

    if len(all_rows) == 1:
        # Only one dataframe, no concatenation needed
        return all_rows[0].reset_index(drop=True)

    # To avoid FutureWarning about all-NA columns affecting dtype inference:
    # The warning occurs when some DataFrames have all-NA values in a column while
    # others have actual values. We need to ensure dtype consistency by inferring
    # the dtype from DataFrames that have values, then explicitly setting that dtype
    # in DataFrames where the column is all-NA.

    # Get union of all columns
    all_columns = list(set().union(*[set(df.columns) for df in all_rows]))

    # For each column, determine the appropriate dtype from non-NA values
    column_dtypes: dict[str, Any] = {}
    for col in all_columns:
        # Find a DataFrame where this column has non-NA values
        for df in all_rows:
            if col in df.columns and df[col].notna().any():
                column_dtypes[col] = df[col].dtype
                break
        # If column is all-NA everywhere, use object dtype
        if col not in column_dtypes:
            column_dtypes[col] = pd.Series(dtype="object").dtype

    # Align all DataFrames to have the same columns with consistent dtypes
    aligned_rows = []
    for df in all_rows:
        df_aligned = df.copy()
        # Add missing columns with the appropriate dtype
        for col in all_columns:
            if col not in df_aligned.columns:
                # Add column with correct dtype
                df_aligned[col] = pd.Series(dtype=column_dtypes[col])
            elif df_aligned[col].isna().all() and col in column_dtypes:
                # All-NA pyarrow column → non-nullable numpy numeric fails on
                # int(pd.NA); fall back to object so concat can handle it.
                try:
                    df_aligned[col] = df_aligned[col].astype(column_dtypes[col])
                except (TypeError, ValueError):
                    df_aligned[col] = df_aligned[col].astype(object)

        aligned_rows.append(df_aligned)

    result_df = pd.concat(aligned_rows, ignore_index=True)

    return result_df
