import functools
import io
import itertools
import json
import os
import secrets
import stat
import tempfile
from collections.abc import AsyncIterator, Generator, Iterator, Mapping
from contextlib import contextmanager
from logging import getLogger
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    Callable,
    Literal,
    NamedTuple,
    Sequence,
    cast,
)
from urllib.parse import quote

import anyio
import anyio.to_thread
import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.fs as pafs
import pyarrow.parquet as pq
from inspect_ai._util._async import tg_collect
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.file import file, filesystem
from inspect_ai._util.json import to_json_str_safe
from pydantic import JsonValue, ValidationError
from typing_extensions import override
from upath import UPath

if TYPE_CHECKING:
    from pyarrow import Scalar

from inspect_scout._recorder.summary import AttemptCounts, Summary

from .._query.sql import quote_identifier
from .._recorder.buffer import (
    ATTEMPT_COLUMNS,
    SCAN_ERRORS,
    SCAN_SUMMARY,
    RecorderBuffer,
    cleanup_buffer_dir,
    count_attempt,
    decode_recorded_value,
    move_older_buffer_files,
    read_buffer_errors,
    read_scan_errors,
    read_scan_summary,
    scanner_table,
)
from .._scanner.result import Error, ResultReport
from .._scanspec import ScanSpec, ScanTranscripts
from .._transcript.types import TranscriptInfo
from .._util._async import as_value
from .._util.duckdb import create_parquet_view, fetch_one, restrict_external_access
from .recorder import (
    ScanRecorder,
    ScanResultsArrow,
    ScanResultsBatches,
    ScanResultsDB,
    ScanResultsDF,
    Status,
    resolve_exclude_columns,
)

SCAN_JSON = "_scan.json"
logger = getLogger(__name__)


class LazyScannerMapping(Mapping[str, pd.DataFrame]):
    """A lazy mapping that loads DataFrames on demand (no caching).

    This class implements the Mapping protocol but defers loading of pandas
    DataFrames until they are actually accessed. Each access loads the
    DataFrame fresh - no caching is performed since DataFrames can be large
    and users can cache themselves if needed.
    """

    def __init__(
        self,
        scanner_names: list[str],
        loader: Callable[[str], pd.DataFrame],
        transformer: Callable[[pd.DataFrame], pd.DataFrame] | None = None,
    ) -> None:
        """Initialize the lazy mapping.

        Args:
            scanner_names: List of available scanner names (keys).
            loader: Function that loads a DataFrame given a scanner name.
            transformer: Optional function to transform DataFrame after loading.
        """
        self._scanner_names = scanner_names
        self._loader = loader
        self._transformer = transformer

    def __getitem__(self, key: str) -> pd.DataFrame:
        if key not in self._scanner_names:
            raise KeyError(key)
        df = self._loader(key)
        if self._transformer is not None:
            df = self._transformer(df)
        return df

    def __iter__(self) -> Iterator[str]:
        return iter(self._scanner_names)

    def __len__(self) -> int:
        return len(self._scanner_names)

    def __contains__(self, key: object) -> bool:
        return key in self._scanner_names

    def __repr__(self) -> str:
        return f"LazyScannerMapping(scanners={self._scanner_names})"


