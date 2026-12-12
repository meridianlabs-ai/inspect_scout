"""Tests for helpers shared by the filesystem transcript sources."""

from pathlib import Path

from inspect_scout.sources._util import filter_and_sort_by_mtime


def test_filter_and_sort_by_mtime_skips_a_file_that_has_gone(tmp_path: Path) -> None:
    # codex compresses and archives rollouts in place, so a listed file can
    # vanish before its modification time is read
    present = tmp_path / "present.jsonl"
    present.write_text("{}\n")

    assert filter_and_sort_by_mtime([tmp_path / "gone.jsonl", present]) == [present]
