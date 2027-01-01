"""Tests for helpers shared by the filesystem transcript sources."""

from pathlib import Path
from urllib.parse import unquote, urlsplit

from inspect_scout.sources._util import filter_and_sort_by_mtime, get_source_uri


def test_filter_and_sort_by_mtime_skips_a_file_that_has_gone(tmp_path: Path) -> None:
    # codex compresses and archives rollouts in place, so a listed file can
    # vanish before its modification time is read
    present = tmp_path / "present.jsonl"
    present.write_text("{}\n")

    assert filter_and_sort_by_mtime([tmp_path / "gone.jsonl", present]) == [present]


def test_source_uri_escapes_what_a_uri_would_read_as_its_own(tmp_path: Path) -> None:
    session_file = tmp_path / "backup#1" / "my session.jsonl"

    uri = urlsplit(get_source_uri(session_file, "thread-1"))
    assert (uri.scheme, unquote(uri.path)) == ("file", str(session_file))
    assert uri.fragment == "thread-1"
