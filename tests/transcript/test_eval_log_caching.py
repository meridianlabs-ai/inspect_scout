"""Tests for sqlite cache in eval_log.py."""

import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from inspect_scout._transcript import caching, eval_log
from inspect_scout._transcript.eval_log import (
    EvalLogTranscriptsView,
    _compute_cache_key_from_logs,
    _sqlite_cache,
)

# Resolved from this file rather than the working directory.
EVAL_LOG = (
    Path(__file__).parent.parent
    / "recorder"
    / "logs"
    / "2025-09-23T08-09-58-04-00_popularity_DN2wbX2ZvACsBpjwptzBRo.eval"
)


def test_compute_cache_key_from_single_path() -> None:
    """Cache key should be computed from single path."""
    key = _compute_cache_key_from_logs("/some/path/to/logs")
    assert isinstance(key, str)
    assert len(key) == 64  # SHA256 hex digest length


def test_compute_cache_key_from_multiple_paths() -> None:
    """Cache key should be order-independent for multiple paths."""
    key1 = _compute_cache_key_from_logs(["/path1", "/path2"])
    key2 = _compute_cache_key_from_logs(["/path2", "/path1"])
    assert key1 == key2  # Order independent due to sorting


def test_compute_cache_key_uniqueness() -> None:
    """Different paths should produce different cache keys."""
    key1 = _compute_cache_key_from_logs("/path1")
    key2 = _compute_cache_key_from_logs("/path2")
    assert key1 != key2


def test_sqlite_cache_named_memory_db() -> None:
    """Named in-memory sqlite databases with cache=shared should share data."""
    cache_key = "test_cache_key_sqlite"

    # Create first connection and add data
    conn1 = sqlite3.connect(f"file:{cache_key}?mode=memory&cache=shared", uri=True)
    conn1.execute("CREATE TABLE test (id INTEGER)")
    conn1.execute("INSERT INTO test VALUES (42)")
    conn1.commit()

    # Keep sentinel connection (simulates what _sqlite_cache does)
    _sqlite_cache[cache_key] = conn1

    # Second connection should see the data
    conn2 = sqlite3.connect(f"file:{cache_key}?mode=memory&cache=shared", uri=True)
    result = conn2.execute("SELECT * FROM test").fetchall()
    assert result == [(42,)]

    # Clean up
    conn2.close()
    _sqlite_cache.pop(cache_key, None)
    conn1.close()


def test_sqlite_cache_persists_with_sentinel() -> None:
    """Data should persist as long as sentinel connection is open."""
    cache_key = "test_sentinel_persistence"

    # Create and populate db
    conn1 = sqlite3.connect(f"file:{cache_key}?mode=memory&cache=shared", uri=True)
    conn1.execute("CREATE TABLE test (val TEXT)")
    conn1.execute("INSERT INTO test VALUES ('hello')")
    conn1.commit()

    # Keep sentinel
    _sqlite_cache[cache_key] = conn1

    # Open, use, and close another connection
    conn2 = sqlite3.connect(f"file:{cache_key}?mode=memory&cache=shared", uri=True)
    conn2.execute("SELECT * FROM test").fetchall()
    conn2.close()

    # Data should still be accessible via new connection
    conn3 = sqlite3.connect(f"file:{cache_key}?mode=memory&cache=shared", uri=True)
    result = conn3.execute("SELECT * FROM test").fetchall()
    assert result == [("hello",)]

    # Clean up
    conn3.close()
    _sqlite_cache.pop(cache_key, None)
    conn1.close()