class FileRecorder(ScanRecorder):
    def __init__(self) -> None:
        self._scan_dir: UPath | None = None
        self._scan_spec: ScanSpec | None = None
        # per scanner, recorded transcripts (set by `resume`, which also
        # counts results synced to the scan location)
        self._recorded: dict[str, set[str]] | None = None

    @override
    async def init(
        self,
        spec: ScanSpec,
        scans_location: str,
    ) -> None:
        # create the scan dir
        self._scan_dir = await _ensure_scan_dir(UPath(scans_location), spec.scan_id)
        self._scanners_completed: list[str] = []
        # save the spec
        self._scan_spec = spec
        await self._write_scan_spec()

        # fresh start: clear any stale buffer state from a prior scan that
        # used the same scan_location (the buffer dir is deterministic per
        # scan_location, so unrelated remnants would otherwise carry over).
        # wiping the buffer also invalidates any cached prior parquet
        buffer_dir = RecorderBuffer.buffer_dir(self._scan_dir.as_posix())
        cleanup_buffer_dir(buffer_dir)
        _drop_cached_priors(buffer_dir)

        self._scan_buffer = RecorderBuffer(
            self._scan_dir.as_posix(),
            self._scan_spec,
        )

    async def snapshot_transcripts(self, snapshot: ScanTranscripts) -> None:
        assert self._scan_spec
        self._scan_spec.transcripts = snapshot
        await self._write_scan_spec()

    @override
    async def resume(
        self,
        scan_location: str,
    ) -> ScanSpec:
        """Resume an interrupted scan, retrying transcripts that errored.

        `is_recorded` returns False for errored transcripts so they're
        re-processed. `_errors.jsonl` is rewritten with the outstanding
        errors, and recording a transcript replaces its entries, so an
        error doesn't outlive a successful retry. The retry replaces the
        errored attempt in the summary's counts too.

        Results synced to the scan location count too, so a resume without
        this machine's buffer (e.g. on a new machine) skips them; see
        `_reconcile_with_synced` for how the two are combined. To
        attach to a completed scan to add records for *new* transcripts,
        use `attach` instead.
        """
        self._scan_dir = UPath(scan_location)
        self._scan_fs = filesystem(self._scan_dir.as_posix())
        self._scan_spec = await _read_scan_spec(self._scan_dir)

        self._seed_buffer_summary_from_scan_dir()
        self._scan_buffer = RecorderBuffer(
            self._scan_dir.as_posix(),
            self.scan_spec,
        )
        reconciled = await anyio.to_thread.run_sync(
            _reconcile_with_synced, self._scan_dir, self.scan_spec, self._scan_buffer
        )
        self._scan_buffer.reset_errors(reconciled.errors)
        self._scan_buffer.expect_retries(reconciled.errored_attempts)
        self._recorded = reconciled.recorded
        return self._scan_spec

    async def attach(
        self,
        scan_location: str,
    ) -> ScanSpec:
        """Attach to an existing scan to add records for *new* transcripts.

        Unlike `resume`, no transcripts are retried — every `record()` is
        for a transcript not previously seen. `_errors.jsonl` is preserved
        across calls so prior runs' errors aren't clobbered.
        """
        self._scan_dir = UPath(scan_location)
        self._scan_fs = filesystem(self._scan_dir.as_posix())
        self._scan_spec = await _read_scan_spec(self._scan_dir)

        self._seed_buffer_summary_from_scan_dir()
        self._seed_buffer_errors_from_scan_dir()

        self._scan_buffer = RecorderBuffer(
            self._scan_dir.as_posix(),
            self.scan_spec,
        )
        return self._scan_spec

    def _seed_buffer_summary_from_scan_dir(self) -> None:
        """Bootstrap the buffer's summary from the scan dir if missing.

        After `sync(complete=True)` cleans the buffer, the accumulated
        summary only lives in the scan dir. When we attach via `resume`
        or `attach`, copy it back so the new `RecorderBuffer` picks up
        the prior counts instead of starting fresh.
        """
        buffer_dir = RecorderBuffer.buffer_dir(self.scan_dir.as_posix())
        buffer_summary = buffer_dir / SCAN_SUMMARY
        scan_summary = self.scan_dir / SCAN_SUMMARY
        if not buffer_summary.exists() and scan_summary.exists():
            buffer_dir.mkdir(parents=True, exist_ok=True)
            buffer_summary.write_text(scan_summary.read_text())

    def _seed_buffer_errors_from_scan_dir(self) -> None:
        """Bootstrap the buffer's errors file from the scan dir if missing.

        Same shape as the summary seed, used by `attach` so prior runs'
        error entries survive across attaches and `record()` calls append
        to the accumulated history.
        """
        buffer_dir = RecorderBuffer.buffer_dir(self.scan_dir.as_posix())
        buffer_errors = buffer_dir / SCAN_ERRORS
        scan_errors = self.scan_dir / SCAN_ERRORS
        if not buffer_errors.exists() and scan_errors.exists():
            buffer_dir.mkdir(parents=True, exist_ok=True)
            buffer_errors.write_text(scan_errors.read_text())

    @override
    async def location(self) -> str:
        return self.scan_dir.as_posix()

    @override
    async def is_recorded(self, transcript_id: str, scanner: str) -> bool:
        if self._recorded is None:
            return await self._scan_buffer.is_recorded(transcript_id, scanner)
        return transcript_id in self._recorded[scanner]

    @override
    async def recorded_values(
        self, scanner: str, transcript_ids: Sequence[str]
    ) -> AsyncIterator[tuple[JsonValue, str | None]]:
        synced: list[str] = []
        for transcript_id in transcript_ids:
            if self._recorded is None or self._scan_buffer.is_buffered(
                transcript_id, scanner
            ):
                for value in await self._scan_buffer.recorded_values(
                    transcript_id, scanner
                ):
                    yield value
            else:
                synced.append(transcript_id)
        if synced:
            batches = _synced_values(self.scan_dir, scanner, synced)
            try:
                while (
                    values := await anyio.to_thread.run_sync(next, batches, None)
                ) is not None:
                    for value in values:
                        yield value
            finally:
                batches.close()

    @override
    async def record(
        self,
        transcript: TranscriptInfo,
        scanner: str,
        results: Sequence[ResultReport],
        metrics: dict[str, dict[str, float]] | None,
    ) -> None:
        await self._scan_buffer.record(transcript, scanner, results, metrics)
        if self._recorded is not None:
            if any(result.error is not None for result in results):
                self._recorded[scanner].discard(transcript.transcript_id)
            elif results:
                self._recorded[scanner].add(transcript.transcript_id)

    @override
    async def record_error(self, error: Error) -> None:
        await self._scan_buffer.record_error(error)

    @override
    async def record_metrics(
        self,
        scanner: str,
        metrics: dict[str, dict[str, float]] | None,
    ) -> None:
        await self._scan_buffer.record_metrics(scanner, metrics)

    @override
    async def flush(self) -> None:
        pass

    @override
    async def errors(self) -> list[Error]:
        return self._scan_buffer.errors()

    @override
    async def summary(self) -> Summary:
        return self._scan_buffer.scan_summary().model_copy(deep=True)

    @override
    @contextmanager
    def run_scope(self) -> Iterator[None]:
        """Reuse downloaded remote priors across syncs (see `_prior_parquet_cache`)."""
        buffer_dir = RecorderBuffer.buffer_dir(self.scan_dir.as_posix())
        key = _prior_parquet_cache_key(buffer_dir)
        _drop_cached_priors(buffer_dir)
        _prior_parquet_cache[key] = {}
        try:
            yield
        finally:
            _drop_cached_priors(buffer_dir)
            _prior_parquet_cache.pop(key, None)

    @property
    def scan_dir(self) -> UPath:
        if self._scan_dir is None:
            raise RuntimeError(
                "File recorder must be initialized or resumed before use."
            )
        return self._scan_dir

    @property
    def scan_spec(self) -> ScanSpec:
        if self._scan_spec is None:
            raise RuntimeError(
                "File recorder must be initialized or resumed before use."
            )
        return self._scan_spec

    async def _write_scan_spec(self) -> None:
        async with AsyncFilesystem() as fs:
            await _write_scan_file(
                fs,
                self.scan_dir,
                SCAN_JSON,
                to_json_str_safe(self._scan_spec).encode("utf-8"),
            )

    @override
    @staticmethod
    async def sync(scan_location: str, complete: bool) -> Status:
        # get state
        scan_dir = UPath(scan_location)
        scan_spec = await _read_scan_spec(scan_dir)
        scan_buffer_dir = RecorderBuffer.buffer_dir(scan_location)
        if scan_buffer_dir.exists():
            await anyio.to_thread.run_sync(
                move_older_buffer_files, scan_buffer_dir, scan_spec.scanners
            )

        # write each scanner's compacted parquet. when a prior sync has
        # already written one (e.g. on a multi-call eval_set lifecycle),
        # merge it in so the new output is the union of prior data + this
        # call's buffer rows. once that's in place, cleaning up the buffer
        # after sync is safe — the data lives on in the compacted output.
        #
        # this may run mid-scan (see the `results_buffer` scan option) with
        # scanning still in flight, so it must stay off the event loop as
        # much as possible: compaction runs in a worker thread, remote
        # priors are downloaded at most once per run (inside `run_scope`),
        # and remote writes go through the async filesystem.
        #
        # remote object stores expose new objects atomically (an object only
        # becomes visible once fully uploaded), so we PUT directly to the
        # final key. local filesystems expose partial writes, so there we
        # write to a new temp file beside the output and atomically rename —
        # either way the same path is never simultaneously an input to
        # scanner_table and the target of an in-progress write, and readers
        # always observe a complete file.
        remote = not _is_local_scan_dir(scan_dir)
        async with AsyncFilesystem() as fs:
            for scanner in sorted(scan_spec.scanners.keys()):
                if remote:
                    output_path = _scanner_parquet_file(scan_dir, scanner)
                    tmp_fd, compact_file = tempfile.mkstemp(suffix=".parquet")
                    output: BinaryIO = os.fdopen(tmp_fd, "wb")
                else:
                    target = _local_scan_file(scan_dir, f"{scanner}.parquet")
                    output_path = str(target)
                    compact_file, output = _open_temp_file_beside(target)
                try:
                    with output:
                        written = await _compact_with_prior(
                            fs,
                            scan_buffer_dir,
                            scanner,
                            prior=UPath(output_path),
                            output_file=output,
                        )
                    if written:
                        if remote:
                            with open(compact_file, "rb") as f:
                                await fs.write_file_streaming(output_path, f)
                        else:
                            os.replace(compact_file, output_path)
                finally:
                    # remove leftovers: the remote-upload temp file, or a
                    # partially-written local temp file after a failure (after
                    # a successful local rename the path no longer exists)
                    _unlink_quietly(compact_file)

            # sync summary and errors
            await _sync_status_files(fs, scan_dir, scan_buffer_dir, scan_spec, complete)

        # cleanup scan buffer if we are complete (wiping the buffer also
        # invalidates any cached prior parquet)
        if complete:
            cleanup_buffer_dir(scan_buffer_dir)
            _drop_cached_priors(scan_buffer_dir)

        return Status(
            complete=complete,
            spec=scan_spec,
            location=scan_dir.as_posix(),
            summary=read_scan_summary(scan_dir, scan_spec),
            errors=_read_scan_errors(scan_dir),
        )

    @override
    @staticmethod
    async def status(scan_location: str) -> Status:
        buffer_dir = RecorderBuffer.buffer_dir(scan_location)
        spec = await _read_scan_spec(UPath(scan_location))

        # Buffer dir is always local (see RecorderBuffer.buffer_dir); sync
        # reads here are microseconds — acceptable on the loop.
        if buffer_dir.exists():
            return Status(
                complete=False,
                spec=spec,
                location=scan_location,
                summary=read_scan_summary(buffer_dir, spec),
                errors=read_buffer_errors(buffer_dir),
            )

        # Scan dir may be remote; use async reads via AsyncFilesystem so
        # the loop yields during S3 I/O.
        scan_dir = UPath(scan_location)
        async with AsyncFilesystem() as fs:
            summary = await _async_read_scan_summary(fs, scan_dir, spec)
            errors = await _async_read_scan_errors(fs, scan_dir)
        return Status(
            complete=summary.complete,
            spec=spec,
            location=scan_location,
            summary=summary,
            errors=errors,
        )

    @override
    @staticmethod
    async def results_arrow(
        scan_location: str,
    ) -> ScanResultsArrow:
        scan_path = UPath(scan_location)

        class _ScanResultsArrowFiles(ScanResultsArrow):
            def _resolve_parquet_source(
                self, scanner: str
            ) -> tuple[str | io.BytesIO, pafs.FileSystem | None]:
                """Return (path, filesystem) for opening a parquet file.

                See `_parquet_source` for the resolution rules.
                """
                return _parquet_source(scan_path / f"{scanner}.parquet")

            @override
            def reader(
                self,
                scanner: str,
                streaming_batch_size: int = 1024,
                exclude_columns: Sequence[str] | None = None,
            ) -> pa.RecordBatchReader:
                # iter_batches() streams lazily for both local files and
                # PyArrow cloud filesystems (which do ranged reads on demand),
                # keeping memory bounded by streaming_batch_size.
                parquet = _open_scanner_parquet(scan_path, scanner)

                exclude = set(resolve_exclude_columns(exclude_columns))
                columns = [c for c in parquet.schema.names if c not in exclude]

                fields_by_name = {f.name: f for f in parquet.schema_arrow}
                arrow_schema = pa.schema([fields_by_name[name] for name in columns])

                return pa.RecordBatchReader.from_batches(
                    arrow_schema,
                    parquet.iter_batches(
                        batch_size=streaming_batch_size, columns=columns
                    ),
                )

            def _point_lookup(
                self,
                scanner: str,
                id_column: str,
                id_value: Any,
                target_columns: list[str],
            ) -> pa.Table:
                """Look up a single row by id, returning a 1-row table.

                For remote files, scans only the id column across row groups
                via range requests, then fetches target columns from the
                matching group only. For local files, uses a dataset filter.
                """
                pa_path, pa_fs = self._resolve_parquet_source(scanner)

                if pa_fs is not None:
                    # pre_buffer coalesces each row group's column-chunk range
                    # requests; memory stays bounded by the row group size
                    # (explicit since the default changed in pyarrow 25).
                    pf = pq.ParquetFile(pa_path, filesystem=pa_fs, pre_buffer=True)
                    for i in range(pf.metadata.num_row_groups):
                        rg_ids = pf.read_row_group(i, columns=[id_column])
                        mask = pc.equal(rg_ids[id_column], id_value)
                        if pc.any(mask).as_py():
                            rg_data = pf.read_row_group(i, columns=target_columns)
                            return rg_data.filter(mask)
                    return pa.table({c: [] for c in target_columns})

                dataset: ds.Dataset = (
                    ds.dataset(pq.read_table(pa_path))
                    if isinstance(pa_path, io.BytesIO)
                    else ds.dataset(pa_path, format="parquet")
                )
                return dataset.to_table(
                    columns=target_columns,
                    filter=(pc.field(id_column) == id_value),
                )

            def get_field(
                self, scanner: str, id_column: str, id_value: Any, target_column: str
            ) -> "Scalar[Any]":
                table = self._point_lookup(
                    scanner, id_column, id_value, [target_column]
                )

                if len(table) == 0:
                    raise KeyError(f"{id_value!r} not found in {id_column}")

                if len(table) > 1:
                    raise ValueError(
                        f"Multiple rows found for {id_column}={id_value!r}"
                    )

                return cast("Scalar[Any]", table[target_column][0])

            def _schema_names(self, scanner: str) -> set[str]:
                """Return the set of column names in a scanner's parquet file."""
                pa_path, pa_fs = self._resolve_parquet_source(scanner)
                if pa_fs is not None:
                    pf = pq.ParquetFile(pa_path, filesystem=pa_fs)
                else:
                    pf = pq.ParquetFile(pa_path)
                return set(pf.schema.names)

            def get_fields(
                self,
                scanner: str,
                id_column: str,
                id_value: Any,
                target_columns: list[str],
            ) -> dict[str, Any]:
                """Fetch multiple columns for a single row in one parquet scan.

                Missing columns (e.g. in old parquet files) return None.
                """
                schema_names = self._schema_names(scanner)
                present = [c for c in target_columns if c in schema_names]
                missing = [c for c in target_columns if c not in schema_names]

                table = self._point_lookup(scanner, id_column, id_value, present)

                if len(table) == 0:
                    raise KeyError(f"{id_value!r} not found in {id_column}")

                if len(table) > 1:
                    raise ValueError(
                        f"Multiple rows found for {id_column}={id_value!r}"
                    )

                result = {c: table[c][0].as_py() for c in present}
                for c in missing:
                    result[c] = None
                return result

        # get the status
        status = await FileRecorder.status(scan_location)

        # enumerate the scanners
        async with AsyncFilesystem() as fs:
            scanners = [name for name, _ in await _list_results(fs, scan_location)]

        return _ScanResultsArrowFiles(
            status=status.complete,
            spec=status.spec,
            location=status.location,
            summary=status.summary,
            errors=status.errors,
            scanners=scanners,
        )

    @override
    @staticmethod
    async def results_df(
        scan_location: str,
        *,
        scanner: str | None = None,
        exclude_columns: Sequence[str] | None = None,
    ) -> ScanResultsDF:
        scan_dir = UPath(scan_location)
        status = await FileRecorder.status(scan_location)

        resolved_exclude = resolve_exclude_columns(exclude_columns)

        # Determine available scanner names
        if scanner is not None:
            scanner_names = [scanner]
        else:
            async with AsyncFilesystem() as fs:
                scanner_names = [
                    name for name, _ in await _list_results(fs, scan_location)
                ]

        # Create lazy mapping with a loader that reads DataFrames on demand
        scanners = LazyScannerMapping(
            scanner_names=scanner_names,
            loader=lambda name: _load_scanner_df(
                scan_dir, name, exclude_columns=resolved_exclude
            ),
        )

        return ScanResultsDF(
            complete=status.complete,
            spec=status.spec,
            location=status.location,
            summary=status.summary,
            errors=status.errors,
            scanners=scanners,
        )

    @override
    @staticmethod
    def results_batches(
        scan_location: str,
        scanner: str,
        *,
        batch_size: int = 1024,
        exclude_columns: Sequence[str] | None = None,
    ) -> ScanResultsBatches:
        parquet = _open_scanner_parquet(UPath(scan_location), scanner)

        exclude = set(resolve_exclude_columns(exclude_columns))
        columns = [c for c in parquet.schema.names if c not in exclude]

        # The single-DataFrame path makes its value-cast decisions over the
        # whole frame; compute them over the whole file up front (with a
        # memory-bounded pre-pass) so per-batch transforms are identical.
        prepass = _results_batches_prepass(parquet, columns)

        def batches() -> Iterator[pd.DataFrame]:
            for batch in parquet.iter_batches(batch_size=batch_size, columns=columns):
                df = pa.Table.from_batches([batch]).to_pandas(
                    types_mapper=pd.ArrowDtype
                )
                if prepass.value_type_uniform:
                    df = _cast_value_column(df)
                yield df

        return ScanResultsBatches(
            batches=batches(),
            resultset_value_types_uniform=prepass.resultset_value_types_uniform,
        )

    @override
    @staticmethod
    async def results_db(
        scan_location: str, *, rows: Literal["results", "transcripts"] = "results"
    ) -> ScanResultsDB:
        from upath import UPath

        status = await FileRecorder.status(scan_location)

        # Large Arrow buffers let to_file() export string columns over 2 GiB.
        conn = duckdb.connect(":memory:", config={"arrow_large_buffer_size": True})

        scanner_tables: dict[str, str] = {}
        allowed_paths: list[str] = []
        try:
            # Match filesystem entries to scanners declared by the parsed spec.
            async with AsyncFilesystem() as fs:
                results = await _list_results(fs, scan_location)
            declared_scanners = set(status.spec.scanners)
            parquet_by_scanner: dict[str, str] = {}
            unexpected_count = 0
            for scanner_name, parquet_uri in results:
                parquet_file = UPath(parquet_uri)
                if scanner_name not in declared_scanners:
                    unexpected_count += 1
                    continue
                if scanner_name in parquet_by_scanner:
                    raise ValueError(
                        f"Multiple Parquet files found for scanner {scanner_name!r}"
                    )
                parquet_by_scanner[scanner_name] = parquet_file.as_posix()

            if unexpected_count:
                logger.warning(
                    "Ignoring %d undeclared Parquet file(s) in scan results",
                    unexpected_count,
                )

            for scanner_name in status.spec.scanners:
                abs_path = parquet_by_scanner.get(scanner_name)
                if abs_path is None:
                    continue

                source_view = create_parquet_view(conn, abs_path)
                allowed_paths.append(abs_path)

                # Check if we need to expand resultsets
                if rows == "results" and _has_resultsets(conn, source_view):
                    # Create expanded view with UNNEST for resultset rows
                    sql = _create_expanded_view_sql(conn, source_view, scanner_name)
                    conn.execute(sql)
                else:
                    # Use existing simple view logic (for transcripts mode or
                    # non-resultset scanners). Check if value_type is uniform
                    # and needs casting.
                    uniform_type = _get_uniform_value_type(conn, source_view)
                    if uniform_type in ("boolean", "number"):
                        cast_expr = _cast_value_sql(uniform_type)
                        select_clause = f"SELECT * REPLACE ({cast_expr} AS value)"
                    else:
                        select_clause = "SELECT *"

                    conn.execute(
                        f"CREATE VIEW {quote_identifier(scanner_name)} AS "
                        f"{select_clause} FROM {quote_identifier(source_view)}"
                    )
                scanner_tables[scanner_name] = scanner_name

            restrict_external_access(conn, allowed_paths=allowed_paths)
        except Exception:
            conn.close()
            raise

        return ScanResultsDB(
            status=status.complete,
            spec=status.spec,
            location=status.location,
            summary=status.summary,
            errors=status.errors,
            conn=conn,
            scanner_tables=scanner_tables,
        )

    @override
    @staticmethod
    async def list(scans_location: str) -> list[Status]:
        base = UPath(scans_location)
        async with AsyncFilesystem() as fs:
            # iter_dirs yields trailing-slash URIs for remote filesystems but
            # plain paths for local ones (fsspec strips the file:// scheme).
            # Normalize to the no-slash form AND rebase onto scans_location so
            # Status.location keeps the caller's protocol — callers (e.g. the
            # VS Code extension, and location()/sync() comparisons) relativize
            # locations against the scans location they requested.
            scan_dirs: list[str] = []
            async for uri in fs.iter_dirs(scans_location, "scan_id=*", recursive=True):
                entry = UPath(uri)
                if base.protocol and not entry.protocol:
                    plain = entry.as_posix()
                    base_plain = UPath(base.path).as_posix()
                    if plain.startswith(base_plain):
                        rel = plain[len(base_plain) :].strip("/")
                        entry = base / rel if rel else base
                scan_dirs.append(entry.as_posix())

        # Fetch in parallel; skip scans that no longer exist and propagate
        # any other error.
        results = await tg_collect(
            [
                functools.partial(as_value, functools.partial(FileRecorder.status, d))
                for d in scan_dirs
            ]
        )
        scans: list[Status] = []
        for r in results:
            if isinstance(r, FileNotFoundError):
                continue
            if isinstance(r, BaseException):
                raise r
            scans.append(r)
        return scans


