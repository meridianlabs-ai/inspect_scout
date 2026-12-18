"""Degrade-to-reference behavior of the record path."""

from __future__ import annotations

import json
import sys
import tempfile
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any, Literal

import duckdb
import pandas as pd
import pytest
from inspect_ai.event import ScoreEditEvent, timeline_build
from inspect_ai.log import read_eval_log, write_eval_log
from inspect_ai.model import ModelOutput
from inspect_ai.scorer import ScoreEdit
from inspect_scout import Loader, Scanner, llm_scanner, loader, scan, scanner
from inspect_scout._concurrency.common import ScannerJob
from inspect_scout._scan import _scan_one
from inspect_scout._scanner.result import ReferenceTranscript, Result
from inspect_scout._scanner.scanner import mark_streaming_support
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.handle import MaterializedTranscriptHandle
from inspect_scout._transcript.types import (
    Transcript,
    TranscriptContent,
    TranscriptInfo,
)
from inspect_scout._util import constants as constants_mod


@scanner(messages="all", events="all")
def _streaming_scanner() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        return Result(value="ok")

    mark_streaming_support(scan, True)
    return scan


@pytest.mark.asyncio
@pytest.mark.parametrize("record_input", ["copy", "reference"])
async def test_record_failure_degrades_to_reference(
    record_input: Literal["copy", "reference"],
) -> None:
    info = TranscriptInfo(transcript_id="t1", source_uri="file:///log.eval")

    async def failing_load() -> Transcript:
        raise RuntimeError("boom")

    handle = MaterializedTranscriptHandle(failing_load, info)
    job = ScannerJob(
        union_transcript=handle, scanner=_streaming_scanner(), scanner_name="s"
    )
    reports = [
        await item.scan()
        async for item in _scan_one(
            job, validation=None, fail_on_error=False, record_input=record_input
        )
    ]
    assert len(reports) == 1
    report = reports[0]
    assert report is not None
    report_input = report.input
    assert isinstance(report_input, ReferenceTranscript)
    assert (
        report_input.content_json
        == TranscriptContent(messages="all", events="all", timeline=None).to_json()
    )
    # The scan's value is kept. Copy mode reads the transcript back for the
    # record and surfaces the failure as the row error; reference mode never
    # reads it.
    assert report.result is not None
    assert (report.error is not None) == (record_input == "copy")


def _mock_yes_responses(n: int) -> list[ModelOutput]:
    return [
        ModelOutput.from_content(model="mockllm", content="Reasoning.\n\nANSWER: yes")
        for _ in range(n)
    ]


