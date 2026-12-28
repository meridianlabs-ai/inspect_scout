"""Tests that `scout scan` derives GenerateConfig click.Choice lists from GenerateConfig."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import click
import pytest
from inspect_ai.model import GenerateConfig
from inspect_scout._cli.scan import _generate_config_choice_type, scan_command


def _schema_enum(field_name: str) -> tuple[str, ...]:
    """Read expected string enum values independently from GenerateConfig's JSON schema."""
    prop: dict[str, Any] = GenerateConfig.model_json_schema()["properties"][field_name]
    for branch in prop.get("anyOf", [prop]):
        if "enum" in branch:
            return tuple(branch["enum"])
    raise AssertionError(
        f"No enum found in GenerateConfig JSON schema for {field_name}"
    )


def test_generate_config_choice_options_match_json_schema() -> None:
    """Every GenerateConfig click.Choice option on scout scan matches GenerateConfig's schema."""
    found: set[str] = set()
    for param in scan_command.params:
        if param.name in GenerateConfig.model_fields and isinstance(
            param.type, click.Choice
        ):
            assert param.name is not None
            found.add(param.name)
            assert tuple(param.type.choices) == _schema_enum(param.name)

    assert found == {"reasoning_effort", "reasoning_summary", "reasoning_history"}


def test_scan_command_choices_reflect_updated_generate_config_annotations() -> None:
    """All three choice options derive from GenerateConfig rather than hardcoded lists."""
    script = """
import click
from typing import Literal, Optional
from inspect_ai.model import GenerateConfig

GenerateConfig.model_fields["reasoning_effort"].annotation = Optional[
    Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "synthetic_effort"]
]
GenerateConfig.model_fields["reasoning_summary"].annotation = (
    Literal["none", "concise", "detailed", "auto", "synthetic_summary"] | None
)
GenerateConfig.model_fields["reasoning_history"].annotation = Optional[
    Literal["none", "all", "last", "auto", "synthetic_history"]
]

from inspect_scout._cli.scan import scan_command

params = {p.name: p for p in scan_command.params}
for name, sentinel in (
    ("reasoning_effort", "synthetic_effort"),
    ("reasoning_summary", "synthetic_summary"),
    ("reasoning_history", "synthetic_history"),
):
    param = params[name]
    assert isinstance(param.type, click.Choice)
    assert sentinel in param.type.choices, (name, param.type.choices)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_unsupported_generate_config_annotation_falls_back_to_string_at_import() -> (
    None
):
    """A widened upstream annotation falls back to click.STRING without breaking CLI import."""
    script = """
import click
from typing import Literal
from inspect_ai.model import GenerateConfig

GenerateConfig.model_fields["reasoning_history"].annotation = (
    Literal["none", "all"] | bool | None
)
from inspect_scout._cli.scan import scan_command

params = {p.name: p for p in scan_command.params}
assert params["reasoning_history"].type is click.STRING
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "field_name", ["does_not_exist", "temperature", "cache_prompt"]
)
def test_generate_config_choice_type_falls_back_to_string(field_name: str) -> None:
    assert _generate_config_choice_type(field_name) is click.STRING
