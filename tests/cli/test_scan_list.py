"""Tests for `scout scan list`."""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from inspect_scout._cli import scan_list as scan_list_module
from inspect_scout._cli.main import scout
from inspect_scout._recorder.recorder import Status
from inspect_scout._recorder.summary import Summary
from inspect_scout._scanner.result import Error
from inspect_scout._scanspec import ScanSpec
from rich.table import Table


def _status(
    location: str, *, day: int, complete: bool = True, errors: int = 0
) -> Status:
    return Status(
        complete=complete,
        spec=ScanSpec(
            scan_name="test",
            scanners={},
            transcripts=None,
            timestamp=datetime(2026, 1, day, 12, 0, tzinfo=timezone.utc),
        ),
        location=location,
        summary=Summary(),
        errors=[
            Error(
                transcript_id=f"t{i}",
                scanner="s",
                error="failed",
                traceback="",
                refusal=False,
            )
            for i in range(errors)
        ],
    )


@pytest.fixture
def two_scans(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub `scan_list()` with an older and a newer scan."""

    def stub(scans_dir: str) -> list[Status]:
        return [
            _status("scans/scan_id=old", day=1),
            _status("scans/scan_id=new", day=2, complete=False, errors=2),
        ]

    monkeypatch.setattr(scan_list_module, "scan_list", stub)


@pytest.mark.usefixtures("two_scans")
def test_json_lists_scans_newest_first() -> None:
    result = CliRunner().invoke(scout, ["scan", "list", "scans", "--json"])

    assert result.exit_code == 0, result.output
    scans = json.loads(result.output)
    assert [datetime.fromisoformat(scan.pop("time")) for scan in scans] == [
        datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc),
        datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    ]
    assert scans == [
        {"scan": "scans/scan_id=new", "status": "pending", "errors": 2},
        {"scan": "scans/scan_id=old", "status": "complete", "errors": 0},
    ]


@pytest.mark.usefixtures("two_scans")
def test_table_is_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    printed: list[Table] = []
    monkeypatch.setattr(
        scan_list_module, "display", lambda: SimpleNamespace(print=printed.append)
    )

    result = CliRunner().invoke(scout, ["scan", "list", "scans"])

    assert result.exit_code == 0, result.output
    (table,) = printed
    assert [column.header for column in table.columns] == [
        "time",
        "scan",
        "status",
        "errors",
    ]
    assert list(table.columns[1].cells) == ["scans/scan_id=new", "scans/scan_id=old"]
    assert list(table.columns[2].cells) == ["pending", "complete"]
    assert list(table.columns[3].cells) == ["2", "0"]


def test_json_with_no_scans(tmp_path: Path) -> None:
    result = CliRunner().invoke(scout, ["scan", "list", str(tmp_path), "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []
