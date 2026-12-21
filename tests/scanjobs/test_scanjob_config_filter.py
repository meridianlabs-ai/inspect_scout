"""Tests that a scan job config cannot specify `filter` without `transcripts`."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import Any, Callable

import pytest
from click.testing import CliRunner
from inspect_ai._util.error import PrerequisiteError
from inspect_scout import Status, scan, transcripts_from
from inspect_scout._cli.main import scout
from inspect_scout._scanjob_config import ScanJobConfig
from inspect_scout._scanspec import ScannerSpec

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"
BROKEN_SCANNER = Path(__file__).resolve().parent.parent / "cli" / "broken_scanner.py"


def _clear_scout_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)


def _run_cli_dry_run(
    scan_yaml: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Status:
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
            str(scan_yaml),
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
    ("filter_yaml", "project_yaml", "extra_args"),
    [
        pytest.param(
            "filter: \"task_set = 'popularity'\"\n",
            None,
            ["-T", str(LOGS_DIR)],
            id="string-filter-cli-transcripts",
        ),
        pytest.param(
            "filter:\n  - \"task_set = 'popularity'\"\n",
            f"transcripts: {LOGS_DIR}\n",
            [],
            id="list-filter-project-transcripts",
        ),
        pytest.param(
            'filter: ""\n',
            None,
            ["-T", str(LOGS_DIR)],
            id="empty-string-filter",
        ),
    ],
)
def test_cli_scanjob_yaml_filter_without_transcripts_raises(
    filter_yaml: str,
    project_yaml: str | None,
    extra_args: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`scout scan scan.yaml` rejects `filter` without `transcripts` instead of dropping it."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    _clear_scout_env(monkeypatch)
    if project_yaml is not None:
        (tmp_path / "scout.yaml").write_text(project_yaml)

    scan_yaml = tmp_path / "scan.yaml"
    scan_yaml.write_text(
        f"scanners:\n  - file: {BROKEN_SCANNER}\n    name: always_fails\n{filter_yaml}"
    )

    result = CliRunner().invoke(
        scout,
        [
            "scan",
            str(scan_yaml),
            *extra_args,
            "--scans",
            str(tmp_path / "scans"),
            "--model",
            "mockllm/model",
            "--dry-run",
            "--display",
            "none",
        ],
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, PrerequisiteError)
    assert "filter" in str(result.exception)
    assert "transcripts" in str(result.exception)


def test_scan_api_scanjob_config_filter_without_transcripts_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`scan(ScanJobConfig(filter=...), transcripts=...)` rejects `filter` without `transcripts`."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    _clear_scout_env(monkeypatch)

    config = ScanJobConfig(
        scanners=[ScannerSpec(name="always_fails", file=str(BROKEN_SCANNER))],
        filter="task_set = 'popularity'",
    )
    with pytest.raises(PrerequisiteError, match="filter.*transcripts"):
        scan(
            config,
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(tmp_path / "scans"),
            model="mockllm/model",
            dry_run=True,
            display="none",
        )


@pytest.mark.parametrize(
    ("project_yaml", "scan_filter_yaml"),
    [
        pytest.param(
            None,
            "filter:\n  - \"task_set = 'popularity'\"\n",
            id="scanjob-filter-with-transcripts",
        ),
        pytest.param(
            "filter:\n  - \"task_set = 'popularity'\"\n",
            "",
            id="project-filter-without-project-transcripts",
        ),
    ],
)
def test_valid_filter_configs_still_apply(
    project_yaml: str | None,
    scan_filter_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valid `scan.yaml` and `scout.yaml` filter configurations continue to apply."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    _clear_scout_env(monkeypatch)
    if project_yaml is not None:
        (tmp_path / "scout.yaml").write_text(project_yaml)

    scan_yaml = tmp_path / "scan.yaml"
    scan_yaml.write_text(
        f"scanners:\n"
        f"  - file: {BROKEN_SCANNER}\n"
        f"    name: always_fails\n"
        f"transcripts: {LOGS_DIR}\n"
        f"{scan_filter_yaml}"
    )

    status = _run_cli_dry_run(scan_yaml, tmp_path, monkeypatch)
    assert status.spec.transcripts is not None
    assert len(status.spec.transcripts.transcript_ids) == 100
