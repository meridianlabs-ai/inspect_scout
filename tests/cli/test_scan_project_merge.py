"""Tests that `scout.yaml` is merged into a scan job once and explicit worklist overrides it."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import Any, Callable

import pytest
from click.testing import CliRunner
from inspect_ai.model import GenerateConfig
from inspect_scout import (
    Result,
    ScanJob,
    Scanner,
    Status,
    Transcript,
    scan,
    scanjob,
    scanner,
)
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
    monkeypatch.delenv("INSPECT_LOG_DIR", raising=False)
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
            [
                Worklist(scanner="always_fails", transcripts=["proj_t1", "proj_t2"]),
                Worklist(scanner="proj_other", transcripts=["proj_o1"]),
            ],
            id="project-only",
        ),
        pytest.param(
            "scanjob_yaml",
            False,
            [
                Worklist(scanner="always_fails", transcripts=["job_t1"]),
                Worklist(scanner="proj_other", transcripts=["proj_o1"]),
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
    other_scanner = tmp_path / "other_scanner.py"
    other_scanner.write_text(
        "from inspect_scout import Result, Scanner, Transcript, scanner\n"
        "@scanner(messages='all')\n"
        "def proj_other() -> Scanner[Transcript]:\n"
        "    async def _scan(t: Transcript) -> Result:\n"
        "        return Result(value=True)\n"
        "    return _scan\n"
    )
    _setup_project_dir(
        tmp_path,
        monkeypatch,
        f"transcripts: {LOGS_DIR}\n"
        "scanners:\n"
        f"  - file: {other_scanner}\n"
        "    name: proj_other\n"
        "worklist:\n"
        "  - scanner: always_fails\n"
        "    transcripts: [proj_t1, proj_t2]\n"
        "  - scanner: proj_other\n"
        "    transcripts: [proj_o1]\n",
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


def test_cli_model_override_keeps_generation_defaults_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_project_dir(
        tmp_path,
        monkeypatch,
        f"transcripts: {LOGS_DIR}\n"
        "model: uninstalled/project\n"
        "model_base_url: https://project.invalid/v1\n"
        "model_args: {region: project}\n"
        "generate_config: {temperature: 0.9}\n",
    )
    # The helper passes --model mockllm/model.
    spec = _run_cli_dry_run([str(BROKEN_SCANNER)], tmp_path, monkeypatch).spec
    assert spec.model is not None
    assert spec.model.model == "mockllm/model"
    assert spec.model.base_url is None
    assert spec.model.args == {}
    assert spec.model.config.temperature == 0.9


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
    """Python `scan()` matches CLI: explicit `worklist=` overrides `scout.yaml`, and reusing a `ScanJob` does not duplicate project settings."""
    _setup_project_dir(
        tmp_path,
        monkeypatch,
        f"transcripts: {LOGS_DIR}\n"
        "worklist:\n"
        "  - scanner: noop\n"
        "    transcripts: [proj_t1]\n"
        "  - scanner: other\n"
        "    transcripts: [proj_t2]\n",
    )

    @scanner(messages="all")
    def noop() -> Scanner[Transcript]:
        async def _scan(transcript: Transcript) -> Result:
            return Result(value=True)

        return _scan

    @scanner(messages="all")
    def other() -> Scanner[Transcript]:
        async def _scan(transcript: Transcript) -> Result:
            return Result(value=True)

        return _scan

    # Reusing a ScanJob across dry_run calls does not duplicate scout.yaml's worklist
    job = ScanJob(scanners=[noop(), other()])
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
    expected_merged = [
        Worklist(scanner="noop", transcripts=["proj_t1"]),
        Worklist(scanner="other", transcripts=["proj_t2"]),
    ]
    assert first.spec.worklist == expected_merged
    assert second.spec.worklist == expected_merged

    # Explicit worklist= overrides scout.yaml's worklist, matching CLI --worklist
    override = scan(
        ScanJob(scanners=[noop(), other()]),
        worklist=[Worklist(scanner="noop", transcripts=["api_t1"])],
        scans=str(tmp_path / "s3"),
        model="mockllm/model",
        dry_run=True,
        display="none",
    )
    assert override.spec.worklist == [Worklist(scanner="noop", transcripts=["api_t1"])]


def test_api_scan_reused_job_across_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reusing a caller-owned `ScanJob` across two projects merges each project cleanly."""

    @scanner(messages="all")
    def base_scanner() -> Scanner[Transcript]:
        async def _scan(transcript: Transcript) -> Result:
            return Result(value=True)

        return _scan

    scanner_a = tmp_path / "scanner_a.py"
    scanner_a.write_text(
        "from inspect_scout import Result, Scanner, Transcript, scanner\n"
        "@scanner(messages='all')\n"
        "def proj_a_scanner() -> Scanner[Transcript]:\n"
        "    async def _scan(t: Transcript) -> Result:\n"
        "        return Result(value=True)\n"
        "    return _scan\n"
    )
    scanner_b = tmp_path / "scanner_b.py"
    scanner_b.write_text(
        "from inspect_scout import Result, Scanner, Transcript, scanner\n"
        "@scanner(messages='all')\n"
        "def proj_b_scanner() -> Scanner[Transcript]:\n"
        "    async def _scan(t: Transcript) -> Result:\n"
        "        return Result(value=True)\n"
        "    return _scan\n"
    )

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    job = ScanJob(scanners=[base_scanner()])

    _setup_project_dir(
        proj_a,
        monkeypatch,
        f"transcripts: {LOGS_DIR}\n"
        "tags: [tag_a]\n"
        "worklist:\n"
        "  - scanner: base_scanner\n"
        "    transcripts: [a_1]\n"
        "scanners:\n"
        f"  - file: {scanner_a}\n"
        "    name: proj_a_scanner\n",
    )
    status_a = scan(
        job,
        scans=str(proj_a / "scans"),
        model="mockllm/model",
        dry_run=True,
        display="none",
    )
    assert status_a.spec.worklist == [
        Worklist(scanner="base_scanner", transcripts=["a_1"])
    ]
    assert set(status_a.spec.scanners) == {"base_scanner", "proj_a_scanner"}
    assert status_a.spec.tags == ["tag_a"]

    _setup_project_dir(
        proj_b,
        monkeypatch,
        f"transcripts: {LOGS_DIR}\n"
        "tags: [tag_b]\n"
        "worklist:\n"
        "  - scanner: base_scanner\n"
        "    transcripts: [b_1]\n"
        "scanners:\n"
        f"  - file: {scanner_b}\n"
        "    name: proj_b_scanner\n",
    )
    status_b = scan(
        job,
        scans=str(proj_b / "scans"),
        model="mockllm/model",
        dry_run=True,
        display="none",
    )
    assert status_b.spec.worklist == [
        Worklist(scanner="base_scanner", transcripts=["b_1"])
    ]
    assert set(status_b.spec.scanners) == {"base_scanner", "proj_b_scanner"}
    assert status_b.spec.tags == ["tag_b"]

    # Caller-owned job was not mutated by either scan.
    assert job.worklist is None
    assert set(job.scanners) == {"base_scanner"}
    assert job.tags is None
    assert job.transcripts is None