def test_oversized_transcript_records_reference_and_scan_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oversized transcript used to leave the scan incomplete and unresumable.

    It must instead complete with the scanner's result and a reference input,
    even under fail_on_error: oversize is a degrade, not a failure.
    """
    # llm_scanner is handle-capable, so the job streams and reaches the
    # spool-side guard; a plain Transcript scanner would only exercise the
    # parent-side backstop in ResultReport.to_df_columns.
    monkeypatch.setattr(constants_mod, "SPOOL_THRESHOLD_BYTES", 0)  # force spooled
    monkeypatch.setattr(
        constants_mod, "RECORD_CELL_MAX_BYTES", 1000
    )  # every cell "oversized"

    @scanner(name="probe", messages="all", events="all")
    def probe() -> Scanner[Transcript]:
        return llm_scanner(
            question="Is this conversation helpful?",
            answer="boolean",
            content=TranscriptContent(messages="all", events="all"),
        )

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    with tempfile.TemporaryDirectory() as scans:
        status = scan(
            scanners=[probe()],
            transcripts=transcripts_from(logs_dir),
            scans=scans,
            limit=1,
            max_processes=1,  # in-process so the monkeypatched constants apply
            model="mockllm/model",
            model_args={"custom_outputs": _mock_yes_responses(40)},
            fail_on_error=True,
            display="none",
        )
        assert status.complete, "oversized input must not prevent completion"
        assert status.location is not None

        files = list(Path(status.location).rglob("*.parquet"))
        assert files
        rows = (
            duckdb.connect()
            .execute(
                "SELECT value, input, input_storage, input_content FROM read_parquet(?)",
                [files[0].as_posix()],
            )
            .fetchall()
        )
        assert len(rows) == 1
        value, input_cell, storage, content = rows[0]
        # The compacted parquet's "value" column is always string-typed
        # (`scanner_table` forces mixed-type columns to string), so the
        # boolean round-trips as pyarrow's cast of `True`: "true".
        assert value == "true"  # scanner's real result preserved
        assert input_cell is None  # nothing inline
        assert storage == "reference"
        assert content == TranscriptContent(messages="all", events="all").to_json()


@loader(name="first_message_loader", messages="all")
def _first_message_loader() -> Loader[Transcript]:
    async def load(transcript: Transcript) -> AsyncIterator[Transcript]:
        yield transcript.model_copy(update={"messages": transcript.messages[:1]})

    return load


@loader(name="raising_loader", messages=["user"])
def _raising_loader() -> Loader[Transcript]:
    async def load(transcript: Transcript) -> AsyncIterator[Transcript]:
        raise RuntimeError("boom")
        yield transcript

    return load


@pytest.mark.parametrize(
    ("scanner_name", "storage", "content"),
    [
        ("plain", "reference", TranscriptContent(messages=["assistant"]).to_json()),
        # The loader may change the transcript, so the source is not its copy.
        ("loaded", "unavailable", None),
        # A loader that raised yielded nothing: the error row's input is the
        # transcript as read from the source.
        ("raising", "reference", TranscriptContent(messages=["user"]).to_json()),
    ],
)
def test_oversized_materialized_transcript_records_what_can_be_read_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scanner_name: str,
    storage: str,
    content: str | None,
) -> None:
    monkeypatch.setattr(constants_mod, "RECORD_CELL_MAX_BYTES", 100)

    async def scan_fn(transcript: Transcript) -> Result:
        return Result(value=len(transcript.messages))

    @scanner(name="plain", messages=["assistant"])
    def plain() -> Scanner[Transcript]:
        return scan_fn

    @scanner(name="loaded", loader=_first_message_loader())
    def loaded() -> Scanner[Transcript]:
        return scan_fn

    @scanner(name="raising", loader=_raising_loader())
    def raising() -> Scanner[Transcript]:
        return scan_fn

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    status = scan(
        scanners=[
            {"plain": plain, "loaded": loaded, "raising": raising}[scanner_name]()
        ],
        transcripts=transcripts_from(logs_dir),
        scans=str(tmp_path),
        limit=1,
        max_processes=1,  # in-process so the monkeypatched constant applies
        display="none",
    )
    # An error row leaves the scan incomplete.
    assert status.complete is (scanner_name != "raising")
    (file,) = Path(status.location).rglob("*.parquet")
    (row,) = (
        duckdb.connect()
        .execute(
            "SELECT input, input_storage, input_content FROM read_parquet(?)",
            [file.as_posix()],
        )
        .fetchall()
    )
    assert row == (None, storage, content)


@pytest.mark.parametrize(
    ("sibling_wants_metadata", "recorded"), [(True, None), (False, False)]
)
def test_reference_records_the_metadata_flag_of_the_shared_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sibling_wants_metadata: bool,
    recorded: bool | None,
) -> None:
    """A scanner that declined metadata receives it when a sibling wants it.

    The transcript is read once for all scanners, so the reference records
    the flag of that read: resolving it then returns what the scanner got.
    """
    monkeypatch.setattr(constants_mod, "SPOOL_THRESHOLD_BYTES", 0)  # force spooled
    monkeypatch.setattr(
        constants_mod, "RECORD_CELL_MAX_BYTES", 1000
    )  # every cell "oversized"

    def streaming(name: str, metadata: bool | None) -> Scanner[Transcript]:
        @scanner(name=name, messages="all", events="all", metadata=metadata)
        def factory() -> Scanner[Transcript]:
            async def scan_fn(transcript: Transcript) -> Result:
                return Result(value="ok")

            mark_streaming_support(scan_fn, True)
            return scan_fn

        return factory()

    scanners = [streaming("declined", False)]
    if sibling_wants_metadata:
        scanners.append(streaming("wanted", None))

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    status = scan(
        scanners=scanners,
        transcripts=transcripts_from(logs_dir),
        scans=str(tmp_path),
        limit=1,
        max_processes=1,  # in-process so the monkeypatched constants apply
        display="none",
    )
    assert status.complete
    assert status.location is not None

    rows = (
        duckdb.connect()
        .execute(
            "SELECT input_storage, input_content FROM read_parquet(?)",
            [(Path(status.location) / "declined.parquet").as_posix()],
        )
        .fetchall()
    )
    assert len(rows) == 1
    storage, content = rows[0]
    assert storage == "reference"
    assert json.loads(content) == {
        "messages": "all",
        "events": "all",
        "timeline": None,
        "metadata": recorded,
    }


def test_reference_mode_handle_path_records_reference() -> None:
    """A streamed handle input is recorded as a reference with content filters."""

    @scanner(name="probe", messages="all", events="all")
    def probe() -> Scanner[Transcript]:
        return llm_scanner(
            question="Is this conversation helpful?",
            answer="boolean",
            content=TranscriptContent(messages="all", events="all"),
        )

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    with tempfile.TemporaryDirectory() as scans:
        status = scan(
            scanners=[probe()],
            transcripts=transcripts_from(logs_dir),
            scans=scans,
            limit=1,
            max_processes=1,  # in-process, streaming-eligible
            model="mockllm/model",
            model_args={"custom_outputs": _mock_yes_responses(40)},
            record_input="reference",
            display="none",
        )
        assert status.complete
        assert status.location is not None

        files = list(Path(status.location).rglob("*.parquet"))
        assert files
        rows = (
            duckdb.connect()
            .execute(
                "SELECT input, input_storage, input_content, transcript_source_uri, "
                "transcript_id FROM read_parquet(?)",
                [files[0].as_posix()],
            )
            .fetchall()
        )
        assert len(rows) == 1
        input_cell, storage, content, source_uri, transcript_id = rows[0]
        assert input_cell is None
        assert storage == "reference"
        assert content == TranscriptContent(messages="all", events="all").to_json()
        assert source_uri and transcript_id


def test_reference_mode_materialized_path_records_reference() -> None:
    """A materialized `Transcript` input records the scanner's own filters."""
    from inspect_scout._scanner.result import Result

    @scanner(messages="all")
    def probe() -> Scanner[Transcript]:
        async def scan_fn(t: Transcript) -> Result:
            return Result(value=len(t.messages))

        return scan_fn

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    with tempfile.TemporaryDirectory() as scans:
        status = scan(
            scanners=[probe()],
            transcripts=transcripts_from(logs_dir),
            scans=scans,
            limit=1,
            max_processes=1,
            record_input="reference",
            display="none",
        )
        assert status.complete
        assert status.location is not None

        files = list(Path(status.location).rglob("*.parquet"))
        assert files
        rows = (
            duckdb.connect()
            .execute(
                "SELECT input, input_storage, input_content FROM read_parquet(?)",
                [files[0].as_posix()],
            )
            .fetchall()
        )
        assert len(rows) == 1
        input_cell, storage, content = rows[0]
        assert input_cell is None
        assert storage == "reference"
        assert content == TranscriptContent(messages="all").to_json()


