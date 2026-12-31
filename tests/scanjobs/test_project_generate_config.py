"""Tests that project generate_config merges as defaults under ScanJob generate_config (#758)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import NamedTuple

import pytest
from click.testing import CliRunner
from inspect_ai.model import GenerateConfig, get_model
from inspect_scout import (
    Result,
    ScanJob,
    ScanJobConfig,
    Scanner,
    Transcript,
    scan,
    scan_status,
    scanner,
    transcripts_from,
)
from inspect_scout._cli.main import scout
from inspect_scout._scanspec import ScannerSpec

from tests.helpers import temp_active_scans_store

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"
BROKEN_SCANNER = Path(__file__).resolve().parent.parent / "cli" / "broken_scanner.py"


@scanner(name="noop_proj_cfg", messages="all")
def noop_proj_cfg() -> Scanner[Transcript]:
    async def _scan(transcript: Transcript) -> Result:
        return Result(value=True)

    return _scan


def _isolate_project_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    monkeypatch.delenv("INSPECT_LOG_DIR", raising=False)
    monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", str(tmp_path / "buffer"))


class GenerateConfigMergeCase(NamedTuple):
    name: str
    project_yaml: str
    job_model: str | None
    job_config: GenerateConfig | None
    call_model: str | None
    call_config: GenerateConfig | None
    expected_max_connections: int
    expected_temperature: float | None
    expected_top_p: float | None


MERGE_CASES = [
    GenerateConfigMergeCase(
        name="project-model-only-keeps-job-config",
        project_yaml="model: mockllm/project-model\n",
        job_model=None,
        job_config=GenerateConfig(max_connections=7),
        call_model="mockllm/caller-model",
        call_config=None,
        expected_max_connections=7,
        expected_temperature=None,
        expected_top_p=None,
    ),
    GenerateConfigMergeCase(
        name="project-defaults-merge-under-job-config",
        project_yaml=(
            "model: mockllm/model\n"
            "generate_config:\n"
            "  max_connections: 5\n"
            "  temperature: 0.9\n"
            "  top_p: 0.8\n"
        ),
        job_model=None,
        job_config=GenerateConfig(max_connections=7),
        call_model="mockllm/model",
        call_config=None,
        expected_max_connections=7,
        expected_temperature=0.9,
        expected_top_p=0.8,
    ),
    GenerateConfigMergeCase(
        name="project-model-used-with-job-config-precedence",
        project_yaml=(
            "model: mockllm/project-model\n"
            "generate_config:\n"
            "  max_connections: 5\n"
            "  temperature: 0.9\n"
        ),
        job_model=None,
        job_config=GenerateConfig(max_connections=7),
        call_model=None,
        call_config=None,
        expected_max_connections=7,
        expected_temperature=0.9,
        expected_top_p=None,
    ),
    GenerateConfigMergeCase(
        name="call-config-overrides-specified-fields-over-job-and-project",
        project_yaml=(
            "model: mockllm/model\n"
            "generate_config:\n"
            "  max_connections: 5\n"
            "  temperature: 0.9\n"
            "  top_p: 0.8\n"
        ),
        job_model=None,
        job_config=GenerateConfig(max_connections=7, temperature=0.2),
        call_model="mockllm/model",
        call_config=GenerateConfig(temperature=0.5),
        expected_max_connections=7,
        expected_temperature=0.5,
        expected_top_p=0.8,
    ),
    GenerateConfigMergeCase(
        name="job-without-config-inherits-project-config",
        project_yaml=(
            "model: mockllm/project-model\n"
            "generate_config:\n"
            "  max_connections: 5\n"
            "  temperature: 0.9\n"
        ),
        job_model=None,
        job_config=None,
        call_model=None,
        call_config=None,
        expected_max_connections=5,
        expected_temperature=0.9,
        expected_top_p=None,
    ),
    GenerateConfigMergeCase(
        name="job-with-model-ignores-project-generate-config",
        project_yaml=(
            "model: mockllm/project-model\n"
            "generate_config:\n"
            "  max_connections: 5\n"
            "  temperature: 0.9\n"
        ),
        job_model="mockllm/job-model",
        job_config=GenerateConfig(max_connections=7),
        call_model=None,
        call_config=None,
        expected_max_connections=7,
        expected_temperature=None,
        expected_top_p=None,
    ),
]


@pytest.mark.parametrize("case", MERGE_CASES, ids=[c.name for c in MERGE_CASES])
def test_project_generate_config_merges_under_job_config(
    case: GenerateConfigMergeCase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project generate_config acts as defaults under ScanJob generate_config."""
    _isolate_project_env(tmp_path, monkeypatch)
    (tmp_path / "scout.yaml").write_text(case.project_yaml)

    job = ScanJob(
        scanners=[noop_proj_cfg()],
        model=case.job_model,
        generate_config=case.job_config,
    )
    status = scan(
        scanners=job,
        transcripts=transcripts_from(LOGS_DIR),
        scans=str(tmp_path / "scans"),
        model=case.call_model,
        model_config=case.call_config,
        max_processes=1,
        limit=1,
        dry_run=True,
        display="none",
    )

    assert status.complete
    assert status.spec.model is not None
    assert status.spec.generate_config is not None
    assert status.spec.model.config.max_connections == case.expected_max_connections
    assert status.spec.model.config.temperature == case.expected_temperature
    assert status.spec.model.config.top_p == case.expected_top_p
    assert status.spec.generate_config.max_connections == case.expected_max_connections
    assert status.spec.generate_config.temperature == case.expected_temperature
    assert status.spec.generate_config.top_p == case.expected_top_p


