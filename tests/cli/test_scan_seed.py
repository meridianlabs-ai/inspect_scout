"""`scout scan --seed` sets `GenerateConfig.seed`."""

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
  seed: 7
"""
ENV = "SCOUT_SCAN_SEED"


@pytest.mark.parametrize(
    "options, env, project_yaml, expected",
    [
        pytest.param([], {}, None, None, id="default"),
        pytest.param(["--seed", "42"], {}, None, 42, id="option"),
        pytest.param([], {ENV: "42"}, None, 42, id="env"),
        pytest.param([], {}, PROJECT_YAML, 7, id="scanjob"),
        pytest.param(["--seed", "42"], {}, PROJECT_YAML, 42, id="option-over-scanjob"),
        pytest.param([], {ENV: "42"}, PROJECT_YAML, 7, id="scanjob-over-env"),
    ],
)
def test_cli_scan_seed(
    options: list[str],
    env: dict[str, str],
    project_yaml: str | None,
    expected: int | None,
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
    assert model.config.seed == expected
