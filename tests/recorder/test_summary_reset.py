"""Tests that FileRecorder init/resume/attach manage summary and errors correctly."""

from pathlib import Path

import pytest
from inspect_scout._recorder.buffer import (
    SCAN_ERRORS,
    SCAN_SUMMARY,
    RecorderBuffer,
    cleanup_buffer_dir,
)
from inspect_scout._recorder.file import FileRecorder
from inspect_scout._scanner.result import Error, Result, ResultReport
from inspect_scout._scanspec import ScannerSpec, ScanSpec
from inspect_scout._transcript.types import Transcript, TranscriptInfo


def _make_spec(scanners: list[str]) -> ScanSpec:
    """Create a minimal ScanSpec for testing."""
    return ScanSpec(
        scan_name="test",
        scanners={s: ScannerSpec(name=s) for s in scanners},
    )


@pytest.fixture
def scout_buffer_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point SCOUT_SCANBUFFER_DIR at an isolated temp dir."""
    buf_dir = tmp_path / "buffer"
    monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", str(buf_dir))
    return buf_dir


@pytest.mark.asyncio
async def test_init_resets_summary(tmp_path: Path, scout_buffer_dir: Path) -> None:
    """A second `init` with the same scan_id wipes stale buffer state."""
    scans_location = str(tmp_path / "scans")
    spec = _make_spec(["s"])

    rec1 = FileRecorder()
    await rec1.init(spec, scans_location)
    rec1._scan_buffer.scan_summary().scanners["s"].scans = 10
    rec1._scan_buffer.scan_summary().scanners["s"].results = 50

    rec2 = FileRecorder()
    await rec2.init(spec, scans_location)
    assert rec2._scan_buffer.scan_summary().scanners["s"].scans == 0
    assert rec2._scan_buffer.scan_summary().scanners["s"].results == 0


@pytest.mark.asyncio
async def test_resume_preserves_summary(tmp_path: Path, scout_buffer_dir: Path) -> None:
    """`resume` seeds the buffer summary from the scan dir."""
    scans_location = str(tmp_path / "scans")
    spec = _make_spec(["s"])

    rec1 = FileRecorder()
    await rec1.init(spec, scans_location)
    rec1._scan_buffer.scan_summary().scanners["s"].scans = 10
    rec1._scan_buffer.scan_summary().scanners["s"].results = 50

    # mimic FileRecorder.sync persisting the summary into the scan dir
    summary_path = rec1.scan_dir / SCAN_SUMMARY
    with open(str(summary_path), "w") as f:
        f.write(rec1._scan_buffer.scan_summary().model_dump_json(indent=2))

    # simulate post-sync(complete=True) state where the buffer was cleaned
    cleanup_buffer_dir(RecorderBuffer.buffer_dir(rec1.scan_dir.as_posix()))

    rec2 = FileRecorder()
    await rec2.resume(rec1.scan_dir.as_posix())
    assert rec2._scan_buffer.scan_summary().scanners["s"].scans == 10
    assert rec2._scan_buffer.scan_summary().scanners["s"].results == 50


@pytest.mark.asyncio
async def test_init_truncates_errors(tmp_path: Path, scout_buffer_dir: Path) -> None:
    """`init` cleans the buffer dir, including the errors file."""
    scans_location = str(tmp_path / "scans")
    spec = _make_spec(["s"])

    rec1 = FileRecorder()
    await rec1.init(spec, scans_location)
    with open(str(rec1._scan_buffer._error_file), "w") as f:
        f.write('{"error": "test"}\n')

    rec2 = FileRecorder()
    await rec2.init(spec, scans_location)
    # buffer dir is wiped by init, so the prior error file is gone
    assert not rec2._scan_buffer._error_file.exists()


@pytest.mark.asyncio
async def test_resume_drops_errors_of_transcripts_with_results(
    tmp_path: Path, scout_buffer_dir: Path
) -> None:
    """`resume` drops an error when its transcript's results include none.

    The transcript isn't scanned again, so the stale entry would mark the scan
    as incomplete. An error of a transcript without results is outstanding: the
    results could not be recorded, and the transcript is scanned again.
    """
    scans_location = str(tmp_path / "scans")
    spec = _make_spec(["s"])

    rec1 = FileRecorder()
    await rec1.init(spec, scans_location)
    await rec1.record(
        TranscriptInfo(transcript_id="recorded"),
        "s",
        [
            ResultReport(
                input_type="transcript",
                input_ids=["recorded"],
                input=Transcript(transcript_id="recorded"),
                result=Result(value=True),
                validation=None,
                error=None,
                events=[],
                model_usage={},
            )
        ],
        None,
    )
    with open(str(rec1._scan_buffer._error_file), "w") as f:
        for transcript_id in ("recorded", "unrecorded"):
            error = Error(
                transcript_id=transcript_id,
                scanner="s",
                error="test",
                traceback="",
                refusal=False,
            )
            f.write(error.model_dump_json() + "\n")

    rec2 = FileRecorder()
    await rec2.resume(rec1.scan_dir.as_posix())
    assert [e.transcript_id for e in await rec2.errors()] == ["unrecorded"]


@pytest.mark.asyncio
async def test_attach_preserves_errors(tmp_path: Path, scout_buffer_dir: Path) -> None:
    """`attach` seeds errors from the scan dir so prior runs aren't clobbered."""
    scans_location = str(tmp_path / "scans")
    spec = _make_spec(["s"])

    rec1 = FileRecorder()
    await rec1.init(spec, scans_location)

    # write errors into the scan dir as if a prior run had completed
    error_content = '{"error": "test"}\n'
    scan_errors = rec1.scan_dir / SCAN_ERRORS
    with open(str(scan_errors), "w") as f:
        f.write(error_content)

    # mimic post-sync(complete=True) state where the buffer was cleaned
    cleanup_buffer_dir(RecorderBuffer.buffer_dir(rec1.scan_dir.as_posix()))

    rec2 = FileRecorder()
    await rec2.attach(rec1.scan_dir.as_posix())
    assert rec2._scan_buffer._error_file.read_text() == error_content
