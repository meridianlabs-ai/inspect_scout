"""Degrade-to-reference behavior of the record path."""

from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any, Literal

import duckdb
import pandas as pd
import pytest
from inspect_ai.event import timeline_build
from inspect_ai.log import read_eval_log, write_eval_log
from inspect_ai.model import ModelOutput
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


@pytest.mark.parametrize(
    ("custom_loader", "storage", "content"),
    [
        (False, "reference", TranscriptContent(messages=["assistant"]).to_json()),
        # The loader may change the transcript, so the source is not its copy.
        (True, "unavailable", None),
    ],
)
def test_oversized_materialized_transcript_records_what_can_be_read_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    custom_loader: bool,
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

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    status = scan(
        scanners=[loaded() if custom_loader else plain()],
        transcripts=transcripts_from(logs_dir),
        scans=str(tmp_path),
        limit=1,
        max_processes=1,  # in-process so the monkeypatched constant applies
        display="none",
    )
    assert status.complete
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


@pytest.mark.parametrize(
    ("loader_filters", "sibling", "stored"),
    [
        # Another scanner adds events to the read, which returns the log's
        # stored timeline with them.
        pytest.param({"messages": "all"}, True, True, id="unrequested-timeline"),
        # A timeline filter loads every event, and a stored timeline whole.
        pytest.param({"timeline": ["model"]}, False, True, id="stored-timeline"),
        pytest.param({"timeline": ["model"]}, False, False, id="built-timeline"),
    ],
)
def test_loader_error_row_refers_to_the_transcript_the_loader_was_given(
    tmp_path: Path, loader_filters: dict[str, Any], sibling: bool, stored: bool
) -> None:
    """A loader is given the scan's shared read, which can hold more than its filters name."""
    from inspect_scout import resolve_input_reference

    examples = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    source = sorted(examples.glob("*.eval"))[0]
    log = read_eval_log(str(source))
    assert log.samples
    log.samples = log.samples[:1]
    if stored:
        log.samples[0].timelines = [timeline_build(log.samples[0].events)]
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    write_eval_log(log, str(logs_dir / source.name))

    given: list[Transcript] = []

    @loader(name="raising_loader", **loader_filters)
    def raising_loader() -> Loader[Transcript]:
        async def load(transcript: Transcript) -> AsyncIterator[Transcript]:
            given.append(transcript)
            raise RuntimeError("boom")
            yield transcript  # pragma: no cover - makes this an async generator

        return load

    @scanner(name="raises", loader=raising_loader())
    def raises() -> Scanner[Transcript]:
        async def scan_fn(t: Transcript) -> Result:
            return Result(value=1)

        return scan_fn

    @scanner(name="events", events="all")
    def events() -> Scanner[Transcript]:
        async def scan_fn(t: Transcript) -> Result:
            return Result(value=1)

        return scan_fn

    status = scan(
        scanners=[raises(), events()] if sibling else [raises()],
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
            [(Path(status.location) / "raises.parquet").as_posix()],
        )
        .fetchall()
    )
    resolved = resolve_input_reference(dict(zip(columns, values, strict=True)))
    (loader_input,) = given
    assert loader_input.events and loader_input.timelines
    assert len(resolved.events) == len(loader_input.events)
    assert len(resolved.messages) == len(loader_input.messages)
    assert resolved.timelines == loader_input.timelines


@pytest.mark.parametrize(
    "content",
    [
        TranscriptContent(
            messages="all", events=["model"], timeline=True, metadata=False
        ),
        # A `content=` override can hold a bare string, which a scan filters by.
        TranscriptContent(events="model"),
    ],
)
def test_content_filters_round_trip_through_json(content: TranscriptContent) -> None:
    assert set(json.loads(content.to_json())) == {
        f.name for f in dataclasses.fields(TranscriptContent)
    }
    assert TranscriptContent.from_json(content.to_json()) == content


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
    resolved = resolve_input_reference(dict(zip(columns, values, strict=True)))

    (saw,) = seen
    assert saw.messages and saw.events
    assert resolved.messages == saw.messages
    assert resolved.events == saw.events
    assert resolved.timelines == saw.timelines


