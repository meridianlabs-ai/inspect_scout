from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import click
import inspect_scout._cli.view as view_cli
import pytest
from click.testing import CliRunner
from inspect_scout._view.network import ViewerNetworkPolicyError


def test_view_network_options_are_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_view(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(view_cli, "view", fake_view)
    monkeypatch.setattr(
        view_cli, "process_common_options", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(view_cli, "resolve_view_authorization", lambda: None)

    result = CliRunner().invoke(
        view_cli.view_command,
        [
            "--trusted-origin",
            "http://my-scout:7576",
            "--trusted-origin",
            "https://scout.example",
            "--trusted-host",
            "health.internal:7576",
            "--unsafe-allow-unauthenticated",
            "--root-path",
            "/proxy",
        ],
        standalone_mode=False,
    )

    assert result.exit_code == 0, result.output
    assert captured["trusted_origins"] == (
        "http://my-scout:7576",
        "https://scout.example",
    )
    assert captured["trusted_hosts"] == ("health.internal:7576",)
    assert captured["unsafe_allow_unauthenticated"] is True
    assert captured["root_path"] == "/proxy"


def test_view_authorization_is_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_view(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(view_cli, "view", fake_view)
    monkeypatch.setattr(
        view_cli, "process_common_options", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(view_cli, "resolve_view_authorization", lambda: "secret")

    result = CliRunner().invoke(
        view_cli.view_command,
        [],
        standalone_mode=False,
    )

    assert result.exit_code == 0, result.output
    assert captured["authorization"] == "secret"


def test_view_policy_errors_are_usage_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_view(**_kwargs: Any) -> None:
        raise ViewerNetworkPolicyError("unsafe viewer configuration")

    monkeypatch.setattr(view_cli, "view", fake_view)
    monkeypatch.setattr(
        view_cli, "process_common_options", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(view_cli, "resolve_view_authorization", lambda: None)

    result = CliRunner().invoke(
        view_cli.view_command,
        [],
        standalone_mode=False,
    )

    assert isinstance(result.exception, click.UsageError)
    assert "unsafe viewer configuration" in str(result.exception)


@pytest.fixture
def view_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record calls to the view server instead of starting it."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(view_cli, "view", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(
        view_cli, "process_common_options", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(view_cli, "resolve_view_authorization", lambda: None)
    return calls


@pytest.fixture
def bundle_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record calls to the bundler instead of writing a bundle."""
    import inspect_scout._cli.bundle as bundle_cli

    calls: list[dict[str, Any]] = []

    async def fake_bundle_view(**kwargs: Any) -> None:
        calls.append({**kwargs, "cwd": os.getcwd()})

    monkeypatch.setattr(bundle_cli, "bundle_view", fake_bundle_view)
    monkeypatch.setattr(
        bundle_cli, "process_common_options", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(bundle_cli, "top_level_async_init", lambda *_args: None)
    return calls


def test_view_bundle_runs_the_bundler(
    tmp_path: Path,
    view_calls: list[dict[str, Any]],
    bundle_calls: list[dict[str, Any]],
) -> None:
    project = tmp_path / "proj"
    project.mkdir()

    result = CliRunner().invoke(
        view_cli.view_command,
        ["bundle", str(project), "-o", str(tmp_path / "out"), "--shard-size", "7"],
        standalone_mode=False,
    )

    assert result.exit_code == 0, result.output
    assert view_calls == []
    assert len(bundle_calls) == 1
    assert bundle_calls[0]["output_dir"] == tmp_path / "out"
    assert bundle_calls[0]["shard_size"] == 7
    assert Path(bundle_calls[0]["cwd"]) == project


@pytest.mark.parametrize(
    "args,expected",
    [
        (["-T", "bundle"], {"transcripts": "bundle"}),
        (["--scans", "bundle"], {"scans": "bundle"}),
        (["--transcripts=bundle"], {"transcripts": "bundle"}),
        (["--trusted-origin", "bundle"], {"trusted_origins": ("bundle",)}),
    ],
)
def test_view_option_value_named_bundle_is_not_a_subcommand(
    args: list[str],
    expected: dict[str, Any],
    view_calls: list[dict[str, Any]],
    bundle_calls: list[dict[str, Any]],
) -> None:
    result = CliRunner().invoke(view_cli.view_command, args, standalone_mode=False)

    assert result.exit_code == 0, result.output
    assert bundle_calls == []
    assert len(view_calls) == 1
    assert expected.items() <= view_calls[0].items()


@pytest.mark.parametrize(
    "args",
    [
        ["proj", "bundle", "-o", "out"],
        ["-T", "transcripts", "bundle", "-o", "out"],
    ],
)
def test_view_arguments_before_bundle_are_rejected(
    args: list[str],
    view_calls: list[dict[str, Any]],
    bundle_calls: list[dict[str, Any]],
) -> None:
    result = CliRunner().invoke(view_cli.view_command, args, standalone_mode=False)

    assert isinstance(result.exception, click.UsageError)
    assert "after 'bundle'" in str(result.exception)
    assert view_calls == []
    assert bundle_calls == []


@pytest.mark.parametrize(
    "option", [["--shard-size", "0"], ["--shard-size", "-1"], ["--max-details", "-1"]]
)
def test_view_bundle_rejects_invalid_limits(
    tmp_path: Path, option: list[str], bundle_calls: list[dict[str, Any]]
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command,
        ["bundle", "-o", str(tmp_path / "out"), *option],
        standalone_mode=False,
    )

    assert isinstance(result.exception, click.BadParameter)
    assert bundle_calls == []
    assert not (tmp_path / "out").exists()


def test_view_bundle_rejects_a_remote_output(
    bundle_calls: list[dict[str, Any]],
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command,
        ["bundle", "-o", "s3://bucket/site"],
        standalone_mode=False,
    )

    assert isinstance(result.exception, click.BadParameter)
    assert "local directory" in str(result.exception)
    assert bundle_calls == []


@pytest.mark.parametrize(
    "args,env,expected",
    [
        ([], {}, None),
        (["--no-trust-content"], {}, False),
        ([], {"SCOUT_VIEW_TRUST_CONTENT": "false"}, False),
    ],
)
def test_view_bundle_takes_the_viewer_trust_cap(
    tmp_path: Path,
    args: list[str],
    env: dict[str, str],
    expected: bool | None,
    bundle_calls: list[dict[str, Any]],
) -> None:
    result = CliRunner(env=env).invoke(
        view_cli.view_command,
        ["bundle", "-o", str(tmp_path / "out"), *args],
        standalone_mode=False,
    )

    assert result.exit_code == 0, result.output
    assert bundle_calls[0]["config"].trust_content_cli is expected


@pytest.mark.parametrize("option", ["-T", "--scans"])
def test_view_bundle_rejects_a_missing_local_data_dir(
    tmp_path: Path, option: str, bundle_calls: list[dict[str, Any]]
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command,
        ["bundle", str(tmp_path), option, "./nope", "-o", str(tmp_path / "out")],
        standalone_mode=False,
    )

    assert isinstance(result.exception, click.BadParameter)
    assert "nope" in str(result.exception)
    assert bundle_calls == []
    assert not (tmp_path / "nope").exists()


@pytest.mark.parametrize(
    "args",
    [
        ["{project}", "--port", "8080"],
        ["--port", "8080", "{project}"],
    ],
)
def test_view_takes_options_on_either_side_of_project_dir(
    tmp_path: Path,
    args: list[str],
    view_calls: list[dict[str, Any]],
    bundle_calls: list[dict[str, Any]],
) -> None:
    project = str(tmp_path)
    result = CliRunner().invoke(
        view_cli.view_command,
        [arg.format(project=project) for arg in args],
        standalone_mode=False,
    )

    assert result.exit_code == 0, result.output
    assert bundle_calls == []
    assert len(view_calls) == 1
    assert view_calls[0]["project_dir"] == project
    assert view_calls[0]["port"] == 8080