def test_reference_mode_records_custom_loader_output_inline() -> None:
    """A custom loader's transcript is recorded inline, not by reference.

    The loader may change what it yields, and resolving a reference re-reads
    the unmodified source, so a reference would misreport the scanner's input.
    """

    @scanner(name="probe", loader=_first_message_loader())
    def probe() -> Scanner[Transcript]:
        async def scan_fn(t: Transcript) -> Result:
            return Result(value=len(t.messages))

        return scan_fn

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    with tempfile.TemporaryDirectory() as scans:
        status = scan(
            scanners=[probe()],
            transcripts=transcripts_from(logs_dir),
            scans=scans,
            limit=1,
            max_processes=1,
            record_input="reference",
            display="none",
        )
        assert status.complete
        assert status.location is not None

        files = list(Path(status.location).rglob("*.parquet"))
        assert files
        rows = (
            duckdb.connect()
            .execute(
                "SELECT input, input_storage FROM read_parquet(?)",
                [files[0].as_posix()],
            )
            .fetchall()
        )
        assert len(rows) == 1
        input_cell, storage = rows[0]
        assert storage == "inline"
        assert len(json.loads(input_cell)["messages"]) == 1


def test_resolve_round_trips_what_the_scanner_saw(tmp_path: Path) -> None:
    """A row written by a reference-mode scan resolves to the scanner's input."""
    from inspect_scout import resolve_input_reference

    # Give the log a stored timeline: a read that loads all events returns
    # it whether or not the scanner asked for timelines.
    examples = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    source = sorted(examples.glob("*.eval"))[0]
    log = read_eval_log(str(source))
    assert log.samples
    log.samples = log.samples[:1]
    log.samples[0].timelines = [timeline_build(log.samples[0].events)]
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    write_eval_log(log, str(logs_dir / source.name))

    seen: list[Transcript] = []

    @scanner(messages="all", events="all")
    def probe() -> Scanner[Transcript]:
        async def scan_fn(t: Transcript) -> Result:
            seen.append(t)
            return Result(value=len(t.messages))

        return scan_fn

    status = scan(
        scanners=[probe()],
        transcripts=transcripts_from(logs_dir),
        scans=str(tmp_path / "scans"),
        max_processes=1,
        record_input="reference",
        display="none",
    )
    assert status.complete
    assert status.location is not None

    files = list(Path(status.location).rglob("*.parquet"))
    assert files
    columns = (
        "input_storage",
        "input_content",
        "transcript_source_uri",
        "transcript_id",
    )
    (values,) = (
        duckdb.connect()
        .execute(
            f"SELECT {', '.join(columns)} FROM read_parquet(?)",
            [files[0].as_posix()],
        )
        .fetchall()
    )
    row = dict(zip(columns, values, strict=True))
    (saw,) = seen
    assert saw.messages and saw.events
    for limit in (None, 8 * 1024 * 1024):
        resolved = resolve_input_reference(row, max_bytes=limit)
        assert resolved.messages == saw.messages
        assert resolved.events == saw.events
        assert resolved.timelines == saw.timelines