def test_bare_string_filter_beside_another_scanner_resolves_to_what_it_saw(
    tmp_path: Path,
) -> None:
    """A filter given as a bare string is one item of the scan's shared read."""
    from inspect_scout import resolve_input_reference
    from inspect_scout._scanner.scanner import SCANNER_CONTENT_ATTR

    seen: list[Transcript] = []

    @scanner(name="bare", messages="all")
    def bare() -> Scanner[Transcript]:
        async def scan_fn(t: Transcript) -> Result:
            seen.append(t)
            return Result(value=len(t.events))

        # What `llm_scanner(content=...)` does with its argument.
        setattr(scan_fn, SCANNER_CONTENT_ATTR, TranscriptContent(events="model"))
        return scan_fn

    @scanner(name="tools", events=["tool"])
    def tools() -> Scanner[Transcript]:
        async def scan_fn(t: Transcript) -> Result:
            return Result(value=len(t.events))

        return scan_fn

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    status = scan(
        scanners=[bare(), tools()],
        transcripts=transcripts_from(logs_dir),
        scans=str(tmp_path),
        limit=1,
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
    assert saw.events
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


@pytest.mark.parametrize(
    ("row_names", "location", "resolves"),
    [
        # Two entries for the id, one of them the row's source.
        ("the retry log", "directory", True),
        # Two entries, neither the row's source: refused, never the first.
        ("another source", "directory", False),
        # One entry: read, whatever source the row names.
        ("another source", "the retry log", True),
    ],
)
def test_resolve_reads_the_rows_source_among_several_with_the_id(
    tmp_path: Path, row_names: str, location: str, resolves: bool
) -> None:
    """One location can hold a sample uuid in two logs.

    An eval-set retry log carries completed samples forward under their uuids.
    """
    from inspect_scout import resolve_input_reference

    examples = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    source = sorted(examples.glob("*.eval"))[0]
    log = read_eval_log(str(source))
    assert log.samples
    log.samples = log.samples[:1]
    first = tmp_path / source.name
    write_eval_log(log, str(first))
    log.eval.eval_id = "retry"
    retry = tmp_path / source.name.replace("T08-", "T09-")  # listed after `first`
    write_eval_log(log, str(retry))

    row = {
        "input_storage": "reference",
        "transcript_source_uri": (
            str(retry) if row_names == "the retry log" else "s3://moved/log.eval"
        ),
        "transcript_id": log.samples[0].uuid,
        "input_content": TranscriptContent(messages="all").to_json(),
    }
    transcripts = str(tmp_path if location == "directory" else retry)
    if resolves:
        resolved = resolve_input_reference(row, transcripts=transcripts)
        assert (resolved.source_uri, resolved.source_id) == (str(retry), "retry")
    else:
        with pytest.raises(ValueError, match="several sources") as refused:
            resolve_input_reference(row, transcripts=transcripts)
        assert str(first) in str(refused.value)
        assert str(retry) in str(refused.value)


def test_resolve_reads_the_sample_at_its_own_logs_id(tmp_path: Path) -> None:
    """Two logs can hold one sample uuid under different sample ids."""
    from inspect_scout import resolve_input_reference

    examples = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    source = sorted(examples.glob("*.eval"))[0]
    log = read_eval_log(str(source))
    assert log.samples
    sample, other = log.samples[:2]
    texts = [message.text for message in sample.messages]
    assert texts != [message.text for message in other.messages]
    log.samples = [sample]
    write_eval_log(log, str(tmp_path / source.name))
    # The second log holds each of the two samples under the other one's id.
    log.samples = [
        other.model_copy(update={"id": sample.id}),
        sample.model_copy(update={"id": other.id}),
    ]
    second = tmp_path / source.name.replace("T08-", "T09-")  # listed after the first
    write_eval_log(log, str(second))

    resolved = resolve_input_reference(
        {
            "input_storage": "reference",
            "transcript_source_uri": str(second),
            "transcript_id": sample.uuid,
            "input_content": TranscriptContent(messages="all").to_json(),
        },
        transcripts=str(tmp_path),
    )
    assert [message.text for message in resolved.messages] == texts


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


def test_resolve_does_not_create_a_missing_database_location(tmp_path: Path) -> None:
    """Reading from a local location that does not exist does not create it."""
    from inspect_scout import resolve_input_reference

    missing = tmp_path / "moved" / "db"
    row = {
        "input_storage": "reference",
        "transcript_source_uri": "langsmith://not-a-path",
        "transcript_id": "t1",
        "input_content": None,
    }
    with pytest.raises(ValueError, match="not found"):
        resolve_input_reference(row, transcripts=str(missing))
    assert not missing.exists()

    # A log that is missing still raises as itself.
    with pytest.raises(FileNotFoundError):
        resolve_input_reference(row, transcripts=str(tmp_path / "moved" / "log.eval"))


@pytest.mark.asyncio
async def test_resolve_refuses_a_row_without_the_input_content_column() -> None:
    """NULL filters mean full content; a row without the column is refused.

    Reading a missing column as NULL would return more than the scanner read
    whenever a query left the column out.
    """
    from inspect_scout.aio import resolve_input_reference_async

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    async with transcripts_from(logs_dir).reader() as reader:
        info = [i async for i in reader.index()][0]
    row = {
        "input_storage": "reference",
        "transcript_source_uri": str(logs_dir),
        "transcript_id": info.transcript_id,
    }
    with pytest.raises(ValueError, match="no input_content column"):
        await resolve_input_reference_async(row)

    resolved = await resolve_input_reference_async({**row, "input_content": None})
    assert resolved.messages and resolved.events


def _nested(depth: int) -> list[Any]:
    value: list[Any] = []
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("input_content", "refused"),
    [
        (float("nan"), False),  # NULL in a NumPy-backed DataFrame
        (pd.NA, False),  # NULL in an Arrow-backed one (`scan_results_df`)
        ({"messages": ["user"], "events": None}, True),  # already decoded
        (b'{"messages": ["user"], "events": null}', True),
        ("", True),
        ("[1]", True),  # JSON, but not an object of filters
        ("null", True),
        # An object with a value that is not a filter: any `metadata` but
        # false reads the full metadata.
        ('{"messages": ["user"], "metadata": "false"}', True),
        ('{"events": "all", "timeline": false}', True),
        ('{"timeline": [["model"]]}', True),
        # A key that is not a filter: this one leaves `metadata` unset, which
        # reads the full metadata.
        ('{"messages": ["user"], "metdata": false}', True),
        # Nested past what the JSON decoder recurses into
        pytest.param("[" * 100_000 + "]" * 100_000, True, id="nested-too-deep"),
        # Already decoded, and nested past what repr() recurses into
        pytest.param({"messages": _nested(100_000)}, True, id="decoded-nested"),
    ],
)
async def test_resolve_reads_only_null_input_content_as_full_content(
    input_content: Any, refused: bool
) -> None:
    """Filters in any form but the stored JSON string are refused.

    Reading them as NULL would return more than the scanner read.
    """
    from inspect_scout.aio import resolve_input_reference_async

    logs_dir = Path(__file__).parent.parent.parent / "examples" / "scanner" / "logs"
    async with transcripts_from(logs_dir).reader() as reader:
        info = [i async for i in reader.index()][0]
    row = {
        "input_storage": "reference",
        "transcript_source_uri": str(logs_dir),
        "transcript_id": info.transcript_id,
        "input_content": input_content,
    }
    if refused:
        with pytest.raises(ValueError, match="input_content is"):
            await resolve_input_reference_async(row)
    else:
        resolved = await resolve_input_reference_async(row)
        assert resolved.messages and resolved.events


@pytest.mark.parametrize("null", [pd.NA, float("nan")])
@pytest.mark.parametrize(
    ("column", "message"),
    [
        ("input_storage", "not a reference"),
        ("transcript_source_uri", "no transcript_source_uri"),
        ("transcript_id", "no transcript_id"),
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
