"""Log records from worker processes go through the parent's logging system.

Workers forward their records to the parent. An application embedding Scout
attaches its own handlers there (to the root logger, and to the `inspect_scout`
and `inspect_ai` loggers, which do not propagate), so the parent must dispatch a
forwarded record to its logger's handlers rather than to Scout's handler alone.

NOTE: no ``from __future__ import annotations``: Scout's implicit-loader
detection compares the scanner's parameter annotation by class identity.
"""

import asyncio
import logging
import os
from collections.abc import Iterator
from logging.handlers import BufferingHandler
from pathlib import Path

import pytest
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_scout import Result, Scanner, Status, scan, scanner, transcripts_db
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="Scout uses single process on Windows"
)

_MARKER = "worker-log-e2e"
_LOGGERS = ("inspect_scout.worker_log_e2e", "inspect_ai.worker_log_e2e", _MARKER)
_TRANSCRIPT_IDS = [f"t-{i:03d}" for i in range(6)]


def _logging_scanner() -> Scanner[Transcript]:
    @scanner(name="logging_scanner", messages="all")
    def factory() -> Scanner[Transcript]:
        async def scan_transcript(transcript: Transcript) -> Result:
            for name in _LOGGERS:
                logging.getLogger(name).warning(
                    "%s %s %s", _MARKER, name, transcript.transcript_id
                )
            return Result(value=True)

        return scan_transcript

    return factory()


@pytest.fixture
def application_handler() -> Iterator[BufferingHandler]:
    """A handler on the loggers Scout's own handler is on, so it gets what that one gets."""
    handler = BufferingHandler(capacity=10_000)
    loggers = [logging.getLogger(name) for name in ("", "inspect_scout", "inspect_ai")]
    for logger in loggers:
        logger.addHandler(handler)
    try:
        yield handler
    finally:
        for logger in loggers:
            logger.removeHandler(handler)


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
    application_handler: BufferingHandler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scout's logging init stops `inspect_scout` propagating, but only for the first
    # scan in a process, and the suite's autouse fixture turns propagation back on.
    monkeypatch.setattr(logging.getLogger("inspect_scout"), "propagate", False)

    status = _scan_in_two_processes(tmp_path)
    assert status.complete

    expected = sorted(
        f"{_MARKER} {name} {transcript_id}"
        for name in _LOGGERS
        for transcript_id in _TRANSCRIPT_IDS
    )
    forwarded = [
        record
        for record in application_handler.buffer
        if record.getMessage().startswith(_MARKER)
    ]
    assert sorted(record.getMessage() for record in forwarded) == expected
    assert all(record.process != os.getpid() for record in forwarded)


class _FailingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        raise RuntimeError("the application's handler failed")


def test_a_failing_parent_handler_does_not_end_the_scan(tmp_path: Path) -> None:
    handler = _FailingHandler()
    logging.getLogger().addHandler(handler)
    try:
        status = _scan_in_two_processes(tmp_path)
    finally:
        logging.getLogger().removeHandler(handler)

    assert status.complete