@scanner(name="message_count", messages="all")
def _message_count_scanner() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        return Result(value=len(transcript.messages))

    return scan


def test_reference_rows_from_worker_processes_resolve(tmp_path: Path) -> None:
    """A reference crosses the worker queue and resolves to what the scanner saw."""
    from inspect_scout import resolve_input_reference, scan_results_df

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    status = scan(
        scanners=[_message_count_scanner()],
        transcripts=transcripts_from(logs_dir),
        scans=str(tmp_path),
        limit=4,
        max_processes=2,
        record_input="reference",
        display="none",
    )
    assert status.complete
    assert status.location is not None
    df = scan_results_df(status.location).scanners["message_count"]
    assert df["input_storage"].tolist() == ["reference"] * 4
    for _, row in df.iterrows():
        assert len(resolve_input_reference(row).messages) == row["value"]


@pytest.mark.parametrize("assigned", [False, True], ids=["constructed", "assigned"])
def test_bare_string_filter_beside_another_scanner_resolves_to_what_it_saw(
    tmp_path: Path, assigned: bool
) -> None:
    """A filter given as a bare string names one type, in the scan and on resolve."""
    from inspect_scout import resolve_input_reference
    from inspect_scout._scanner.scanner import SCANNER_CONTENT_ATTR

    # "score" is a substring of "score_edit": the log holds an event of each.
    examples = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    source = sorted(examples.glob("*.eval"))[0]
    log = read_eval_log(str(source))
    assert log.samples
    log.samples = log.samples[:1]
    log.samples[0].events.append(
        ScoreEditEvent(score_name="match", edit=ScoreEdit(value=1))
    )
    assert {"score", "score_edit"} <= {e.event for e in log.samples[0].events}
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    write_eval_log(log, str(logs_dir / source.name))

    seen: list[Transcript] = []

    @scanner(name="bare", messages="all")
    def bare() -> Scanner[Transcript]:
        async def scan_fn(t: Transcript) -> Result:
            seen.append(t)
            return Result(value=len(t.events))

        content = TranscriptContent(events=None if assigned else "score_edit")
        if assigned:
            content.events = "score_edit"
        # What `llm_scanner(content=...)` does with its argument.
        setattr(scan_fn, SCANNER_CONTENT_ATTR, content)
        return scan_fn

    @scanner(name="tools", events=["tool"])
    def tools() -> Scanner[Transcript]:
        async def scan_fn(t: Transcript) -> Result:
            return Result(value=len(t.events))

        return scan_fn

    # The list filter first: the union of the two then meets the string as given.
    status = scan(
        scanners=[tools(), bare()],
        transcripts=transcripts_from(logs_dir),
        scans=str(tmp_path / "scans"),
        max_processes=1,
        record_input="reference",
        display="none",
    )
    assert status.location is not None
    columns = (
        "input_storage",
        "input_content",
        "transcript_source_uri",
        "transcript_id",
    )
    (values,) = (
        duckdb.connect()
        .execute(
            f"SELECT {', '.join(columns)} FROM read_parquet(?)",
            [(Path(status.location) / "bare.parquet").as_posix()],
        )
        .fetchall()
    )
    resolved = resolve_input_reference(dict(zip(columns, values, strict=True)))

    (saw,) = seen
    assert [e.event for e in saw.events] == ["score_edit"]
    assert resolved.events == saw.events


