"""Tests that `scout scan` merges `scout.yaml` into a scan job once, not twice."""

from __future__ import annotations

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


def _clear_scout_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)


def _run_cli_dry_run(
    args: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Status:
    module = importlib.import_module("inspect_scout._cli.scan")
    original_scan: Callable[..., Status] = module.scan
    statuses: list[Status] = []

    def observe_scan(*call_args: Any, **call_kwargs: Any) -> Status:
        status = original_scan(*call_args, **call_kwargs)
        statuses.append(status)
        return status

    monkeypatch.setattr(module, "scan", observe_scan)
    result = CliRunner().invoke(
        scout,
        [
            "scan",
            *args,
            "--scans",
            str(tmp_path / "scans"),
            "--model",
            "mockllm/model",
            "--dry-run",
            "--display",
            "none",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert len(statuses) == 1
    return statuses[0]


def test_cli_project_worklist_not_duplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`scout.yaml` worklist entries appear once in `ScanSpec.worklist`."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    _clear_scout_env(monkeypatch)
    (tmp_path / "scout.yaml").write_text(
        f"transcripts: {LOGS_DIR}\n"
        "worklist:\n"
        "  - scanner: always_fails\n"
        "    transcripts: [t1, t2]\n"
    )

    status = _run_cli_dry_run([str(BROKEN_SCANNER)], tmp_path, monkeypatch)
    assert status.spec.worklist == [
        Worklist(scanner="always_fails", transcripts=["t1", "t2"])
    ]


def test_cli_project_and_scanjob_worklists_merged_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Project and scan job worklists combine once without duplicating project entries."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    _clear_scout_env(monkeypatch)
    (tmp_path / "scout.yaml").write_text(
        f"transcripts: {LOGS_DIR}\n"
        "worklist:\n"
        "  - scanner: always_fails\n"
        "    transcripts: [proj_t1]\n"
    )
    scan_yaml = tmp_path / "scan.yaml"
    scan_yaml.write_text(
        f"scanners:\n"
        f"  - file: {BROKEN_SCANNER}\n"
        f"    name: always_fails\n"
        "worklist:\n"
        "  - scanner: always_fails\n"
        "    transcripts: [job_t1]\n"
    )

    status = _run_cli_dry_run([str(scan_yaml)], tmp_path, monkeypatch)
    assert status.spec.worklist == [
        Worklist(scanner="always_fails", transcripts=["proj_t1"]),
        Worklist(scanner="always_fails", transcripts=["job_t1"]),
    ]


def test_cli_worklist_flag_overrides_project_worklist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit `--worklist` flag replaces `scout.yaml`'s worklist instead of appending to it."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    _clear_scout_env(monkeypatch)
    (tmp_path / "scout.yaml").write_text(
        f"transcripts: {LOGS_DIR}\n"
        "worklist:\n"
        "  - scanner: always_fails\n"
        "    transcripts: [proj_t1]\n"
    )
    cli_worklist = tmp_path / "cli_worklist.yaml"
    cli_worklist.write_text(
        "- scanner: always_fails\n  transcripts: [cli_t1, cli_t2]\n"
    )

    status = _run_cli_dry_run(
        [str(BROKEN_SCANNER), "--worklist", str(cli_worklist)],
        tmp_path,
        monkeypatch,
    )
    assert status.spec.worklist == [
        Worklist(scanner="always_fails", transcripts=["cli_t1", "cli_t2"])
    ]


def test_cli_project_scanner_instantiated_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scanner declared in `scout.yaml` is instantiated once per `scout scan` run."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    _clear_scout_env(monkeypatch)

    call_log = tmp_path / "calls.txt"
    proj_scanner = tmp_path / "proj_scanner.py"
    proj_scanner.write_text(
        "from inspect_scout import Result, Scanner, Transcript, scanner\n"
        "\n"
        "@scanner(messages='all')\n"
        "def proj_counting_scanner() -> Scanner[Transcript]:\n"
        f"    with open({str(call_log)!r}, 'a') as f:\n"
        "        f.write('called\\n')\n"
        "    async def scan(transcript: Transcript) -> Result:\n"
        "        return Result(value=True)\n"
        "    return scan\n"
    )
    (tmp_path / "scout.yaml").write_text(
        f"transcripts: {LOGS_DIR}\n"
        "scanners:\n"
        f"  - file: {proj_scanner}\n"
        "    name: proj_counting_scanner\n"
    )

    status = _run_cli_dry_run([str(BROKEN_SCANNER)], tmp_path, monkeypatch)
    assert "proj_counting_scanner" in status.spec.scanners
    assert call_log.read_text().splitlines() == ["called"]