@pytest.mark.skipif(
    not Path("tests/test_helpers/log_samples/example_log.json").exists(),
    reason="Test log file not available",
)
def test_eval_log_view_caches_connection() -> None:
    """EvalLogTranscriptsView should reuse cached sqlite connection."""
    import asyncio

    from inspect_scout._transcript.eval_log import EvalLogTranscriptsView

    log_path = "tests/test_helpers/log_samples/example_log.json"

    async def run_test() -> None:
        # First view - should create and cache the db
        view1 = EvalLogTranscriptsView(log_path)
        await view1.connect()

        cache_key = view1._cache_key
        assert cache_key is not None
        assert cache_key in _sqlite_cache

        await view1.disconnect()

        # Second view - should reuse cached db
        view2 = EvalLogTranscriptsView(log_path)
        await view2.connect()

        assert view2._cache_key == cache_key
        # Connection should work (db still exists due to sentinel)
        assert view2._conn is not None

        await view2.disconnect()

        # Clean up
        if cache_key in _sqlite_cache:
            _sqlite_cache[cache_key].close()
            _sqlite_cache.pop(cache_key, None)

    asyncio.run(run_test())


@pytest.fixture
def cold_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """A log at a path nothing else in this suite has connected.

    Two process globals have to be dodged, not one. The L2 registry is a dict,
    which `monkeypatch` can replace; but the database it points at is a named
    shared-memory sqlite db, `file:<key>?mode=memory&cache=shared`, whose name
    is derived from the log path. Patching the registry alone leaves that name
    shared, so a module that connected the same fixture earlier in the process
    has already created its `transcripts` table. Copying the log gives a key,
    and therefore a database, that nothing else can reach.
    """
    copy = tmp_path / EVAL_LOG.name
    shutil.copyfile(EVAL_LOG, copy)
    monkeypatch.setattr(eval_log, "_sqlite_cache", {})
    return copy.as_posix()


def _nesting_trap(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("connect() nested a coroutine runner")


@pytest.mark.asyncio
async def test_connect_does_not_nest_a_coroutine_runner(
    cold_log: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Connecting from async code must not start a nested coroutine runner.

    `run_coroutine` re-enters the running loop through `nest_asyncio`, and the
    nested run can drain handles the outer iteration has already counted,
    leaving the caller's loop to die on `IndexError: pop from an empty deque`.

    The nesting is the defect rather than its symptom: `nest_asyncio` lets the
    inner run complete, so merely awaiting `connect()` passes on a tree without
    the fix. Hence the trap.
    """
    monkeypatch.setattr(caching, "run_coroutine", _nesting_trap)

    view = EvalLogTranscriptsView(cold_log)
    try:
        await view.connect()
        assert view._conn is not None
        # Guards the zero-column early return, which also never indexes.
        assert not view._is_empty
    finally:
        await view.disconnect()


@pytest.mark.asyncio
async def test_a_reader_that_loses_the_indexing_race_attaches_to_the_winner(
    cold_log: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Losing the race must attach to the winner's database, not replace it.

    `connect()` awaits the index between its cache check and the table
    creation. Another reader can miss the cache alongside us and finish
    populating inside that gap; replacing its table with `if_exists` then
    fails its in-flight reads (`sqlite_master` locked, found in review).

    The winner is simulated from inside the awaited index, because
    reproducing the interleaving for real needs the winner to hold an open
    cursor: two readers through `asyncio.gather` collide with nothing, and
    such a test passes without the fix. The row below is the discriminator —
    a reader that replaced the table would lose it and read its own rows.
    """
    view = EvalLogTranscriptsView(cold_log)
    cache_key = view._cache_key
    assert cache_key is not None
    real_index = eval_log._index_logs_async

    async def index_then_let_a_winner_in(logs: Any) -> Any:
        df = await real_index(logs)
        winner = sqlite3.connect(f"file:{cache_key}?mode=memory&cache=shared", uri=True)
        winner.execute("CREATE TABLE transcripts (sample_id TEXT)")
        winner.execute("INSERT INTO transcripts VALUES ('winner-row')")
        winner.commit()
        eval_log._sqlite_cache[cache_key] = winner
        return df

    monkeypatch.setattr(eval_log, "_index_logs_async", index_then_let_a_winner_in)
    try:
        await view.connect()
        assert view._conn is not None
        rows = view._conn.execute("SELECT sample_id FROM transcripts").fetchall()
        assert [r[0] for r in rows] == ["winner-row"]
    finally:
        await view.disconnect()
        held = eval_log._sqlite_cache.get(cache_key)
        if held is not None:
            held.close()
