"""`scout scan --worklist` applies to a scan job (issue #892)."""

import importlib
import os
from pathlib import Path
from typing import Any, Callable

import pytest
from click.testing import CliRunner
from inspect_scout import Status
from inspect_scout._cli.main import scout
from inspect_scout._scanspec import Worklist

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"
BROKEN_SCANNER = Path(__file__).parent / "broken_scanner.py"

SCANJOB = f"""
from inspect_scout import ScanJob, scanjob, transcripts_from
from broken_scanner import always_fails

@scanjob
def job() -> ScanJob:
    return ScanJob(transcripts=transcripts_from({str(LOGS_DIR)!r}), scanners=[always_fails()])
"""


def test_cli_worklist_applies_to_scanjob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(BROKEN_SCANNER.parent))
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)

    scanjob_file = tmp_path / "scanjob.py"
    scanjob_file.write_text(SCANJOB)
    worklist_file = tmp_path / "worklist.yaml"
    worklist_file.write_text("- scanner: always_fails\n  transcripts: [t1, t2]\n")

    module = importlib.import_module("inspect_scout._cli.scan")
    original_scan: Callable[..., Status] = module.scan
    statuses: list[Status] = []

    def observe_scan(*args: Any, **kwargs: Any) -> Status:
        status = original_scan(*args, **kwargs)
        statuses.append(status)
        return status

    monkeypatch.setattr(module, "scan", observe_scan)
    result = CliRunner().invoke(
        scout,
        [
            "scan",
            str(scanjob_file),
            "--worklist",
            str(worklist_file),
            "--display",
            "none",
            "--model",
            "mockllm/model",
            "--dry-run",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert len(statuses) == 1
    assert statuses[0].spec.worklist == [
        Worklist(scanner="always_fails", transcripts=["t1", "t2"])
    ]