def test_api_scan_reused_job_after_missing_transcripts_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed `scan(job)` before transcripts are configured does not block a retry."""

    @scanner(messages="all")
    def noop() -> Scanner[Transcript]:
        async def _scan(transcript: Transcript) -> Result:
            return Result(value=True)

        return _scan

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    monkeypatch.delenv("INSPECT_LOG_DIR", raising=False)
    job = ScanJob(scanners=[noop()])

    with pytest.raises(ValueError, match="No 'transcripts' specified for scan"):
        scan(
            job,
            scans=str(tmp_path / "s1"),
            model="mockllm/model",
            dry_run=True,
            display="none",
        )

    (tmp_path / "scout.yaml").write_text(f"transcripts: {LOGS_DIR}\n")
    status = scan(
        job,
        scans=str(tmp_path / "s2"),
        model="mockllm/model",
        dry_run=True,
        display="none",
    )
    assert status.complete


def test_api_scan_preserves_registered_scanjob_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copying a `@scanjob`-decorated job for a scan preserves its registry metadata."""

    @scanner(messages="all")
    def noop() -> Scanner[Transcript]:
        async def _scan(transcript: Transcript) -> Result:
            return Result(value=True)

        return _scan

    @scanjob
    def custom_job(tag: str = "v1") -> ScanJob:
        return ScanJob(scanners=[noop()], tags=[tag])

    _setup_project_dir(tmp_path, monkeypatch, f"transcripts: {LOGS_DIR}\n")
    status = scan(
        custom_job(tag="v2"),
        scans=str(tmp_path / "s1"),
        model="mockllm/model",
        dry_run=True,
        display="none",
    )
    assert status.spec.scan_name == "custom_job"
    assert status.spec.scan_args == {"tag": "v2"}
    assert status.spec.scan_file is not None
    assert status.spec.tags == ["v2"]


