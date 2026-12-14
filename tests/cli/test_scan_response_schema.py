"""`scout scan --response-schema` reaches the scan's model config."""

import importlib
import os
from pathlib import Path
from typing import Any, Callable

import pytest
from click.testing import CliRunner
from inspect_ai.model import ResponseSchema
from inspect_ai.util import JSONSchema
from inspect_scout import Status
from inspect_scout._cli.main import scout

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"
BROKEN_SCANNER = Path(__file__).parent / "broken_scanner.py"

CLI_SCHEMA_JSON = (
    '{"name": "answer", "json_schema": {"type": "object"}, "strict": true}'
)
CLI_SCHEMA = ResponseSchema(
    name="answer", json_schema=JSONSchema(type="object"), strict=True
)
JOB_SCHEMA = ResponseSchema(name="verdict", json_schema=JSONSchema(type="string"))
PROJECT_YAML = """\
model: mockllm/model
generate_config:
  response_schema:
    name: verdict
    json_schema:
      type: string
"""


@pytest.mark.parametrize(
    "options, env, project_yaml, expected",
    [
        pytest.param(
            ["--response-schema", CLI_SCHEMA_JSON], {}, None, CLI_SCHEMA, id="option"
        ),
        pytest.param(
            [],
            {"SCOUT_SCAN_RESPONSE_SCHEMA": CLI_SCHEMA_JSON},
            None,
            CLI_SCHEMA,
            id="env",
        ),
        pytest.param([], {}, PROJECT_YAML, JOB_SCHEMA, id="scanjob"),
        pytest.param(
            ["--response-schema", CLI_SCHEMA_JSON],
            {},
            PROJECT_YAML,
            CLI_SCHEMA,
            id="option-over-scanjob",
        ),
        pytest.param(
            [],
            {"SCOUT_SCAN_RESPONSE_SCHEMA": CLI_SCHEMA_JSON},
            PROJECT_YAML,
            JOB_SCHEMA,
            id="scanjob-over-env",
        ),
    ],
)
def test_cli_scan_response_schema(
    options: list[str],
    env: dict[str, str],
    project_yaml: str | None,
    expected: ResponseSchema,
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
    assert model.config.response_schema == expected