# local copies of previously-compacted scanner parquets, downloaded from
# remote scan dirs so `scanner_table` can merge them with the buffer. keyed
# by buffer dir, mapping scanner -> local temp path (None: no prior existed).
#
# entries exist only inside `FileRecorder.run_scope()`, which the scan driver
# holds for a whole run: the buffer (authoritative per transcript_id) keeps
# every row a run adds, so the pre-run parquet stays the correct merge input
# for all of the run's syncs and is downloaded once instead of once per
# periodic sync (see the `results_buffer` scan option). the scope removes the
# downloads on exit. wiping the buffer dir (`init`, `sync(complete=True)`)
# breaks that invariant, so it drops the downloads too. outside a scope a
# sync removes its download before returning.
_prior_parquet_cache: dict[str, dict[str, str | None]] = {}


_SYNCED_BATCH_ROWS = 10_000


class _Reconciled(NamedTuple):
    recorded: dict[str, set[str]]
    """Per scanner, transcripts whose winning results include no error."""

    errors: list[Error]
    """Errors of the transcripts whose winning results include one, or with none."""

    errored_attempts: dict[tuple[str, str], AttemptCounts]
    """Per (transcript_id, scanner) of those, what its results count as."""


def _reconcile_with_synced(
    scan_dir: UPath, spec: ScanSpec, buffer: RecorderBuffer
) -> _Reconciled:
    """Reconcile a resumed scan's buffer with the results synced to `scan_dir`.

    Each transcript's results come from the buffer or from the synced
    results: a success wins over an error, and otherwise the buffer (the
    newer record) wins. A buffered error that lost to a synced success is
    removed, so compaction keeps that success. The outstanding errors are
    the buffer's for transcripts it holds, and the scan dir's for the
    others. An error recorded without results (`record_error`) stays
    outstanding until its transcript has results, the buffer's copy winning.
    """
    buffered_errors = buffer.errors()
    synced_errors = _read_scan_errors(scan_dir)
    recorded: dict[str, set[str]] = {}
    errors: list[Error] = []
    errored_attempts: dict[tuple[str, str], AttemptCounts] = {}
    for scanner in spec.scanners:
        with _open_synced_parquet(scan_dir, scanner) as synced:
            synced_all, errored_row_groups = (
                _read_synced_index(synced) if synced is not None else (set(), {})
            )
        synced_errored = errored_row_groups.keys()
        synced_ok = synced_all - synced_errored
        buffered: set[str] = set()
        ok: set[str] = set()
        for transcript_id in buffer.buffered_transcripts(scanner):
            errored = buffer.is_errored(transcript_id, scanner)
            if errored and transcript_id in synced_ok:
                buffer.discard(transcript_id, scanner)
                continue
            buffered.add(transcript_id)
            if not errored:
                ok.add(transcript_id)
        buffered_errored = buffered - ok
        ok.update(synced_ok - buffered)
        recorded[scanner] = ok
        errors.extend(
            e
            for e in buffered_errors
            if e.scanner == scanner and e.transcript_id in buffered_errored
        )
        errors.extend(
            e
            for e in synced_errors
            if e.scanner == scanner
            and e.transcript_id in synced_errored
            and e.transcript_id not in buffered
        )
        for transcript_id in buffered_errored:
            errored_attempts[transcript_id, scanner] = buffer.attempt_counts(
                transcript_id, scanner
            )
        if synced_only := synced_errored - buffered:
            for transcript_id, counts in _synced_attempts(
                scan_dir, scanner, {t: errored_row_groups[t] for t in synced_only}
            ).items():
                errored_attempts[transcript_id, scanner] = counts
        with_row = buffered | synced_all
        rowless = {
            e.transcript_id: e
            for e in (*synced_errors, *buffered_errors)
            if e.scanner == scanner and e.transcript_id not in with_row
        }
        errors.extend(rowless.values())
        for transcript_id in rowless:
            errored_attempts[transcript_id, scanner] = AttemptCounts(errors=1)
    return _Reconciled(recorded, errors, errored_attempts)