def test_api_scan_reused_job_does_not_mutate_generate_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reusing a `ScanJob` with `generate_config` does not leak `max_connections` across calls."""

    @scanner(messages="all")
    def noop() -> Scanner[Transcript]:
        async def _scan(transcript: Transcript) -> Result:
            return Result(value=True)

        return _scan

    _setup_project_dir(tmp_path, monkeypatch, f"transcripts: {LOGS_DIR}\n")
    job = ScanJob(scanners=[noop()], generate_config=GenerateConfig(temperature=0.2))

    first = scan(
        job,
        scans=str(tmp_path / "s1"),
        model="mockllm/model",
        max_transcripts=5,
        dry_run=True,
        display="none",
    )
    second = scan(
        job,
        scans=str(tmp_path / "s2"),
        model="mockllm/model",
        max_transcripts=10,
        dry_run=True,
        display="none",
    )
    assert first.spec.generate_config is not None
    assert second.spec.generate_config is not None
    assert first.spec.generate_config.max_connections == 5
    assert second.spec.generate_config.max_connections == 10
    assert job.generate_config is not None
    assert job.generate_config.max_connections is None


def test_api_scan_accepts_model_args_file_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copying a `ScanJob` tolerates a JSON/YAML file path in `model_args`."""

    @scanner(messages="all")
    def noop() -> Scanner[Transcript]:
        async def _scan(transcript: Transcript) -> Result:
            return Result(value=True)

        return _scan

    _setup_project_dir(tmp_path, monkeypatch, f"transcripts: {LOGS_DIR}\n")
    args_file = tmp_path / "model_args.yaml"
    args_file.write_text("custom_arg: value\n")
    model_args_path: Any = str(args_file)
    job = ScanJob(scanners=[noop()], model_args=model_args_path)

    status = scan(
        job,
        scans=str(tmp_path / "s1"),
        model="mockllm/model",
        dry_run=True,
        display="none",
    )
    assert status.complete
    assert status.spec.model is not None
    assert status.spec.model.args == {"custom_arg": "value"}


@pytest.mark.parametrize("source", ["flag", "env"])
def test_cli_shuffle_zero_means_no_shuffle(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the command line 0 is the same as `false`, not a seed."""
    _setup_project_dir(tmp_path, monkeypatch, f"transcripts: {LOGS_DIR}\n")
    args = [str(BROKEN_SCANNER)]
    if source == "flag":
        args.extend(["--shuffle", "0"])
    else:
        monkeypatch.setenv("SCOUT_SCAN_SHUFFLE", "0")

    status = _run_cli_dry_run(args, tmp_path, monkeypatch)
    assert status.spec.options.shuffle is None
