"""Log records from worker processes reach the handlers attached in the parent."""

import asyncio
import io
import logging
import os
import sys
from collections.abc import Iterator
from logging.handlers import BufferingHandler
from pathlib import Path

import pytest
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_scout import Result, Scanner, Status, scan, scanner, transcripts_db
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript
from inspect_scout._util.log import init_log

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="Scout uses single process on Windows"
)

_MARKER = "worker-log-e2e"
_SCOUT_LOGGER = "inspect_scout.worker_log_e2e"
_OTHER_LOGGER = _MARKER
_TRANSCRIPT_IDS = [f"t-{i:03d}" for i in range(6)]


def _logging_scanner() -> Scanner[Transcript]:
    @scanner(name="logging_scanner", messages="all")
    def factory() -> Scanner[Transcript]:
        async def scan_transcript(transcript: Transcript) -> Result:
            for name in (_SCOUT_LOGGER, _OTHER_LOGGER):
                logging.getLogger(name).warning(
                    "%s %s %s", _MARKER, name, transcript.transcript_id
                )
            return Result(value=True)

        return scan_transcript

    return factory()


@pytest.fixture
def application_handlers() -> Iterator[dict[str, BufferingHandler]]:
    """A handler on the root logger and one on `inspect_scout`, which does not propagate."""
    handlers = {
        name: BufferingHandler(capacity=10_000) for name in ("", "inspect_scout")
    }
    for name, handler in handlers.items():
        logging.getLogger(name).addHandler(handler)
    try:
        yield handlers
    finally:
        for name, handler in handlers.items():
            logging.getLogger(name).removeHandler(handler)


def _scan_in_two_processes(tmp_path: Path) -> Status:
    db_path = tmp_path / "db"

    async def insert() -> None:
        async with transcripts_db(str(db_path)) as db:
            await db.insert(
                [
                    Transcript(
                        transcript_id=transcript_id,
                        source_type="test",
                        source_id="s",
                        source_uri=f"test://{transcript_id}",
                        messages=[ChatMessageUser(content="msg")],
                        events=[],
                    )
                    for transcript_id in _TRANSCRIPT_IDS
                ]
            )

    asyncio.run(insert())

    return scan(
        scanners=[_logging_scanner()],
        transcripts=transcripts_from(str(db_path)),
        scans=str(tmp_path / "scans"),
        max_processes=2,  # forces spawned workers
        log_level="warning",
        display="none",
    )


def test_worker_log_records_reach_parent_handlers_once(
    tmp_path: Path,
    application_handlers: dict[str, BufferingHandler],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scout's logging init stops `inspect_scout` propagating, but only for the first
    # scan in a process, and the suite's autouse fixture turns propagation back on.
    monkeypatch.setattr(logging.getLogger("inspect_scout"), "propagate", False)

    status = _scan_in_two_processes(tmp_path)
    assert status.complete

    # Each handler gets the records of the loggers on its own path, and no others.
    for handler_on, logger_name in (
        ("inspect_scout", _SCOUT_LOGGER),
        ("", _OTHER_LOGGER),
    ):
        forwarded = [
            record
            for record in application_handlers[handler_on].buffer
            if record.getMessage().startswith(_MARKER)
        ]
        assert sorted(record.getMessage() for record in forwarded) == sorted(
            f"{_MARKER} {logger_name} {transcript_id}"
            for transcript_id in _TRANSCRIPT_IDS
        )
        assert all(record.process != os.getpid() for record in forwarded)


class _FailsOnWorkerRecords(logging.Handler):
    failures = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.process != os.getpid():
            self.failures += 1
            raise RuntimeError("the application's handler failed")


@pytest.mark.parametrize("stderr", ["working", "closed", "missing"])
def test_a_failing_parent_handler_does_not_end_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: str
) -> None:
    # Scout's log handler keeps the stderr it finds when it is created, on the first
    # scan in the process. Create it before stderr is replaced.
    init_log("warning")
    out, err = io.StringIO(), io.StringIO()
    if stderr == "closed":
        err.close()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", None if stderr == "missing" else err)
    handler = _FailsOnWorkerRecords()
    logging.getLogger().addHandler(handler)
    try:
        status = _scan_in_two_processes(tmp_path)
    finally:
        logging.getLogger().removeHandler(handler)

    assert handler.failures
    assert status.complete
    assert status.summary.scanners["logging_scanner"].results == len(_TRANSCRIPT_IDS)
    # The failure is reported on stderr when there is one, and never on stdout.
    report = "the application's handler failed"
    assert report not in out.getvalue()
    if stderr == "working":
        assert report in err.getvalue()
