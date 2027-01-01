"""Options are honoured on either side of FILE or a subcommand in `scout scan`."""

import importlib
import os
import shutil
from pathlib import Path
from typing import Any, Callable

import click
import pytest
from click.testing import CliRunner
from inspect_scout import Status
from inspect_scout._cli.main import scout

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"
BROKEN_SCANNER = Path(__file__).parent / "broken_scanner.py"


@pytest.mark.parametrize(
    "before_file, expected_max_transcripts",
    [
        pytest.param([], 25, id="file-first"),
        pytest.param(["--dry-run"], 25, id="flag"),
        pytest.param(["--dry-run", "--fail-on-error"], 25, id="flags"),
        pytest.param(["--max-transcripts", "7"], 7, id="opt-value"),
        pytest.param(["--max-transcripts=7"], 7, id="opt-equals-value"),
    ],
)
def test_cli_scan_options_after_file_are_honoured(
    before_file: list[str],
    expected_max_transcripts: int,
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
            *before_file,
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
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert len(statuses) == 1
    spec = statuses[0].spec
    assert spec.transcripts is not None
    assert spec.options.limit == 1
    assert spec.options.max_transcripts == expected_max_transcripts


@pytest.mark.parametrize(
    "before_file, temperature, seed",
    [
        pytest.param(["-Tlogs"], None, None, id="short-attached-value"),
        pytest.param(["--temperature", "-0.5"], -0.5, None, id="negative-float"),
        pytest.param(["--seed", "-1"], None, -1, id="negative-int"),
        pytest.param(
            ["--temperature", "-0.5", "--seed", "-1"], -0.5, -1, id="negative-values"
        ),
    ],
)
def test_cli_scan_dry_run_and_limit_after_file_reach_the_scan(
    before_file: list[str],
    temperature: float | None,
    seed: int | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)

    module = importlib.import_module("inspect_scout._cli.scan")
    scans: list[dict[str, Any]] = []

    def record_scan(*args: Any, **kwargs: Any) -> None:
        scans.append(kwargs)

    monkeypatch.setattr(module, "scan", record_scan)
    # A relative path, since "=" in the value would hide the bug
    shutil.copytree(LOGS_DIR, tmp_path / "logs")
    result = CliRunner().invoke(
        scout,
        ["scan", *before_file, str(BROKEN_SCANNER), "--limit", "1", "--dry-run"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert len(scans) == 1
    assert scans[0]["dry_run"] is True
    assert scans[0]["limit"] == 1
    assert scans[0]["transcripts"] is not None
    assert scans[0]["model_config"].temperature == temperature
    assert scans[0]["model_config"].seed == seed


@pytest.mark.parametrize(
    "before_file, after_file, expiry",
    [
        pytest.param([], ["--cache", "1h"], "1h", id="after-file"),
        pytest.param(["--cache", "1h"], [], "1h", id="before-file"),
        pytest.param(["--cache", "30m"], [], "30m", id="minutes"),
        pytest.param([], ["--cache", "6M"], "6M", id="months"),
        pytest.param([], ["--cache", "+2h"], "+2h", id="plus-sign"),
        pytest.param([], ["--cache=1h"], "1h", id="equals"),
        pytest.param([], ["--cache", "3"], "3D", id="days"),
        pytest.param(["--cache"], [], "7D", id="no-value-before-file"),
        pytest.param([], ["--cache"], "7D", id="no-value-last"),
    ],
)
def test_cli_scan_cache_expiry_reaches_the_scan(
    before_file: list[str],
    after_file: list[str],
    expiry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)

    module = importlib.import_module("inspect_scout._cli.scan")
    scans: list[dict[str, Any]] = []

    def record_scan(*args: Any, **kwargs: Any) -> None:
        scans.append(kwargs)

    monkeypatch.setattr(module, "scan", record_scan)
    shutil.copytree(LOGS_DIR, tmp_path / "logs")
    result = CliRunner().invoke(
        scout,
        [
            "scan",
            *before_file,
            str(BROKEN_SCANNER),
            "-T",
            "logs",
            "--dry-run",
            *after_file,
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert len(scans) == 1
    assert scans[0]["dry_run"] is True
    assert scans[0]["model_config"].cache.expiry == expiry


@pytest.mark.parametrize(
    "before_file, after_file, value",
    [
        pytest.param([], ["--cache", "3d"], "3d", id="lowercase-d-after-file"),
        pytest.param(["--cache", "3d"], [], "3d", id="lowercase-d-before-file"),
        pytest.param([], ["--cache", "1x"], "1x", id="unknown-unit-after-file"),
        pytest.param(["--cache", "1x"], [], "1x", id="unknown-unit-before-file"),
        pytest.param([], ["--cache=3d"], "3d", id="equals"),
    ],
)
def test_cli_scan_cache_invalid_expiry_is_rejected(
    before_file: list[str],
    after_file: list[str],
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
    scans: list[dict[str, Any]] = []

    def record_scan(*args: Any, **kwargs: Any) -> None:
        scans.append(kwargs)

    monkeypatch.setattr(module, "scan", record_scan)
    shutil.copytree(LOGS_DIR, tmp_path / "logs")
    result = CliRunner().invoke(
        scout,
        [
            "scan",
            *before_file,
            str(BROKEN_SCANNER),
            "-T",
            "logs",
            "--dry-run",
            *after_file,
        ],
    )

    assert result.exit_code == 2
    assert f"Invalid value for '--cache': '{value}' is not a valid expiry" in (
        result.output
    )
    assert scans == []


def test_cli_scan_cache_config_file_named_like_an_expiry_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)

    module = importlib.import_module("inspect_scout._cli.scan")
    scans: list[dict[str, Any]] = []

    def record_scan(*args: Any, **kwargs: Any) -> None:
        scans.append(kwargs)

    monkeypatch.setattr(module, "scan", record_scan)
    shutil.copytree(LOGS_DIR, tmp_path / "logs")
    (tmp_path / "3d").write_text("expiry: 2h\n")
    result = CliRunner().invoke(
        scout,
        ["scan", str(BROKEN_SCANNER), "-T", "logs", "--dry-run", "--cache", "3d"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert len(scans) == 1
    assert scans[0]["model_config"].cache.expiry == "2h"


@pytest.mark.parametrize(
    "args, subcommand, expected_params",
    [
        pytest.param(
            ["--dry-run", "resume", "./results", "--fail-on-error"],
            "resume",
            {"scan_location": "./results", "fail_on_error": True},
            id="flag-resume",
        ),
        pytest.param(
            ["--fail-on-error", "list", "./results", "--display", "none"],
            "list",
            {"scans_dir": "./results", "display": "none"},
            id="flag-list",
        ),
        pytest.param(
            ["--limit", "3", "list", "./results", "--display", "none"],
            "list",
            {"scans_dir": "./results", "display": "none"},
            id="opt-value-list",
        ),
    ],
)
def test_cli_scan_subcommand_options_after_group_options_are_honoured(
    args: list[str],
    subcommand: str,
    expected_params: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module(f"inspect_scout._cli.scan_{subcommand}")
    received: list[dict[str, Any]] = []

    def stop_after_parse(ctx: click.Context, *args: Any, **kwargs: Any) -> None:
        received.append(dict(ctx.params))
        ctx.exit(0)

    monkeypatch.setattr(module, "process_common_options", stop_after_parse)
    result = CliRunner().invoke(scout, ["scan", *args], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    assert len(received) == 1
    assert expected_params.items() <= received[0].items()


def test_cli_scan_subcommand_help_after_group_flag() -> None:
    result = CliRunner().invoke(
        scout, ["scan", "--fail-on-error", "resume", "--help"], catch_exceptions=False
    )

    assert result.exit_code == 0, result.output
    assert "Usage: scout scan resume [OPTIONS] SCAN_LOCATION" in result.output


@pytest.mark.parametrize(
    "args, option",
    [
        pytest.param(["FILE", "-T", "LOGS", "--limt", "2"], "--limt", id="after-file"),
        pytest.param(["--limt", "2", "FILE", "-T", "LOGS"], "--limt", id="before-file"),
        pytest.param(["FILE", "-T", "LOGS", "--limt=2"], "--limt", id="equals-value"),
        pytest.param(
            ["FILE", "-T", "LOGS", "--seedd", "42"], "--seedd", id="unsupported"
        ),
        pytest.param(["FILE", "-T", "LOGS", "--verbose"], "--verbose", id="no-value"),
        pytest.param(["FILE", "-T", "LOGS", "-x"], "-x", id="short"),
        pytest.param(
            ["-T./logs", "FILE", "--limt", "2"], "--limt", id="short-attached-value"
        ),
        pytest.param(["--limt", "2"], "--limt", id="no-file"),
        pytest.param(["--limt", "resume", "./results"], "--limt", id="subcommand"),
    ],
)
def test_cli_scan_unknown_option_is_reported_as_an_option(
    args: list[str],
    option: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)

    module = importlib.import_module("inspect_scout._cli.scan")
    scans: list[dict[str, Any]] = []

    def record_scan(*args: Any, **kwargs: Any) -> None:
        scans.append(kwargs)

    monkeypatch.setattr(module, "scan", record_scan)
    replacements = {"FILE": str(BROKEN_SCANNER), "LOGS": str(LOGS_DIR)}
    result = CliRunner().invoke(
        scout,
        ["scan", *(replacements.get(arg, arg) for arg in args)],
        catch_exceptions=False,
    )

    assert result.exit_code == 2, result.output
    assert "No such option" in result.output and option in result.output
    assert "does not exist" not in result.output
    assert scans == []
