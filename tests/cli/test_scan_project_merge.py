"""Tests that `scout.yaml` is merged into a scan job once and explicit worklist overrides it."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import Any, Callable

import pytest
from click.testing import CliRunner
from inspect_scout import Result, ScanJob, Scanner, Status, Transcript, scan, scanner
from inspect_scout._cli.main import scout
from inspect_scout._scanspec import Worklist

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"
BROKEN_SCANNER = Path(__file__).parent / "broken_scanner.py"


def _setup_project_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project_yaml: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    (tmp_path / "scout.yaml").write_text(project_yaml)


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


@pytest.mark.parametrize(
    ("target_kind", "use_cli_worklist", "expected"),
    [
        pytest.param(
            "scanner",
            False,
            [Worklist(scanner="always_fails", transcripts=["proj_t1", "proj_t2"])],
            id="project-only",
        ),
        pytest.param(
            "scanjob_yaml",
            False,
            [
                Worklist(scanner="always_fails", transcripts=["proj_t1", "proj_t2"]),
                Worklist(scanner="always_fails", transcripts=["job_t1"]),
            ],
            id="project-and-scanjob",
        ),
        pytest.param(
            "scanner",
            True,
            [Worklist(scanner="always_fails", transcripts=["cli_t1", "cli_t2"])],
            id="cli-flag-overrides-project",
        ),
    ],
)
def test_cli_project_worklist_merge_once(
    target_kind: str,
    use_cli_worklist: bool,
    expected: list[Worklist],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`scout scan` merges `scout.yaml` worklist once and lets `--worklist` override it."""
    _setup_project_dir(
        tmp_path,
        monkeypatch,
        f"transcripts: {LOGS_DIR}\n"
        "worklist:\n"
        "  - scanner: always_fails\n"
        "    transcripts: [proj_t1, proj_t2]\n",
    )

    if target_kind == "scanjob_yaml":
        scan_yaml = tmp_path / "scan.yaml"
        scan_yaml.write_text(
            f"scanners:\n"
            f"  - file: {BROKEN_SCANNER}\n"
            f"    name: always_fails\n"
            "worklist:\n"
            "  - scanner: always_fails\n"
            "    transcripts: [job_t1]\n"
        )
        args = [str(scan_yaml)]
    else:
        args = [str(BROKEN_SCANNER)]

    if use_cli_worklist:
        cli_worklist = tmp_path / "cli_worklist.yaml"
        cli_worklist.write_text(
            "- scanner: always_fails\n  transcripts: [cli_t1, cli_t2]\n"
        )
        args.extend(["--worklist", str(cli_worklist)])

    status = _run_cli_dry_run(args, tmp_path, monkeypatch)
    assert status.spec.worklist == expected


def test_cli_project_scanner_instantiated_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scanner declared in `scout.yaml` is instantiated once per `scout scan` run."""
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
    _setup_project_dir(
        tmp_path,
        monkeypatch,
        f"transcripts: {LOGS_DIR}\n"
        "scanners:\n"
        f"  - file: {proj_scanner}\n"
        "    name: proj_counting_scanner\n",
    )

    status = _run_cli_dry_run([str(BROKEN_SCANNER)], tmp_path, monkeypatch)
    assert "proj_counting_scanner" in status.spec.scanners
    assert call_log.read_text().splitlines() == ["called"]


def test_api_scan_worklist_override_and_job_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python `scan()` matches CLI: explicit `worklist=` overrides `scout.yaml`, and reusing a `ScanJob` merges once."""
    _setup_project_dir(
        tmp_path,
        monkeypatch,
        f"transcripts: {LOGS_DIR}\n"
        "worklist:\n"
        "  - scanner: noop\n"
        "    transcripts: [proj_t1]\n",
    )

    @scanner(messages="all")
    def noop() -> Scanner[Transcript]:
        async def _scan(transcript: Transcript) -> Result:
            return Result(value=True)

        return _scan

    # Reusing a ScanJob across dry_run calls does not duplicate scout.yaml's worklist
    job = ScanJob(scanners=[noop()])
    first = scan(
        job,
        scans=str(tmp_path / "s1"),
        model="mockllm/model",
        dry_run=True,
        display="none",
    )
    second = scan(
        job,
        scans=str(tmp_path / "s2"),
        model="mockllm/model",
        dry_run=True,
        display="none",
    )
    assert first.spec.worklist == [Worklist(scanner="noop", transcripts=["proj_t1"])]
    assert second.spec.worklist == [Worklist(scanner="noop", transcripts=["proj_t1"])]

    # Explicit worklist= overrides scout.yaml's worklist, matching CLI --worklist
    override = scan(
        ScanJob(scanners=[noop()]),
        worklist=[Worklist(scanner="noop", transcripts=["api_t1"])],
        scans=str(tmp_path / "s3"),
        model="mockllm/model",
        dry_run=True,
        display="none",
    )
    assert override.spec.worklist == [Worklist(scanner="noop", transcripts=["api_t1"])]