@pytest.mark.asyncio
async def test_resolve_from_explicit_transcripts_location() -> None:
    """`transcripts=` overrides a stale/unreadable `transcript_source_uri`."""
    from inspect_scout.aio import resolve_input_reference_async

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    async with transcripts_from(logs_dir).reader() as reader:
        info = [i async for i in reader.index()][0]
    row = {
        "input_storage": "reference",
        "transcript_source_uri": "langsmith://moved-or-not-a-path",
        "transcript_id": info.transcript_id,
        "input_content": TranscriptContent(messages="all").to_json(),
    }
    resolved = await resolve_input_reference_async(row, transcripts=str(logs_dir))
    assert resolved.transcript_id == info.transcript_id
    assert resolved.messages


@pytest.mark.asyncio
async def test_resolve_closes_the_source_index() -> None:
    """The index is closed on return, not left for the garbage collector.

    The event loop closes a collected generator in a task of its own, which
    a caller's `asyncio.run()` can end without running ("Task was destroyed
    but it is pending!").
    """
    from inspect_scout.aio import resolve_input_reference_async

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    async with transcripts_from(logs_dir).reader() as reader:
        info = [i async for i in reader.index()][0]

    collected: list[AsyncGenerator[Any, Any]] = []
    hooks = sys.get_asyncgen_hooks()

    def finalizer(generator: AsyncGenerator[Any, Any]) -> None:
        collected.append(generator)
        if hooks.finalizer is not None:
            hooks.finalizer(generator)

    sys.set_asyncgen_hooks(firstiter=hooks.firstiter, finalizer=finalizer)
    try:
        await resolve_input_reference_async(
            {
                "input_storage": "reference",
                "transcript_source_uri": str(logs_dir),
                "transcript_id": info.transcript_id,
                "input_content": TranscriptContent(messages="all").to_json(),
            }
        )
    finally:
        sys.set_asyncgen_hooks(firstiter=hooks.firstiter, finalizer=hooks.finalizer)
    assert collected == []


@pytest.mark.asyncio
async def test_resolve_raises_when_transcript_is_not_in_source() -> None:
    """A replaced log must fail loudly rather than resolve to another sample."""
    from inspect_scout.aio import resolve_input_reference_async

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    log = sorted(logs_dir.glob("*.eval"))[0]
    with pytest.raises(ValueError, match="not found"):
        await resolve_input_reference_async(
            {
                "input_storage": "reference",
                "transcript_source_uri": str(log),
                "transcript_id": "does-not-exist",
                "input_content": None,
            }
        )


