"""Unit tests for codex rollout file discovery and reading.

Tests for the rollout envelope/model parsing and event conversion that these
readers feed live upstream in inspect_swe (tests/test_codex_rollout_models.py
and tests/test_codex_rollout_conversion.py there).
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from inspect_scout.sources._codex.client import (
    RolloutFinder,
    discover_rollout_files,
    load_thread_names,
    peek_first_line,
    read_rollout_lines,
    rollout_thread_id,
    sessions_root_for,
)

THREAD_ID = "0199aaaa-0000-7000-8000-000000000001"
ROLLOUT_NAME = f"rollout-2026-08-01T10-00-00-{THREAD_ID}.jsonl"


def _line(
    type_: str, payload: dict[str, Any], ts: str = "2026-08-01T10:00:00Z"
) -> dict[str, Any]:
    return {"timestamp": ts, "type": type_, "payload": payload}


# ── filenames / discovery ────────────────────────────────────────────────


def test_rollout_thread_id() -> None:
    assert rollout_thread_id(Path(ROLLOUT_NAME)) == THREAD_ID
    assert rollout_thread_id(Path(ROLLOUT_NAME + ".zst")) == THREAD_ID
    assert rollout_thread_id(Path("other.jsonl")) is None
    assert rollout_thread_id(Path("agent-abc.jsonl")) is None


def _write_rollout(path: Path, thread_id: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        _line("session_meta", {"id": thread_id, "cwd": "/x"}),
        _line(
            "response_item",
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}],
            },
        ),
    ]
    path.write_text("\n".join(json.dumps(ln) for ln in lines) + "\n")
    return path


def test_discover_rollout_files(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    f1 = _write_rollout(sessions / "2026" / "08" / "01" / ROLLOUT_NAME, THREAD_ID)
    other_id = "0199bbbb-0000-7000-8000-000000000002"
    f2 = _write_rollout(
        sessions
        / "2026"
        / "08"
        / "02"
        / f"rollout-2026-08-02T09-00-00-{other_id}.jsonl",
        other_id,
    )
    # non-rollout file is ignored
    (sessions / "2026" / "08" / "01" / "notes.jsonl").write_text("{}\n")

    found = discover_rollout_files(sessions)
    assert set(found) == {f1, f2}

    # session_id filter
    found = discover_rollout_files(sessions, session_id=other_id)
    assert found == [f2]

    # specific file
    found = discover_rollout_files(f1)
    assert found == [f1]

    # time filters (mtime based)
    import os

    old = datetime(2026, 7, 1, 12, 0, 0)
    os.utime(f1, (old.timestamp(), old.timestamp()))
    found = discover_rollout_files(sessions, from_time=datetime(2026, 7, 15))
    assert found == [f2]
    found = discover_rollout_files(sessions, to_time=datetime(2026, 7, 15))
    assert found == [f1]

    # timezone-aware bounds are also supported (e.g. `--from 2026-07-15T00:00:00Z`)
    aware = datetime(2026, 7, 15, tzinfo=timezone.utc)
    found = discover_rollout_files(sessions, from_time=aware)
    assert found == [f2]
    found = discover_rollout_files(sessions, to_time=aware)
    assert found == [f1]

    # newest first
    found = discover_rollout_files(sessions)
    assert found == [f2, f1]


def test_discover_rollout_files_expands_home_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    sessions = tmp_path / ".codex" / "sessions"
    f1 = _write_rollout(sessions / "2026" / "08" / "01" / ROLLOUT_NAME, THREAD_ID)

    assert discover_rollout_files("~/.codex/sessions/2026/08") == [f1]


def test_discover_rollout_files_resolves_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    partition = tmp_path / "sessions" / "2026" / "08" / "01"
    f1 = _write_rollout(partition / ROLLOUT_NAME, THREAD_ID)
    monkeypatch.chdir(partition)

    assert discover_rollout_files(ROLLOUT_NAME) == [f1]


def test_discover_rollout_files_returns_one_file_per_thread(tmp_path: Path) -> None:
    import zstandard

    home = tmp_path / "codex-home"
    plain = _write_rollout(home / "sessions" / ROLLOUT_NAME, THREAD_ID)
    for copy in (
        home / "sessions" / (ROLLOUT_NAME + ".zst"),
        home / "archived_sessions" / (ROLLOUT_NAME + ".zst"),
    ):
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(zstandard.ZstdCompressor().compress(plain.read_bytes()))

    # the uncompressed file wins, whichever copy is newest
    assert discover_rollout_files(home) == [plain]


def test_rollout_finder(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    f1 = _write_rollout(sessions / "2026" / "08" / "01" / ROLLOUT_NAME, THREAD_ID)
    finder = RolloutFinder([sessions])
    assert finder.find(THREAD_ID) == f1
    assert finder.find("missing-id") is None


def test_sessions_root_for(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    f1 = _write_rollout(sessions / "2026" / "08" / "01" / ROLLOUT_NAME, THREAD_ID)
    assert sessions_root_for(f1) == sessions
    # outside a sessions tree: falls back to the file's directory
    f2 = _write_rollout(tmp_path / "fixtures" / ROLLOUT_NAME, THREAD_ID)
    assert sessions_root_for(f2) == tmp_path / "fixtures"


def test_peek_first_line(tmp_path: Path) -> None:
    f = _write_rollout(tmp_path / ROLLOUT_NAME, THREAD_ID)
    peeked = peek_first_line(f)
    assert peeked is not None
    assert peeked["payload"]["id"] == THREAD_ID

    not_json = (
        tmp_path
        / "rollout-2025-01-01T00-00-00-0199aaaa-0000-7000-8000-00000000000b.jsonl"
    )
    not_json.write_text("\nnot json\n" + json.dumps({"id": "x"}) + "\n")
    assert peek_first_line(not_json) is None


def test_read_zst_rollout(tmp_path: Path) -> None:
    import zstandard

    f = _write_rollout(tmp_path / ROLLOUT_NAME, THREAD_ID)
    compressed = tmp_path / (ROLLOUT_NAME + ".zst")
    compressed.write_bytes(zstandard.ZstdCompressor().compress(f.read_bytes()))

    lines = read_rollout_lines(compressed)
    assert len(lines) == 2
    assert lines[0]["payload"]["id"] == THREAD_ID
    peeked = peek_first_line(compressed)
    assert peeked is not None

    # uncompressed preferred when both forms exist
    assert RolloutFinder([tmp_path]).find(THREAD_ID) == f
    f.unlink()
    assert RolloutFinder([tmp_path]).find(THREAD_ID) == compressed


def test_read_corrupt_zst_rollout_is_skipped(tmp_path: Path) -> None:
    """A corrupt or non-UTF-8 rollout yields no lines rather than raising."""
    corrupt = tmp_path / (ROLLOUT_NAME + ".zst")
    corrupt.write_bytes(b"\x00\x01\x02 not a zstd frame")
    assert read_rollout_lines(corrupt) == []
    assert peek_first_line(corrupt) is None

    import zstandard

    binary = tmp_path / (
        "rollout-2026-08-01T10-00-01-0199cccc-0000-7000-8000-000000000001.jsonl.zst"
    )
    binary.write_bytes(zstandard.ZstdCompressor().compress(b"\xff\xfe\x00\x80"))
    assert read_rollout_lines(binary) == []
    assert peek_first_line(binary) is None


@pytest.mark.parametrize("kept", [0.1, 0.5, 0.9])
def test_read_truncated_zst_rollout_does_not_raise(tmp_path: Path, kept: float) -> None:
    """A .zst cut off mid-frame (still being written, partly copied) is not fatal."""
    import zstandard

    f = tmp_path / ROLLOUT_NAME
    lines = [_line("session_meta", {"id": THREAD_ID})] + [
        _line("event_msg", {"type": "token_count", "n": n}) for n in range(2000)
    ]
    f.write_text("".join(json.dumps(line) + "\n" for line in lines))
    whole = zstandard.ZstdCompressor().compress(f.read_bytes())
    truncated = tmp_path / (ROLLOUT_NAME + ".zst")
    truncated.write_bytes(whole[: int(len(whole) * kept)])

    assert len(read_rollout_lines(truncated)) < len(lines)
    peek_first_line(truncated)


def test_rollout_that_cannot_be_read_to_its_end_gives_no_lines(tmp_path: Path) -> None:
    # Imports only add, so the lines before the damage would stay a
    # transcript after the file is whole again.
    lines = [_line("session_meta", {"id": THREAD_ID})] + [
        _line("event_msg", {"type": "token_count", "n": n}) for n in range(2000)
    ]
    data = "".join(json.dumps(line) + "\n" for line in lines).encode()
    damaged = tmp_path / ROLLOUT_NAME
    cut = len(data) * 3 // 4
    damaged.write_bytes(data[:cut] + b"\xff\xfe\xfd" + data[cut:])

    assert read_rollout_lines(damaged) == []


def test_read_rollout_skips_malformed_lines(tmp_path: Path) -> None:
    f = tmp_path / ROLLOUT_NAME
    f.write_text(
        json.dumps(_line("session_meta", {"id": THREAD_ID}))
        + "\nnot json\n"
        + json.dumps(_line("turn_context", {"model": "gpt-5.1-codex"}))
        + "\n"
    )
    lines = read_rollout_lines(f)
    assert len(lines) == 2


def test_load_thread_names(tmp_path: Path) -> None:
    index = tmp_path / "session_index.jsonl"
    index.write_text(
        json.dumps({"id": THREAD_ID, "thread_name": "old-name", "updated_at": 1})
        + "\n"
        + json.dumps({"id": THREAD_ID, "thread_name": "fix-tests", "updated_at": 2})
        + "\n"
    )
    names = load_thread_names(tmp_path)
    assert names == {THREAD_ID: "fix-tests"}  # last entry wins
    assert load_thread_names(tmp_path / "missing") == {}