def _read_synced_index(
    parquet: pq.ParquetFile,
) -> tuple[set[str], dict[str, list[int]]]:
    """Synced transcripts with results, and the row groups of those with errors.

    An errored transcript can also have rows without an error, so its row
    groups are all those that hold any of its rows.
    """
    metadata = parquet.metadata
    row_group_of_row = itertools.chain.from_iterable(
        itertools.repeat(i, metadata.row_group(i).num_rows)
        for i in range(metadata.num_row_groups)
    )
    row_group_transcripts: list[set[str]] = [
        set() for _ in range(metadata.num_row_groups)
    ]
    errored: set[str] = set()
    rows = itertools.chain.from_iterable(
        _synced_batches(parquet, ["transcript_id", "scan_error"])
    )
    for row, row_group in zip(rows, row_group_of_row, strict=True):
        row_group_transcripts[row_group].add(row["transcript_id"])
        if row.get("scan_error") is not None:
            errored.add(row["transcript_id"])
    errored_row_groups: dict[str, list[int]] = {}
    for row_group, transcript_ids in enumerate(row_group_transcripts):
        for transcript_id in transcript_ids & errored:
            errored_row_groups.setdefault(transcript_id, []).append(row_group)
    return set().union(*row_group_transcripts), errored_row_groups