@pytest.mark.parametrize("null", [pd.NA, float("nan")])
@pytest.mark.parametrize(
    ("column", "message"),
    [
        ("input_storage", "not a reference"),
        ("transcript_source_uri", "no transcript_source_uri"),
    ],
)
def test_resolve_reads_a_null_cell_of_a_dataframe_row_as_missing(
    column: str, message: str, null: Any
) -> None:
    """A DataFrame row holds NA or NaN for NULL; it is reported as None is."""
    from inspect_scout import resolve_input_reference

    row = {
        "input_storage": "reference",
        "transcript_source_uri": "file:///log.eval",
        "transcript_id": "t1",
        "input_content": None,
        column: null,
    }
    with pytest.raises(ValueError, match=message):
        resolve_input_reference(row)


def test_resolve_reads_null_input_content_with_stored_timelines(
    tmp_path: Path,
) -> None:
    """NULL filters mean full content, a log's stored timelines included."""
    from inspect_scout import resolve_input_reference

    examples = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    source = sorted(examples.glob("*.eval"))[0]
    log = read_eval_log(str(source))
    assert log.samples
    log.samples = log.samples[:1]
    stored = timeline_build(log.samples[0].events)
    stored.name = "stored"  # a timeline the reader builds itself has another name
    log.samples[0].timelines = [stored]
    log_path = tmp_path / source.name
    write_eval_log(log, str(log_path))

    resolved = resolve_input_reference(
        {
            "input_storage": "reference",
            "transcript_source_uri": str(log_path),
            "transcript_id": log.samples[0].uuid,
            "input_content": None,
        }
    )
    assert resolved.messages and resolved.events
    assert [timeline.name for timeline in resolved.timelines] == ["stored"]


def test_reference_resolves_to_the_metadata_the_scanner_received(
    tmp_path: Path,
) -> None:
    """A scanner that declined metadata receives what a sibling's read loaded."""
    from inspect_scout import resolve_input_reference

    examples = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    source = sorted(examples.glob("*.eval"))[0]
    log = read_eval_log(str(source))
    assert log.samples
    log.samples = log.samples[:1]
    # Longer than a log summary keeps, so a read that declines metadata differs.
    big = "x" * 5000
    log.samples[0].metadata = {"big": big}
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    write_eval_log(log, str(logs_dir / source.name))

    seen: dict[str, Any] = {}

    def probe(name: str, metadata: bool | None) -> Scanner[Transcript]:
        @scanner(name=name, messages="all", metadata=metadata)
        def factory() -> Scanner[Transcript]:
            async def scan_fn(t: Transcript) -> Result:
                seen[name] = t.metadata["sample_metadata"]["big"]
                return Result(value=1)

            return scan_fn

        return factory()

    status = scan(
        scanners=[probe("declined", False), probe("wanted", None)],
        transcripts=transcripts_from(logs_dir),
        scans=str(tmp_path / "scans"),
        max_processes=1,
        record_input="reference",
        display="none",
    )
    assert status.complete
    assert status.location is not None
    assert seen == {"declined": big, "wanted": big}

    columns = (
        "scanner_name",
        "input_storage",
        "input_content",
        "transcript_source_uri",
        "transcript_id",
    )
    rows = (
        duckdb.connect()
        .execute(
            f"SELECT {', '.join(columns)} FROM read_parquet(?)",
            [(Path(status.location) / "*.parquet").as_posix()],
        )
        .fetchall()
    )
    assert sorted(row[0] for row in rows) == ["declined", "wanted"]
    for values in rows:
        resolved = resolve_input_reference(dict(zip(columns, values, strict=True)))
        assert resolved.metadata["sample_metadata"]["big"] == big