@pytest.mark.parametrize(
    "model, job_overrides, expected_source, expected_temperature",
    [
        pytest.param("mockllm/other", False, None, None, id="different-model"),
        pytest.param("mockllm/project", False, "project", 0.9, id="same-model"),
        pytest.param("mockllm/other", True, "job", None, id="different-model-job-args"),
        pytest.param(None, True, "job", 0.9, id="inherited-model-job-args"),
    ],
)
def test_project_model_defaults(
    model: str | None,
    job_overrides: bool,
    expected_source: str | None,
    expected_temperature: float | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_project_env(tmp_path, monkeypatch)
    (tmp_path / "scout.yaml").write_text(
        "model: mockllm/project\n"
        "model_base_url: https://project.invalid/v1\n"
        "model_args: {region: project}\n"
        "generate_config: {temperature: 0.9}\n"
    )
    job = ScanJob(
        scanners=[noop_proj_cfg()],
        model_base_url="https://job.invalid/v1" if job_overrides else None,
        model_args={"region": "job"} if job_overrides else None,
        generate_config=GenerateConfig(max_connections=7),
    )
    spec = scan(
        job,
        transcripts=transcripts_from(LOGS_DIR),
        model=model,
        dry_run=True,
        display="none",
    ).spec

    assert spec.model is not None
    assert spec.model.model == (model or "mockllm/project")
    assert spec.model.base_url == (
        f"https://{expected_source}.invalid/v1" if expected_source else None
    )
    assert spec.model.args == ({"region": expected_source} if expected_source else {})
    assert spec.generate_config is not None
    assert spec.generate_config.temperature == expected_temperature
    assert spec.generate_config.max_connections == 7


def test_cli_scan_merges_project_generate_config_under_scanjob_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`scout scan scan.yaml` persists merged project + job generate_config."""
    _isolate_project_env(tmp_path, monkeypatch)
    monkeypatch.setenv("SCOUT_SCAN_MODEL", "mockllm/from-env")
    (tmp_path / "scout.yaml").write_text(
        f"transcripts: {LOGS_DIR}\n"
        "model: mockllm/model\n"
        "generate_config:\n"
        "  max_connections: 5\n"
        "  temperature: 0.9\n"
    )
    scan_yaml = tmp_path / "scan.yaml"
    scan_yaml.write_text(
        "scanners:\n"
        f"  - file: {BROKEN_SCANNER}\n"
        "    name: always_fails\n"
        "generate_config:\n"
        "  max_connections: 7\n"
    )

    scans_dir = tmp_path / "scans"
    with temp_active_scans_store():
        result = CliRunner().invoke(
            scout,
            [
                "scan",
                str(scan_yaml),
                "--scans",
                str(scans_dir),
                "--limit",
                "1",
                "--max-processes",
                "1",
                "--display",
                "none",
            ],
            catch_exceptions=False,
        )
    assert result.exit_code == 0, result.output

    scan_dirs = [p for p in scans_dir.iterdir() if p.is_dir()]
    assert len(scan_dirs) == 1
    persisted = scan_status(str(scan_dirs[0]))
    assert persisted.spec.model is not None
    assert persisted.spec.model.model == "mockllm/model"
    assert persisted.spec.generate_config is not None
    assert persisted.spec.model.config.max_connections == 7
    assert persisted.spec.model.config.temperature == 0.9
    assert persisted.spec.generate_config.max_connections == 7
    assert persisted.spec.generate_config.temperature == 0.9


def test_reusing_scanjob_config_does_not_leak_derived_max_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deriving max_connections does not mutate caller or memoized model configs."""
    _isolate_project_env(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    (tmp_path / "scout.yaml").write_text("model: openai/gpt-4o\n")

    job_config = ScanJobConfig(
        scanners=[ScannerSpec(file=str(BROKEN_SCANNER), name="always_fails")],
        generate_config=GenerateConfig(temperature=0.1),
    )

    first = scan(
        scanners=job_config,
        transcripts=transcripts_from(LOGS_DIR),
        scans=str(tmp_path / "scans"),
        max_transcripts=5,
        max_processes=1,
        limit=1,
        dry_run=True,
        display="none",
    )
    second = scan(
        scanners=job_config,
        transcripts=transcripts_from(LOGS_DIR),
        scans=str(tmp_path / "scans"),
        max_transcripts=10,
        max_processes=1,
        limit=1,
        dry_run=True,
        display="none",
    )

    assert first.spec.generate_config is not None
    assert second.spec.generate_config is not None
    assert first.spec.generate_config.max_connections == 5
    assert second.spec.generate_config.max_connections == 10
    assert first.spec.generate_config.temperature == 0.1
    assert second.spec.generate_config.temperature == 0.1
    assert job_config.generate_config is not None
    assert job_config.generate_config.max_connections is None
    cached_model = get_model("openai/gpt-4o", config=GenerateConfig(temperature=0.1))
    assert cached_model.config.max_connections is None
