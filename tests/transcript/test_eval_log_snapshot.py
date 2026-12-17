"""Restoring eval-log transcripts from a scan snapshot.

These tests have to be collectable and runnable against a tree that lacks the
async restore path, so that the bug they cover shows up as the nesting
assertion failing rather than as an import error. Keep this module free of
symbols introduced alongside the fix; tests of the new async API belong in
`test_caching.py`.
"""

import asyncio
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from inspect_scout._scanspec import ScanTranscripts
from inspect_scout._transcript import caching
from inspect_scout._transcript.eval_log import EvalLogTranscripts, _index_logs
from inspect_scout._transcript.factory import transcripts_from_snapshot
from inspect_scout._util.constants import TRANSCRIPT_SOURCE_EVAL_LOG

# Named rather than globbed. These tests assert that a snapshot restores only
# the sample it selects, which says nothing unless the log holds more than one;
# the websearch fixture in the same directory has a single sample, so taking
# whichever `*.eval` the glob yielded first left the assertion at the mercy of
# directory order.
MULTI_SAMPLE_LOG = (
    Path(__file__).parent.parent
    / "recorder"
    / "logs"
    / "2025-09-23T08-09-58-04-00_popularity_DN2wbX2ZvACsBpjwptzBRo.eval"
)


def _nesting_trap(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("snapshot restore nested a coroutine runner")


async def _selected_sample_id(log: Path) -> str:
    """A sample id to select from `log`, indexed without nesting a runner.

    `_index_logs` is synchronous and reaches `run_coroutine` itself, so an
    async caller hands it to a thread. Indexing through the async form instead
    would tie these tests to the fix they are meant to police.
    """
    index = await asyncio.to_thread(_index_logs, [str(log)])
    assert len(index) > 1, (
        f"{log.name} indexes {len(index)} sample(s); these tests need more than "
        "one, or dropping the snapshot filter would still satisfy them"
    )
    return str(index["sample_id"].iloc[0])


@pytest.mark.asyncio
async def test_snapshot_restore_does_not_nest_a_coroutine_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring a snapshot from async code must not start a nested runner.

    `run_coroutine` nests `asyncio.run` inside the running loop, and the
    nested run can drain handles the outer iteration has already counted,
    killing the resume loop with `IndexError: pop from an empty deque`.
    """
    log = MULTI_SAMPLE_LOG.resolve()
    sample_id = await _selected_sample_id(log)

    monkeypatch.setattr(caching, "run_coroutine", _nesting_trap)

    snapshot = ScanTranscripts(
        type=TRANSCRIPT_SOURCE_EVAL_LOG, transcript_ids={sample_id: str(log)}
    )
    transcripts = await transcripts_from_snapshot(snapshot)
    assert isinstance(transcripts, EvalLogTranscripts)
    assert isinstance(transcripts._logs, pd.DataFrame)
    assert transcripts._logs["sample_id"].astype(str).tolist() == [sample_id]


@pytest.mark.asyncio
async def test_legacy_snapshot_restore_selects_its_rows_without_nesting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deprecated fields/data branch restores by the same async route."""
    log = MULTI_SAMPLE_LOG.resolve()
    sample_id = await _selected_sample_id(log)

    monkeypatch.setattr(caching, "run_coroutine", _nesting_trap)

    snapshot = ScanTranscripts(
        type=TRANSCRIPT_SOURCE_EVAL_LOG,
        fields=[{"name": "sample_id", "type": "string"}],
        data=f"log,sample_id\n{log.as_posix()},{sample_id}\n",
    )
    transcripts = await transcripts_from_snapshot(snapshot)
    assert isinstance(transcripts, EvalLogTranscripts)
    assert isinstance(transcripts._logs, pd.DataFrame)
    assert transcripts._logs["sample_id"].astype(str).tolist() == [sample_id]
