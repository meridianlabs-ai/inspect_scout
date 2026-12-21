"""Tests that `scout scan` derives GenerateConfig click.Choice lists from GenerateConfig."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, Optional, Union

import click
import pytest
from click.testing import CliRunner
from inspect_ai.model import GenerateConfig
from inspect_scout import Status
from inspect_scout._cli.main import scout
from inspect_scout._cli.scan import (
    _generate_config_choices,
    _literal_choices,
    scan_command,
)
from typing_extensions import TypeAliasType

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"
BROKEN_SCANNER = Path(__file__).parent / "broken_scanner.py"


def test_scan_command_choices_derived_dynamically_from_generate_config() -> None:
    """Adding a Literal value to GenerateConfig updates scout scan's click.Choice."""
    script = """
import click
from typing import Literal, Optional
from inspect_ai.model import GenerateConfig

orig_ann = GenerateConfig.model_fields["reasoning_effort"].annotation
GenerateConfig.model_fields["reasoning_effort"].annotation = Optional[
    Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
]
from inspect_scout._cli.scan import scan_command

params = {p.name: p for p in scan_command.params}
param = params["reasoning_effort"]
assert isinstance(param.type, click.Choice)
assert "ultra" in param.type.choices, param.type.choices
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_all_generate_config_choice_options_match_model_fields() -> None:
    """Every GenerateConfig click.Choice option on scout scan matches GenerateConfig."""
    found: set[str] = set()
    for param in scan_command.params:
        if param.name in GenerateConfig.model_fields and isinstance(
            param.type, click.Choice
        ):
            assert param.name is not None
            found.add(param.name)
            assert tuple(param.type.choices) == _generate_config_choices(param.name)

    assert found == {"reasoning_effort", "reasoning_summary", "reasoning_history"}


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        pytest.param(Literal["a", "b"], ("a", "b"), id="plain-literal"),
        pytest.param(Optional[Literal["a", "b"]], ("a", "b"), id="optional-literal"),
        pytest.param(Literal["a", "b"] | None, ("a", "b"), id="pep604-union-none"),
        pytest.param(
            Annotated[Literal["a", "b"] | None, "meta"],
            ("a", "b"),
            id="annotated-optional-literal",
        ),
        pytest.param(
            Union[Literal["a", "b"], Literal["b", "c"], None],
            ("a", "b", "c"),
            id="union-of-literals-deduped",
        ),
        pytest.param(
            TypeAliasType("ModeAlias", Literal["x", "y"] | None),
            ("x", "y"),
            id="type-alias-type",
        ),
    ],
)
def test_literal_choices_extracts_valid_annotations(
    annotation: Any, expected: tuple[str, ...]
) -> None:
    assert _literal_choices(annotation) == expected


@pytest.mark.parametrize(
    "annotation",
    [
        pytest.param(float | None, id="non-literal"),
        pytest.param(Literal["auto"] | bool | None, id="mixed-literal-and-bool"),
        pytest.param(Literal[1, 2], id="non-string-literal"),
        pytest.param(None, id="none-only"),
    ],
)
def test_literal_choices_rejects_non_string_literal_annotations(
    annotation: Any,
) -> None:
    with pytest.raises(ValueError):
        _literal_choices(annotation)


@pytest.mark.parametrize(
    "field_name",
    ["does_not_exist", "temperature", "cache_prompt"],
)
def test_generate_config_choices_rejects_invalid_fields(field_name: str) -> None:
    with pytest.raises(ValueError):
        _generate_config_choices(field_name)


@pytest.mark.parametrize(
    "value",
    _generate_config_choices("reasoning_history"),
)
def test_cli_scan_reasoning_history(
    value: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)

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
            "--reasoning-history",
            value,
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert len(statuses) == 1
    model = statuses[0].spec.model
    assert model is not None
    assert model.config.reasoning_history == value