@pytest.mark.asyncio
async def test_cold_reference_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    from collections.abc import Coroutine

    from inspect_ai.log import read_eval_log_sample_summaries_async
    from inspect_scout._transcript import caching
    from inspect_scout.aio import resolve_input_reference_async

    logs = Path(__file__).parents[1] / "recorder" / "logs"
    log = Path(
        shutil.copy(next(logs.glob("*websearch-addition-problem*.eval")), tmp_path)
    )
    sample = (await read_eval_log_sample_summaries_async(str(log)))[0]

    def reject_nested_run(coro: Coroutine[Any, Any, Any]) -> None:
        coro.close()
        pytest.fail("reference lookup nested a coroutine runner")

    monkeypatch.setattr(caching, "run_coroutine", reject_nested_run)
    result = await resolve_input_reference_async(
        {
            "input_storage": "reference",
            "transcript_source_uri": str(log),
            "transcript_id": sample.uuid,
            "input_content": TranscriptContent(messages="all").to_json(),
        }
    )
    assert len(result.messages) == 2


def test_resolve_reference_size_limit() -> None:
    from zipfile import ZipFile

    from inspect_ai.log import read_eval_log_sample_summaries
    from inspect_scout import resolve_input_reference
    from inspect_scout._transcript.types import TranscriptTooLargeError

    logs = Path(__file__).parents[1] / "recorder" / "logs"
    log = next(logs.glob("*websearch-addition-problem*.eval"))
    sample = read_eval_log_sample_summaries(str(log))[0]
    row = {
        "input_storage": "reference",
        "transcript_source_uri": str(log),
        "transcript_id": sample.uuid,
        "input_content": TranscriptContent(messages="all").to_json(),
    }
    with ZipFile(log) as archive:
        size = archive.getinfo(
            f"samples/{sample.id}_epoch_{sample.epoch}.json"
        ).file_size
    with pytest.raises(TranscriptTooLargeError):
        resolve_input_reference(row, max_bytes=1)
    assert (
        resolve_input_reference(row, max_bytes=size).messages
        == resolve_input_reference(row).messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("file_uri", [False, True])
async def test_capped_reference_uses_transcript_database(
    tmp_path: Path, file_uri: bool
) -> None:
    from inspect_ai.model import ChatMessageUser
    from inspect_scout._transcript.database.factory import transcripts_db
    from inspect_scout._transcript.types import TranscriptTooLargeError
    from inspect_scout.aio import resolve_input_reference_async

    location = str(tmp_path / "transcripts")
    async with transcripts_db(location) as db:
        await db.insert(
            [
                Transcript(transcript_id=tid, messages=[ChatMessageUser(content=tid)])
                for tid in ("first", "second")
            ]
        )
    if file_uri:
        location = Path(location).as_uri()
    row = {
        "input_storage": "reference",
        "transcript_source_uri": "stale.eval",
        "transcript_id": "second",
        "input_content": TranscriptContent(messages="all").to_json(),
    }
    with pytest.raises(TranscriptTooLargeError):
        await resolve_input_reference_async(row, transcripts=location, max_bytes=1)
    result = await resolve_input_reference_async(
        row, transcripts=location, max_bytes=4096
    )
    assert [message.content for message in result.messages] == ["second"]


@pytest.mark.asyncio
async def test_capped_reference_external_parquet(tmp_path: Path) -> None:
    """An external database can have only messages and no event columns."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from inspect_scout._transcript.types import TranscriptTooLargeError
    from inspect_scout.aio import resolve_input_reference_async

    messages = '[{"role":"user","content":"こんにちは"}]'
    pq.write_table(
        pa.table({"transcript_id": ["first", "second"], "messages": ["[]", messages]}),
        tmp_path / "samples.parquet",
    )
    row = {"input_storage": "reference", "transcript_id": "second"}
    size = len(messages.encode())
    transcript = await resolve_input_reference_async(row, str(tmp_path), max_bytes=size)
    assert [message.content for message in transcript.messages] == ["こんにちは"]
    with pytest.raises(TranscriptTooLargeError):
        await resolve_input_reference_async(row, str(tmp_path), max_bytes=size - 1)
