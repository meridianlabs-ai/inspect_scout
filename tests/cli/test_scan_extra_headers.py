"""`scout scan --extra-headers` sets `GenerateConfig.extra_headers`."""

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
  extra_headers:
    X-Trace-Id: from-job
"""
ENV = "SCOUT_SCAN_EXTRA_HEADERS"
OPTION = '{"X-Trace-Id": "from-cli"}'
ENV_VALUE = '{"X-Trace-Id": "from-env"}'


@pytest.mark.parametrize(
    "options, env, project_yaml, expected",
    [
        pytest.param([], {}, None, None, id="default"),
        pytest.param(
            ["--extra-headers", OPTION],
            {},
            None,
            {"X-Trace-Id": "from-cli"},
            id="option",
        ),
        pytest.param(
            ["--extra-headers", "X-Trace-Id: yaml"],
            {},
            None,
            {"X-Trace-Id": "yaml"},
            id="option-yaml",
        ),
        pytest.param([], {ENV: ENV_VALUE}, None, {"X-Trace-Id": "from-env"}, id="env"),
        pytest.param([], {}, PROJECT_YAML, {"X-Trace-Id": "from-job"}, id="scanjob"),
        pytest.param(
            ["--extra-headers", OPTION],
            {},
            PROJECT_YAML,
            {"X-Trace-Id": "from-cli"},
            id="option-over-scanjob",
        ),
        pytest.param(
            [],
            {ENV: ENV_VALUE},
            PROJECT_YAML,
            {"X-Trace-Id": "from-job"},
            id="scanjob-over-env",
        ),
    ],
)
def test_cli_scan_extra_headers(
    options: list[str],
    env: dict[str, str],
    project_yaml: str | None,
    expected: dict[str, str] | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra_headers = _scan_extra_headers(
        str(BROKEN_SCANNER), options, env, project_yaml, tmp_path, monkeypatch
    )
    assert extra_headers == expected


def _scan_extra_headers(
    scan_file: str,
    options: list[str],
    env: dict[str, str],
    project_yaml: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, str] | None:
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
            scan_file,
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
    return model.config.extra_headers


@pytest.mark.parametrize(
    "options, expected",
    [
        pytest.param([], {"X-Trace-Id": "from-job"}, id="scanjob"),
        pytest.param(
            ["--extra-headers", OPTION], {"X-Trace-Id": "from-cli"}, id="option"
        ),
    ],
)
def test_cli_scan_extra_headers_scanjob_file(
    options: list[str],
    expected: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = tmp_path / "job.yaml"
    job.write_text(
        f"scanners:\n  - name: always_fails\n    file: {BROKEN_SCANNER}\n"
        + PROJECT_YAML
    )
    extra_headers = _scan_extra_headers(
        str(job), options, {}, None, tmp_path, monkeypatch
    )
    assert extra_headers == expected


def test_cli_scan_extra_headers_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    result = CliRunner().invoke(
        scout,
        [
            "scan",
            str(BROKEN_SCANNER),
            "-T",
            str(LOGS_DIR),
            "--model",
            "mockllm/model",
            "--dry-run",
            "--extra-headers",
            "[secret-value",
        ],
    )

    assert result.exit_code == 2
    assert "Could not read --extra-headers" in result.output
    assert "secret-value" not in result.output
