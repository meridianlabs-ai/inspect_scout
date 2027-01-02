"""A result that can't be recorded is an error for its transcript, not the scan."""

import asyncio
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.parquet as pq
import pytest
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_scout import Result, Scanner, scan, scan_resume, scanner, transcripts_db
from inspect_scout._recorder import buffer
from inspect_scout._recorder.file import FileRecorder
from inspect_scout._recorder.recorder import Status
from inspect_scout._recorder.summary import Summary
from inspect_scout._scanresults import scan_results_df
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript

from tests.helpers import temp_active_scans_store

UNRECORDABLE_ID = "transcript-1"


@scanner(name="int_value_scanner", messages="all")
def int_value_scanner() -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> Result:
        # Arrow's int64 can't hold 2**63, so recording this result raises
        return Result(value=2**63 if transcript.transcript_id == UNRECORDABLE_ID else 1)

    return scan_transcript


@scanner(name="one_scanner", messages="all")
def one_scanner() -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> Result:
        return Result(value=1)

    return scan_transcript


@pytest.fixture(autouse=True)
def scan_buffer_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # these scans end incomplete, which leaves their buffer behind
    monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", str(tmp_path / "buffer"))


def _rows(location: str, scanner: str = "int_value_scanner") -> pd.DataFrame:
    results = scan_results_df(location, exclude_columns=[]).scanners[scanner]
    return results.set_index("transcript_id").sort_index()


def _scans_and_errors(status: Status) -> tuple[int, int]:
    summary = status.summary["int_value_scanner"]
    return summary.scans, summary.errors


async def _errors_at_resume(location: str) -> list[str]:
    recorder = FileRecorder()
    await recorder.resume(location)
    return [error.transcript_id for error in await recorder.errors()]


@pytest.fixture
def transcripts_dir(tmp_path: Path) -> str:
    db_path = tmp_path / "transcripts"
    db_path.mkdir()

    async def insert() -> None:
        async with transcripts_db(str(db_path)) as db:
            await db.insert(
                [
                    Transcript(
                        transcript_id=f"transcript-{i}",
                        source_type="test",
                        source_id="source",
                        source_uri=f"test://uri/{i}",
                        messages=[ChatMessageUser(content=f"message {i}")],
                        events=[],
                    )
                    for i in range(3)
                ]
            )

    asyncio.run(insert())
    return str(db_path)


def test_unrecordable_result_is_error_and_scan_continues(
    tmp_path: Path, transcripts_dir: str
) -> None:
    with temp_active_scans_store():
        status = scan(
            scanners=[int_value_scanner()],
            transcripts=transcripts_from(transcripts_dir),
            scans=str(tmp_path / "scans"),
            max_processes=1,
            display="none",
        )

        assert not status.complete
        assert [(e.transcript_id, e.scanner) for e in status.errors] == [
            (UNRECORDABLE_ID, "int_value_scanner")
        ]
        assert "too large" in status.errors[0].error
        assert "OverflowError" in status.errors[0].traceback
        assert _scans_and_errors(status) == (3, 1)
        # an error row stands in for the results that couldn't be written,
        # without the transcript's content: that may be what couldn't be written
        rows = _rows(status.location)
        assert len(rows) == 3
        assert list(rows.index[rows["scan_error"].notna()]) == [UNRECORDABLE_ID]
        row_input = rows.loc[UNRECORDABLE_ID, "input"]
        assert isinstance(row_input, str)
        assert "message 1" not in row_input

        # the error is still outstanding for a resume that stops before the retry
        assert asyncio.run(_errors_at_resume(status.location)) == [UNRECORDABLE_ID]

        # a rescan rewrites the transcript's row, so a changed timestamp shows
        # that a resume scans the errored transcript again, and only it
        resumed = scan_resume(status.location, display="none")
        assert [e.transcript_id for e in resumed.errors] == [UNRECORDABLE_ID]
        rescanned = _rows(resumed.location)["timestamp"] != rows["timestamp"]
        assert list(rescanned.index[rescanned]) == [UNRECORDABLE_ID]


def test_error_is_recorded_when_no_row_can_be_written(
    tmp_path: Path, transcripts_dir: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_table = pq.write_table

    def failing_write_table(table: Any, where: Any, *args: Any, **kwargs: Any) -> None:
        if UNRECORDABLE_ID in str(where):
            raise OSError("disk failure")
        write_table(table, where, *args, **kwargs)

    monkeypatch.setattr(pq, "write_table", failing_write_table)

    with temp_active_scans_store():
        status = scan(
            scanners=[int_value_scanner()],
            transcripts=transcripts_from(transcripts_dir),
            scans=str(tmp_path / "scans"),
            max_processes=1,
            display="none",
        )

        assert not status.complete
        # the error is the original failure, not the error row's
        assert [e.transcript_id for e in status.errors] == [UNRECORDABLE_ID]
        assert "too large" in status.errors[0].error
        assert _scans_and_errors(status) == (3, 1)
        assert list(_rows(status.location).index) == ["transcript-0", "transcript-2"]

        # the error is still outstanding at a resume, and each retry replaces
        # the attempt before it in the counts: first without a row again, then
        # with an error row
        assert asyncio.run(_errors_at_resume(status.location)) == [UNRECORDABLE_ID]
        resumed = scan_resume(status.location, display="none")
        assert _scans_and_errors(resumed) == (3, 1)
        monkeypatch.setattr(pq, "write_table", write_table)
        resumed = scan_resume(status.location, display="none")
        assert _scans_and_errors(resumed) == (3, 1)
        assert [e.transcript_id for e in resumed.errors] == [UNRECORDABLE_ID]
        assert len(_rows(resumed.location)) == 3


def test_failure_after_results_are_stored_stops_scan(
    tmp_path: Path, transcripts_dir: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    persist = buffer._persist_scan_summary
    failed = False

    def persist_failing_once(buffer_dir: Any, summary: Summary) -> None:
        nonlocal failed
        if not failed and summary.scanners["one_scanner"].scans:
            failed = True
            raise OSError("disk failure")
        persist(buffer_dir, summary)

    monkeypatch.setattr(buffer, "_persist_scan_summary", persist_failing_once)

    with temp_active_scans_store():
        status = scan(
            scanners=[one_scanner()],
            transcripts=transcripts_from(transcripts_dir),
            scans=str(tmp_path / "scans"),
            max_processes=1,
            display="none",
        )

    # the stored results are not replaced by an error row
    assert failed
    assert not status.complete
    assert status.errors == []
    assert _rows(status.location, "one_scanner")["scan_error"].isna().all()


def test_unrecordable_result_with_fail_on_error_stops_scan(
    tmp_path: Path, transcripts_dir: str
) -> None:
    with temp_active_scans_store():
        status = scan(
            scanners=[int_value_scanner()],
            transcripts=transcripts_from(transcripts_dir),
            scans=str(tmp_path / "scans"),
            max_processes=1,
            display="none",
            fail_on_error=True,
        )

    # the failure interrupts the scan rather than being recorded as an error
    assert not status.complete
    assert status.errors == []
