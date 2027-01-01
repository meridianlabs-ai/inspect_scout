"""`scout scan --reasoning-effort` accepts every `GenerateConfig` value."""

import importlib
import os
from pathlib import Path
from typing import Any, Callable

import pytest
from click.testing import CliRunner
from inspect_scout import Status
from inspect_scout._cli.main import scout

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"
BROKEN_SCANNER = Path(__file__).parent / "broken_scanner.py"

PROJECT_YAML = """\
model: mockllm/model
generate_config:
  reasoning_effort: max
"""
ENV = "SCOUT_SCAN_REASONING_EFFORT"


@pytest.mark.parametrize(
    "options, env, project_yaml, expected",
    [
        pytest.param(["--reasoning-effort", "none"], {}, None, "none", id="none"),
        pytest.param(
            ["--reasoning-effort", "minimal"], {}, None, "minimal", id="minimal"
        ),
        pytest.param(["--reasoning-effort", "low"], {}, None, "low", id="low"),
        pytest.param(["--reasoning-effort", "medium"], {}, None, "medium", id="medium"),
        pytest.param(["--reasoning-effort", "high"], {}, None, "high", id="high"),
        pytest.param(["--reasoning-effort", "xhigh"], {}, None, "xhigh", id="xhigh"),
        pytest.param(["--reasoning-effort", "max"], {}, None, "max", id="max"),
        pytest.param([], {ENV: "none"}, None, "none", id="env-none"),
        pytest.param([], {ENV: "xhigh"}, None, "xhigh", id="env-xhigh"),
        pytest.param([], {ENV: "max"}, None, "max", id="env-max"),
        pytest.param([], {}, PROJECT_YAML, "max", id="scanjob"),
        pytest.param(
            ["--reasoning-effort", "none"],
            {},
            PROJECT_YAML,
            "none",
            id="option-over-scanjob",
        ),
        pytest.param([], {ENV: "xhigh"}, PROJECT_YAML, "max", id="scanjob-over-env"),
    ],
)
def test_cli_scan_reasoning_effort(
    options: list[str],
    env: dict[str, str],
    project_yaml: str | None,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    if project_yaml is not None:
        (tmp_path / "scout.yaml").write_text(project_yaml)
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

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
            str(BROKEN_SCANNER),
            "-T",
            str(LOGS_DIR),
            "--scans",
            str(tmp_path / "scans"),
            "--limit",
            "1",
            "--max-processes",
            "1",
            "--display",
            "none",
            "--model",
            "mockllm/model",
            "--dry-run",
            *options,
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert len(statuses) == 1
    model = statuses[0].spec.model
    assert model is not None
    assert model.config.reasoning_effort == expected