def _synced_batches(
    parquet: pq.ParquetFile,
    columns: Sequence[str],
    include: Sequence[str] | None = None,
    row_groups: list[int] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Synced rows a batch at a time, optionally only those of `include`.

    Every row's `columns` are read before `include` filters them, unless
    `row_groups` limits which are read.
    """
    names = set(parquet.schema_arrow.names)
    include_ids = pa.array(include, type=pa.string()) if include is not None else None
    for batch in parquet.iter_batches(
        batch_size=_SYNCED_BATCH_ROWS,
        row_groups=row_groups,
        columns=[c for c in columns if c in names],
    ):
        if include_ids is not None:
            batch = batch.filter(
                pc.is_in(batch.column("transcript_id"), value_set=include_ids)
            )
        yield batch.to_pylist()


def _synced_values(
    scan_dir: UPath, scanner: str, transcript_ids: Sequence[str]
) -> Generator[list[tuple[JsonValue, str | None]], None, None]:
    """Synced values for `transcript_ids`, a batch at a time."""
    with _open_synced_parquet(scan_dir, scanner) as parquet:
        if parquet is None:
            return
        for batch in _synced_batches(
            parquet, ["transcript_id", "value", "value_type"], include=transcript_ids
        ):
            yield [
                (
                    decode_recorded_value(row["value"], row["value_type"]),
                    row["value_type"],
                )
                for row in batch
            ]


def _synced_attempts(
    scan_dir: UPath, scanner: str, transcript_row_groups: Mapping[str, Sequence[int]]
) -> dict[str, AttemptCounts]:
    """What each transcript's synced results added to the summary.

    Reads values only from the given row groups, those that hold its rows.
    """
    row_groups = sorted(set().union(*transcript_row_groups.values()))
    attempts: dict[str, AttemptCounts] = {}
    with _open_synced_parquet(scan_dir, scanner) as parquet:
        if parquet is not None:
            for batch in _synced_batches(
                parquet,
                ["transcript_id", *ATTEMPT_COLUMNS],
                include=list(transcript_row_groups),
                row_groups=row_groups,
            ):
                for row in batch:
                    transcript_id = row["transcript_id"]
                    attempts[transcript_id] = attempts.get(
                        transcript_id, AttemptCounts()
                    ).plus(count_attempt([row]))
    return attempts


@contextmanager
def _open_synced_parquet(
    scan_dir: UPath, scanner: str
) -> Iterator[pq.ParquetFile | None]:
    """Open a scanner's synced results for bounded, column-projected reads.

    Unlike `_open_scanner_parquet`, protocols PyArrow can't read natively
    are read through a seekable fsspec handle rather than downloaded whole.
    """
    path = scan_dir / f"{scanner}.parquet"
    path_str = path.as_posix()
    if not filesystem(path_str).exists(path_str):
        yield None
    elif path.protocol in ("", "file") or _pyarrow_reads_natively(path_str):
        with _open_scanner_parquet(scan_dir, scanner) as parquet:
            yield parquet
    else:
        with file(path_str, "rb") as f:
            with pq.ParquetFile(f, pre_buffer=False) as parquet:
                yield parquet


def _prior_parquet_cache_key(scan_buffer_dir: UPath) -> str:
    return scan_buffer_dir.as_posix()


def _drop_cached_priors(scan_buffer_dir: UPath) -> None:
    """Remove any cached prior downloads (an open scope stays open)."""
    cache = _prior_parquet_cache.get(_prior_parquet_cache_key(scan_buffer_dir))
    if cache:
        for local_path in cache.values():
            if local_path is not None:
                _unlink_quietly(local_path)
        cache.clear()


def _unlink_quietly(path: str) -> None:
    """Remove a local temp file; failure is logged rather than raised."""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError as ex:
        logger.warning(f"Unable to remove temporary file '{path}': {ex}")


async def _download_prior(fs: AsyncFilesystem, prior: UPath) -> str:
    """Download `prior` to a local temp file (removed again if that fails)."""
    tmp_fd, local_prior = tempfile.mkstemp(suffix=".parquet")
    os.close(tmp_fd)
    try:
        await fs.get_file(prior.as_posix(), local_prior)
    except BaseException:
        _unlink_quietly(local_prior)
        raise
    return local_prior


async def _compact_with_prior(
    fs: AsyncFilesystem,
    scan_buffer_dir: UPath,
    scanner: str,
    *,
    prior: UPath,
    output_file: BinaryIO,
) -> bool:
    """Compact buffer parquets, merging in a prior compacted output (if any).

    The compacted result is streamed to `output_file`;
    returns True if it was written (False when there was nothing to compact).

    `scanner_table` requires uniform local paths and does blocking CPU +
    local file work, so remote priors are downloaded through the async
    filesystem (reused across syncs only inside `FileRecorder.run_scope()`,
    see `_prior_parquet_cache`) and the compaction itself runs in a worker
    thread. This keeps the event loop responsive when syncs run mid-scan.
    """
    owned_prior: str | None = None
    if prior.protocol in ("", "file"):
        extra = [prior] if prior.exists() else None
    else:
        key = _prior_parquet_cache_key(scan_buffer_dir)
        # `{}` is a live (empty) scope entry, so test for None, not truthiness
        run_cache = _prior_parquet_cache.get(key)
        if run_cache is not None and scanner in run_cache:
            local_prior = run_cache[scanner]
        else:
            local_prior = (
                await _download_prior(fs, prior)
                if await fs.exists(prior.as_posix())
                else None
            )
            # the scope may have closed while we awaited
            run_cache = _prior_parquet_cache.get(key)
            if run_cache is not None:
                run_cache[scanner] = local_prior
            else:
                owned_prior = local_prior
        extra = [UPath(local_prior)] if local_prior is not None else None
    try:
        return await anyio.to_thread.run_sync(
            functools.partial(
                scanner_table, scan_buffer_dir, scanner, output_file, extra_inputs=extra
            )
        )
    finally:
        if owned_prior is not None:
            _unlink_quietly(owned_prior)


async def _list_results(
    fs: AsyncFilesystem, scan_location: str
) -> list[tuple[str, str]]:
    """List a scan's results files as sorted `(scanner name, uri)` pairs.

    Each scanner's results are at `<scan dir>/<name>.parquet`. A project
    scanner name such as `pkg/scanner` puts them in a subdirectory, so the name
    is the file's path under the scan directory without `.parquet`. Only
    regular files are listed: a local listing reports a symlink as type
    `other`, so a symlink is not read as a scanner's results.
    """
    native = filesystem(scan_location).fs
    base = native._strip_protocol(scan_location).rstrip("/") + "/"
    results: list[tuple[str, str]] = []
    async for info in fs.iter_files(
        scan_location, "*.parquet", recursive=True, detail=True
    ):
        if info.type != "file":
            continue
        path: str = native._strip_protocol(info.name)
        # the same URI as a listing without `detail` (only S3 keeps its scheme)
        uri = info.name if scan_location.startswith("s3://") else path
        name = path[len(base) :] if path.startswith(base) else UPath(uri).name
        results.append((name.removesuffix(".parquet"), uri))
    return sorted(results)


def _scanner_parquet_file(scan_dir: UPath, scanner: str) -> str:
    return (scan_dir / f"{scanner}.parquet").as_posix()


def _is_local_scan_dir(scan_dir: UPath) -> bool:
    """True if the scan directory is on the local filesystem.

    Fsspec maps both `file://` and `local://` to the local filesystem.
    """
    return scan_dir.protocol in ("", "file", "local")


def _local_scan_file(scan_dir: UPath, name: str) -> Path:
    """The local path of `name` in a scan directory, for sync to write.

    A scan directory can come from someone else, so a symlink in it could
    route a write elsewhere. Refuses a target that is a symlink or whose
    directory resolves outside the scan, and creates that directory. The path
    is the one fsspec reads the scan from: `~` expanded, and `%`, `#` and
    `?` in a `file://` location taken literally.
    """
    root = Path(scan_dir.expanduser().path)
    target = root / name
    if target.is_symlink() or not target.parent.resolve().is_relative_to(
        root.resolve()
    ):
        raise ValueError(
            f"Refusing to write '{name}' in scan '{scan_dir}': it resolves "
            "outside the scan directory."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


class _TempFile(NamedTuple):
    path: str
    file: BinaryIO


def _open_temp_file_beside(target: Path) -> _TempFile:
    """Create and open a temp file next to `target` for an atomic replace.

    `O_EXCL` never opens a file or symlink already at the name, and writing
    through the returned file rather than its path means a directory swapped
    for a symlink afterwards can't redirect the write. The file gets the
    existing target's mode, or otherwise the umask's default, as writing
    `target` in place would.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    while True:
        path = target.parent / f".scout-{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(path, flags, 0o666)
            break
        except FileExistsError:
            continue
    try:
        if target.exists():
            mode = stat.S_IMODE(target.stat().st_mode) & 0o777
            # by descriptor: a path could follow a swapped directory
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            else:
                os.chmod(path, mode)
        return _TempFile(str(path), os.fdopen(fd, "wb"))
    except BaseException:
        os.close(fd)
        _unlink_quietly(str(path))
        raise


async def _read_scan_spec(scan_dir: UPath) -> ScanSpec:
    scan_json = scan_dir / SCAN_JSON
    async with AsyncFilesystem() as fs:
        try:
            data = await fs.read_file(scan_json.as_posix())
        except Exception as e:
            if _is_not_found(e):
                raise FileNotFoundError(
                    f"The specified directory '{scan_dir}' does not contain a scan."
                ) from e
            raise
    try:
        return ScanSpec.model_validate_json(data)
    except ValidationError as e:
        raise ValueError(f"Invalid scan spec '{scan_json}': {e}") from e


def _is_not_found(e: BaseException) -> bool:
    """True if the exception indicates a missing file (local or S3 404).

    Duck-types ``botocore.exceptions.ClientError`` by inspecting the
    ``.response`` attribute shape; avoids a hard dependency on the type.
    """
    if isinstance(e, FileNotFoundError):
        return True
    response = getattr(e, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code in ("404", "NoSuchKey", "NotFound"):
            return True
    return False


def _read_scan_errors(scan_dir: UPath) -> list[Error]:
    scan_errors = scan_dir / SCAN_ERRORS
    return read_scan_errors(str(scan_errors))


async def _async_read_scan_summary(
    fs: AsyncFilesystem, scan_dir: UPath, spec: ScanSpec
) -> Summary:
    """Async counterpart to `read_scan_summary` for remote scan dirs.

    The logic intentionally duplicates `read_scan_summary` rather than
    delegating. We can't convert `read_scan_summary` itself to async
    (it has sync callers — `RecorderBuffer.__init__`, `_sync_status_files`,
    and the test suite), and we don't want to wrap it in
    `anyio.to_thread.run_sync` because that puts sync fsspec calls inside
    a thread, which interacts poorly with fsspec's internal loop-in-a-thread
    + instance cache + adaptive retry behavior. So async callers that may be
    reading from remote storage call this directly, and `AsyncFilesystem.read_file`
    handles the async I/O natively.
    """
    try:
        data = await fs.read_file((scan_dir / SCAN_SUMMARY).as_posix())
    except Exception as e:
        if _is_not_found(e):
            return Summary(complete=False, scanners=list(spec.scanners.keys()))
        raise
    text = data.decode().strip()
    if text:
        return Summary.model_validate_json(text)
    return Summary(complete=False, scanners=list(spec.scanners.keys()))


async def _async_read_scan_errors(fs: AsyncFilesystem, scan_dir: UPath) -> list[Error]:
    """Async counterpart to `_read_scan_errors` for remote scan dirs.

    Duplicates the parsing logic intentionally — see
    `_async_read_scan_summary` for the reasoning. In short: the sync
    helpers must stay sync for their sync callers, and we don't put
    sync fsspec inside `to_thread`.
    """
    try:
        data = await fs.read_file((scan_dir / SCAN_ERRORS).as_posix())
    except Exception as e:
        if _is_not_found(e):
            return []
        raise
    errors: list[Error] = []
    for line in data.decode().splitlines():
        line = line.strip()
        if line:
            errors.append(Error(**json.loads(line)))
    return errors


async def _find_scan_dir(scans_path: UPath, scan_id: str) -> UPath | None:
    _ensure_scans_dir(scans_path)
    async with AsyncFilesystem() as fs:
        async for uri in fs.iter_dirs(scans_path.as_posix(), f"scan_id={scan_id}"):
            return UPath(uri)
    return None


async def _ensure_scan_dir(scans_path: UPath, scan_id: str) -> UPath:
    # look for an existing scan dir
    scan_dir = await _find_scan_dir(scans_path, scan_id)

    # if there is no scan_dir then create one
    if scan_dir is None:
        scan_dir = scans_path / f"scan_id={scan_id}"
        scan_dir.mkdir(parents=True, exist_ok=False)

    # return scan dir
    return scan_dir


def _ensure_scans_dir(scans_dir: UPath) -> None:
    scans_dir.mkdir(parents=True, exist_ok=True)


def _has_resultsets(conn: duckdb.DuckDBPyConnection, source_view: str) -> bool:
    """
    Check if a parquet file contains any resultset rows.

    Args:
        conn: DuckDB connection
        source_view: Generated view over the parquet file

    Returns:
        True if any rows have value_type == 'resultset', False otherwise
    """
    result = fetch_one(
        conn,
        f"SELECT COUNT(*) FROM {quote_identifier(source_view)} "
        "WHERE value_type = 'resultset' LIMIT 1",
    )
    return result is not None and result[0] > 0


def _create_expanded_view_sql(
    conn: duckdb.DuckDBPyConnection, source_view: str, scanner_name: str
) -> str:
    """
    Generate SQL to create an expanded view that unnests resultset rows.

    For rows where value_type == 'resultset', the value field contains a JSON array
    of Result objects. This function generates SQL that:
    1. Passes through non-resultset rows as-is
    2. Unnests resultset rows using json_extract and UNNEST
    3. Extracts Result fields into columns
    4. Extracts value as string (typed conversion handled downstream)

    Args:
        conn: DuckDB connection to query schema
        source_view: Generated view over the parquet file
        scanner_name: Name for the view

    Returns:
        SQL CREATE VIEW statement with UNION of non-resultset and expanded resultset rows
    """
    # Query the actual column names from the parquet file to avoid hardcoding
    # We use LIMIT 0 to get just the schema without reading data
    result = conn.execute(
        f"SELECT * FROM {quote_identifier(source_view)} LIMIT 0"
    ).description
    all_columns = [col[0] for col in result]

    # Columns that should be NULL in expanded rows: scan execution totals
    # (avoid double-counting) and validation fields (SQL cannot synthesize
    # absent-label rows; use scan_results_df for full label validation).
    null_in_expanded = {
        "scan_total_tokens",
        "scan_model_usage",
        "validation_target",
        "validation_result",
        "validation_predicate",
        "validation_split",
    }

    # Build the non-resultset rows query with explicit column selection
    non_resultset_cols = ", ".join(quote_identifier(column) for column in all_columns)
    non_resultset_query = f"""
    SELECT {non_resultset_cols} FROM {quote_identifier(source_view)}
    WHERE value_type != 'resultset' OR value_type IS NULL
    """

    # Extract value as string — downstream _cast_value_column() (Python) and
    # castValue() (TypeScript) handle typed conversion. Kept as string to avoid
    # DuckDB 1.5 mixed-type CASE expression errors.
    cast_value_expr = "json_extract_string(CAST(elem AS JSON), '$.value')"

    # Build column selects for expanded query in the same order as all_columns
    expanded_col_selects: list[str] = []
    for col in all_columns:
        match col:
            case "uuid":
                expanded_col_selects.append(
                    "json_extract_string(CAST(elem AS JSON), '$.uuid') AS uuid"
                )
            case "label":
                expanded_col_selects.append(
                    "json_extract_string(CAST(elem AS JSON), '$.label') AS label"
                )
            case "value":
                expanded_col_selects.append(f"({cast_value_expr}) AS value")
            case "value_type":
                expanded_col_selects.append(
                    "COALESCE("
                    "json_extract_string(CAST(elem AS JSON), '$.type'), "
                    "CASE json_type(json_extract(CAST(elem AS JSON), '$.value')) "
                    "WHEN 'BOOLEAN' THEN 'boolean' "
                    "WHEN 'UBIGINT' THEN 'number' "
                    "WHEN 'BIGINT' THEN 'number' "
                    "WHEN 'DOUBLE' THEN 'number' "
                    "WHEN 'VARCHAR' THEN 'string' "
                    "WHEN 'ARRAY' THEN 'array' "
                    "WHEN 'OBJECT' THEN 'object' "
                    "ELSE 'null' END"
                    ") AS value_type"
                )
            case "answer":
                expanded_col_selects.append(
                    "json_extract_string(CAST(elem AS JSON), '$.answer') AS answer"
                )
            case "explanation":
                expanded_col_selects.append(
                    "json_extract_string(CAST(elem AS JSON), '$.explanation') AS explanation"
                )
            case "metadata":
                expanded_col_selects.append(
                    "COALESCE(json_extract_string(CAST(elem AS JSON), '$.metadata'), '{}') AS metadata"
                )
            case "message_references":
                # Extract references array and filter by type="message"
                # Use CASE to handle NULL references, scalar subquery to filter
                expanded_col_selects.append(
                    "CAST(CASE WHEN json_extract(CAST(elem AS JSON), '$.references') IS NULL THEN '[]'::JSON "
                    "ELSE (SELECT COALESCE(to_json(list(ref)), '[]'::JSON) FROM UNNEST(CAST(json_extract(CAST(elem AS JSON), '$.references') AS JSON[])) AS t(ref) "
                    "WHERE json_extract_string(CAST(ref AS JSON), '$.type') = 'message') END AS JSON) AS message_references"
                )
            case "event_references":
                # Extract references array and filter by type="event"
                # Use CASE to handle NULL references, scalar subquery to filter
                expanded_col_selects.append(
                    "CAST(CASE WHEN json_extract(CAST(elem AS JSON), '$.references') IS NULL THEN '[]'::JSON "
                    "ELSE (SELECT COALESCE(to_json(list(ref)), '[]'::JSON) FROM UNNEST(CAST(json_extract(CAST(elem AS JSON), '$.references') AS JSON[])) AS t(ref) "
                    "WHERE json_extract_string(CAST(ref AS JSON), '$.type') = 'event') END AS JSON) AS event_references"
                )
            case _ if col in null_in_expanded or col.startswith("validation_result_"):
                expanded_col_selects.append(f"NULL AS {quote_identifier(col)}")
            case _:
                expanded_col_selects.append(f"base_row.{quote_identifier(col)}")

    # Guard the UNNEST array cast so DuckDB 1.4.0 does not evaluate it on
    # non-resultset rows before applying the WHERE filter.
    expanded_resultset_query = f"""
    SELECT
        {", ".join(expanded_col_selects)}
    FROM {quote_identifier(source_view)} base_row,
    UNNEST(
        CASE
            WHEN base_row.{quote_identifier("value_type")} = 'resultset'
            THEN CAST(json_extract(base_row.{quote_identifier("value")}, '$') AS JSON[])
            ELSE CAST([] AS JSON[])
        END
    ) AS t(elem)
    WHERE base_row.{quote_identifier("value_type")} = 'resultset'
    """

    # Combine both queries with UNION ALL
    return f"""CREATE VIEW {quote_identifier(scanner_name)} AS
    SELECT * FROM (
        {non_resultset_query}
        UNION ALL
        {expanded_resultset_query}
    )"""


def _get_uniform_value_type(
    conn: duckdb.DuckDBPyConnection, source_view: str
) -> str | None:
    """
    Check if value_type is uniform across all rows in a parquet file.

    Args:
        conn: DuckDB connection
        source_view: Generated view over the parquet file

    Returns:
        The uniform value_type if all rows have the same type, None otherwise
    """
    result = conn.execute(
        f"SELECT DISTINCT value_type FROM {quote_identifier(source_view)} "
        "WHERE value_type IS NOT NULL"
    ).fetchall()

    if len(result) == 1:
        return str(result[0][0])
    else:
        return None


def _cast_value_sql(value_type: str) -> str:
    """
    Generate SQL CASE expression to cast the value column based on value_type.

    Args:
        value_type: The uniform value type ('boolean', 'number', etc.)

    Returns:
        SQL CASE expression for casting the value column
    """
    if value_type == "boolean":
        return """CASE
            WHEN value IN ('true', 'True') THEN TRUE
            WHEN value IN ('false', 'False') THEN FALSE
            ELSE NULL
        END"""
    elif value_type == "number":
        return "TRY_CAST(value AS DOUBLE)"
    else:
        # For string, null, array, object - keep as-is
        return "value"


def _pyarrow_reads_natively(path: str) -> bool:
    return path.startswith(("s3://", "gs://", "gcs://", "abfs://", "abfss://"))


def _parquet_source(
    parquet_path: UPath,
) -> tuple[str | io.BytesIO, pafs.FileSystem | None]:
    """Return (source, filesystem) for opening a parquet file.

    For cloud paths with native PyArrow support (S3, GCS, ABFS), returns a
    pyarrow filesystem that uses HTTP range requests, so readers that select
    columns or row groups only fetch the byte ranges they need. For other
    remote protocols (e.g. az://, which PyArrow has no native support for),
    downloads via fsspec and returns a BytesIO. For local paths, returns
    (path, None).

    File names in a scan directory come from whoever wrote the scan, and
    pyarrow percent-decodes a URI's path and splits off `?query` options and
    `#fragment`, so pyarrow only ever sees the literal name: quoted inside a
    URI, or as a plain local path.
    """
    path_str = parquet_path.as_posix()

    if _pyarrow_reads_natively(path_str):
        scheme, rest = path_str.split("://", 1)
        # Leave the authority (userinfo@host:port) exactly as written so its
        # percent-encoding round-trips. Re-quoting would turn a secret like
        # `p%40ss` into the literal `p%40ss` instead of `p@ss`. Quote only the
        # object path, so `%`, `?`, `#`, spaces, unicode, `@`, `:` in the key
        # reach pyarrow literally.
        authority, slash, key = rest.partition("/")
        pa_fs, pa_path = pafs.FileSystem.from_uri(
            f"{scheme}://{authority}{slash}{quote(key, safe='/')}"
        )
        return pa_path, pa_fs

    if parquet_path.protocol not in ("", "file"):
        with file(path_str, "rb") as f:
            return io.BytesIO(f.read()), None

    if parquet_path.protocol == "file":
        return parquet_path.path, None

    return path_str, None


class _ResultsBatchesPrepass(NamedTuple):
    """File-scoped cast decisions for streamed result batches."""

    value_type_uniform: bool
    """Whether the top-level value_type column has one distinct non-null value."""

    resultset_value_types_uniform: bool
    """Whether the expanded resultset result value types are uniform."""


def _results_batches_prepass(
    parquet: pq.ParquetFile, columns: list[str]
) -> _ResultsBatchesPrepass:
    """Compute the file-scoped decisions that per-batch transforms depend on.

    The single-DataFrame path decides value casting over the whole frame:
    `_cast_value_column()` keys off the distinct value_type values it sees,
    and resultset expansion applies the same logic to the *expanded* result
    value types. Streamed batches are subsets of the file, so both decisions
    are computed here over the whole file instead.

    Reads one row group at a time, keeping only the distinct types seen so
    far, so the pre-pass stays memory-bounded like the main read. The value
    column is only read for row groups that contain resultset rows.

    `columns` is the post-exclusion column list: decisions must reflect the
    same columns the single-DataFrame path would see after exclusions.
    """
    if "value_type" not in columns:
        return _ResultsBatchesPrepass(
            value_type_uniform=False, resultset_value_types_uniform=False
        )
    has_value = "value" in columns

    top_level_types: set[str] = set()
    expanded_types: set[str] = set()

    for row_group in range(parquet.metadata.num_row_groups):
        value_type_column = parquet.read_row_group(
            row_group, columns=["value_type"]
        ).column("value_type")
        top_level_types.update(
            str(v)
            for v in pc.unique(value_type_column.drop_null()).to_pylist()
            if v is not None
        )

        # both decisions are "mixed" for good once two distinct types are
        # seen, so stop reading row groups we can no longer learn from
        if len(top_level_types) > 1 and (not has_value or len(expanded_types) > 1):
            break

        # expanded types are only needed until two distinct values are seen
        if not has_value or len(expanded_types) > 1:
            continue
        resultset_mask = pc.equal(value_type_column, pa.scalar("resultset"))
        if not pc.any(resultset_mask).as_py():
            continue
        values = (
            parquet.read_row_group(row_group, columns=["value"])
            .filter(resultset_mask)
            .column("value")
            .to_pylist()
        )
        for raw in values:
            for result in _parse_resultset_value(raw):
                if isinstance(result, dict):
                    expanded_types.add(_result_value_type(result))

    return _ResultsBatchesPrepass(
        value_type_uniform=len(top_level_types) == 1,
        resultset_value_types_uniform=len(expanded_types) == 1,
    )


def _parse_resultset_value(raw: Any) -> list[Any]:
    """Parse a resultset row's raw value into its non-null Result dicts.

    Mirrors how `_expand_resultset_rows()` treats the value column: JSON
    strings are parsed (anything else yields no results), non-list payloads
    are treated as a single result, and null elements are dropped (explode +
    notna upstream).
    """
    parsed = json.loads(raw) if isinstance(raw, str) and raw else []
    if not isinstance(parsed, list):
        parsed = [parsed]
    return [result for result in parsed if result is not None]


def _result_value_type(result: dict[str, Any]) -> str:
    """Value type of a raw Result dict, mirroring expansion's inference.

    Mirrors `infer_value_type()` inside `_expand_resultset_rows()`, which
    takes the value straight from the parsed Result dict just as this does,
    so dict-valued results infer "object" on both paths.
    Used by the file-level pre-pass to decide expanded value-type uniformity.
    """
    vtype = result.get("type")
    if vtype is not None:
        return str(vtype)
    value = result.get("value")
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


def _open_scanner_parquet(scan_dir: UPath, scanner: str) -> pq.ParquetFile:
    """Open a scanner's parquet file for streaming reads.

    Uses `_parquet_source()` scheme dispatch so cloud sources are read
    lazily via HTTP range requests where PyArrow supports them. `pre_buffer`
    is disabled explicitly (pyarrow >= 25 defaults it to True) because its
    read-range cache retains every buffered range for the lifetime of the
    read, so memory for a full `iter_batches()` pass grows to roughly the
    file size rather than staying bounded by the batch size; we prefer
    bounded memory over coalesced range requests here.
    """
    pa_path, pa_fs = _parquet_source(scan_dir / f"{scanner}.parquet")
    if pa_fs is not None:
        return pq.ParquetFile(pa_path, filesystem=pa_fs, pre_buffer=False)
    return pq.ParquetFile(pa_path, pre_buffer=False)


def _load_scanner_df(
    scan_dir: UPath,
    scanner_name: str,
    *,
    exclude_columns: list[str],
) -> pd.DataFrame:
    """Load a scanner's DataFrame from a parquet file.

    Args:
        scan_dir: Directory containing the scan parquet files.
        scanner_name: Name of the scanner (without .parquet extension).
        exclude_columns: Column names to exclude when reading (callers resolve
            any default before calling; `[]` excludes nothing). Non-existent
            columns are silently ignored.

    Returns:
        DataFrame with the scanner results, value column cast appropriately.
    """
    source, pa_fs = _parquet_source(scan_dir / f"{scanner_name}.parquet")
    # pre_buffer coalesces column-chunk reads: HTTP range requests on remote
    # filesystems, and larger sequential reads on local paths (which makes a
    # big difference on FUSE mounts like mountpoint-s3).
    with pq.ParquetFile(source, filesystem=pa_fs, pre_buffer=True) as parquet:
        # Project columns at the source: with a range-request filesystem this
        # avoids downloading excluded columns at all (heavy columns like `input`
        # can be >99% of the file), rather than filtering after a full read.
        columns: list[str] | None = None
        if exclude_columns:
            exclude = set(exclude_columns)
            columns = [c for c in parquet.schema_arrow.names if c not in exclude]

        df = parquet.read(columns=columns).to_pandas(types_mapper=pd.ArrowDtype)
    return _cast_value_column(df)


def _cast_value_column(df: pd.DataFrame) -> pd.DataFrame:
    """
    Cast the 'value' column to its appropriate type based on 'value_type'.

    The value column is stored as string in parquet files to handle mixed types
    during compaction. This function restores the original types for analysis.

    Args:
        df: DataFrame with 'value' and 'value_type' columns

    Returns:
        DataFrame with value column cast to appropriate type
    """
    if "value" not in df.columns or "value_type" not in df.columns:
        return df

    # Check if value_type is uniform across all rows
    value_types = df["value_type"].dropna().unique()

    if len(value_types) == 0:
        # No value_type information, keep as-is
        return df
    elif len(value_types) == 1:
        # Uniform type - safe to cast entire column
        vtype = value_types[0]

        try:
            if vtype == "boolean":
                # Handle string representations of booleans (parquet stores
                # values as strings) as well as actual bools (resultset
                # expansion parses JSON into native True/False).
                df["value"] = df["value"].map(
                    {
                        "true": True,
                        "false": False,
                        "True": True,
                        "False": False,
                        True: True,
                        False: False,
                        None: None,
                    }
                )
            elif vtype == "number":
                # Use nullable Int64/Float64 to preserve NaN
                # Try int first, fall back to float
                df["value"] = pd.to_numeric(df["value"], errors="coerce")
            elif vtype in ("string", "null"):
                # Already strings or nulls, keep as-is
                pass
            elif vtype in ("array", "object"):
                # Complex types are JSON strings, keep as-is
                # Could optionally parse JSON here if needed
                pass
        except Exception:
            # If casting fails for any reason, keep original string representation
            pass
    else:
        # Mixed types - keep as strings for safety
        pass

    return df


async def _sync_status_files(
    fs: AsyncFilesystem,
    scan_dir: UPath,
    scan_buffer_dir: UPath,
    scan_spec: ScanSpec,
    complete: bool,
) -> None:
    """Copy summary and errors from buffer to scan directory.

    Buffer reads are local (see `RecorderBuffer.buffer_dir`); the scan dir
    may be remote, so writes go through the async filesystem to keep the
    event loop free during mid-scan syncs.
    """
    # copy scan summary (update with complete status)
    summary = read_scan_summary(scan_buffer_dir, scan_spec)
    summary.complete = complete
    await _write_scan_file(
        fs, scan_dir, SCAN_SUMMARY, summary.model_dump_json().encode("utf-8")
    )

    # copy errors
    errors = "".join(
        error.model_dump_json(warnings=False) + "\n"
        for error in read_buffer_errors(scan_buffer_dir)
    )
    await _write_scan_file(fs, scan_dir, SCAN_ERRORS, errors.encode("utf-8"))


async def _write_scan_file(
    fs: AsyncFilesystem, scan_dir: UPath, name: str, data: bytes
) -> None:
    """Write `name` in the scan directory, atomically on a local filesystem."""
    if not _is_local_scan_dir(scan_dir):
        await fs.write_file((scan_dir / name).as_posix(), data)
        return
    target = _local_scan_file(scan_dir, name)
    tmp, file = _open_temp_file_beside(target)
    try:
        with file:
            file.write(data)
        os.replace(tmp, target)
    finally:
        _unlink_quietly(tmp)
