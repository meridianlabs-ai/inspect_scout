"""Degrade-to-reference behavior of the record path."""

from __future__ import annotations

import json
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import duckdb
import pytest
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
async def test_record_failure_degrades_to_reference() -> None:
    info = TranscriptInfo(transcript_id="t1", source_uri="file:///log.eval")

    async def failing_load() -> Transcript:
        raise RuntimeError("boom")

    handle = MaterializedTranscriptHandle(failing_load, info)
    job = ScannerJob(
        union_transcript=handle, scanner=_streaming_scanner(), scanner_name="s"
    )
    reports = [
        await item.scan()
        async for item in _scan_one(job, validation=None, fail_on_error=False)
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
    # The scan's value is kept; the read failure is surfaced as the row error.
    assert report.result is not None
    assert report.error is not None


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
