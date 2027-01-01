"""Tests for ScanJob.from_config."""

import hashlib
import json
import os
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner, Result
from inspect_ai.model import Model, ModelRoles
from inspect_scout import scan
from inspect_scout._cli.main import scout
from inspect_scout._scanjob import ScanJob, scanjob_from_config_file
from inspect_scout._scanjob_config import ScanJobConfig
from inspect_scout._scanresults import scan_results_df
from inspect_scout._scanspec import Worklist

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"

ROLE_SCANNER = """\
from inspect_ai.model import get_model
from inspect_scout import Result, Scanner, Transcript, scanner


@scanner(messages="all")
def role_model() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        model = get_model(role="grader")
        return Result(
            value=f"{model} {model.config.temperature} {model.api.base_url}"
        )

    return scan
"""


MODEL_ROLES_YAML = """\
model_roles:
  grader:
    model: mockllm/grader
    base_url: https://example.invalid/v1
    config:
      temperature: 0.3
      extra_headers:
        X-Api-Key: header-value
    args:
      flavor: plain
  critic: mockllm/critic
"""


def test_from_config_with_none_transcripts() -> None:
    """ScanJob.from_config should handle None transcripts without UnboundLocalError."""
    config = ScanJobConfig(
        scanners={},
        transcripts=None,
    )
    job = ScanJob.from_config(config)
    assert job.transcripts is None


def test_from_config_file_with_worklist(tmp_path: Path) -> None:
    config = tmp_path / "job.yaml"
    config.write_text(
        "scanners: {}\nworklist:\n  - scanner: my_scanner\n    transcripts: [t1, t2]\n"
    )
    job = scanjob_from_config_file(config)
    assert job.worklist == [Worklist(scanner="my_scanner", transcripts=["t1", "t2"])]


def test_from_config_file_with_model_config_role(tmp_path: Path) -> None:
    config = tmp_path / "job.yaml"
    config.write_text("scanners: {}\n" + MODEL_ROLES_YAML)
    job = scanjob_from_config_file(config)

    assert job.model_roles is not None
    grader = job.model_roles["grader"]
    assert isinstance(grader, Model)
    assert str(grader) == "mockllm/grader"
    assert grader.role == "grader"
    assert grader.api.base_url == "https://example.invalid/v1"
    assert grader.config.temperature == 0.3
    assert grader.config.extra_headers == {"X-Api-Key": "header-value"}
    assert grader.model_args == {"flavor": "plain"}

    critic = job.model_roles["critic"]
    assert isinstance(critic, Model)
    assert str(critic) == "mockllm/critic"
    assert critic.role == "critic"


def test_scan_job_file_with_model_config_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    (tmp_path / "scanner.py").write_text(ROLE_SCANNER)
    (tmp_path / "job.yaml").write_text(
        "scanners:\n  - name: role_model\n    file: scanner.py\n"
        f"transcripts: {LOGS_DIR}\n" + MODEL_ROLES_YAML
    )

    result = CliRunner().invoke(
        scout,
        [
            "scan",
            "job.yaml",
            "--scans",
            str(tmp_path / "scans"),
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
    (scan_dir,) = (tmp_path / "scans").iterdir()
    values = scan_results_df(str(scan_dir)).scanners["role_model"]["value"].tolist()
    assert values == ["mockllm/grader 0.3 https://example.invalid/v1"]

    scan_json = (scan_dir / "_scan.json").read_text()
    assert "header-value" not in scan_json
    grader = json.loads(scan_json)["model_roles"]["grader"]
    assert grader["model"] == "mockllm/grader"
    assert grader["config"]["extra_headers"] == {"X-Api-Key": "<redacted>"}


CREDENTIALS_SCANNER = """\
import hashlib
import os

from inspect_ai.model import get_model
from inspect_scout import Result, Scanner, Transcript, scanner


def _digest(value: object) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:12]


@scanner(messages="all")
def role_credentials() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        model = get_model(role="grader")
        region = model.model_args.get("aws_region")
        return Result(
            value=f"{model} key={_digest(model.api.api_key)} region={_digest(region)}"
            f" pid={os.getpid()}"
        )

    return scan
"""

JOB_CREDENTIALS = ("job-key", "job-region")
MULTI_PROCESS = pytest.mark.skipif(
    os.name == "nt", reason="scans run in one process on Windows"
)


def _digest(value: object) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:12]


def _role_values(scan_dir: str, in_workers: bool) -> list[str]:
    """Scanner values without their pid, after checking where the scanner ran."""
    values = scan_results_df(scan_dir).scanners["role_credentials"]["value"].tolist()
    reported, pids = zip(*(value.rsplit(" pid=", 1) for value in values), strict=True)
    ran_here = [int(pid) == os.getpid() for pid in pids]
    assert not any(ran_here) if in_workers else all(ran_here)
    return list(reported)


def _assert_no_job_credentials(scans: Path) -> None:
    files = [file for file in scans.rglob("*") if file.is_file()]
    assert any(file.name == "_scan.json" for file in files)
    assert any(file.suffix == ".parquet" for file in files)
    for file in files:
        contents = file.read_bytes().decode(errors="replace")
        if file.suffix == ".parquet":
            # parquet pages are compressed, so read the decoded rows too
            table = pq.read_table(file)
            contents += f"{table.to_pylist()} {table.schema.metadata}"
        for credential in JOB_CREDENTIALS:
            assert credential not in contents, file.name


def _write_credentials_job(tmp_path: Path, model: str, role_args: str) -> None:
    (tmp_path / "scanner.py").write_text(CREDENTIALS_SCANNER)
    (tmp_path / "job.yaml").write_text(
        "scanners:\n  - name: role_credentials\n    file: scanner.py\n"
        f"transcripts: {LOGS_DIR}\n"
        f"model_roles:\n  grader:\n    model: {model}\n"
        f"    args:\n      {role_args}\n"
    )


def _scan_credentials_job(*options: str) -> Result:
    return CliRunner().invoke(
        scout,
        ["scan", "job.yaml", "--scans", "scans", "--display", "none", *options],
        catch_exceptions=False,
    )


@pytest.mark.parametrize("max_processes", [1, pytest.param(2, marks=MULTI_PROCESS)])
@pytest.mark.parametrize(
    "model, role_args, key, region",
    [
        pytest.param(
            "openai/gpt-4o-mini", "api_key: job-key", "job-key", None, id="api-key"
        ),
        pytest.param(
            "mockllm/model", "aws_region: job-region", None, "job-region", id="aws"
        ),
    ],
)
def test_scan_job_file_role_credentials_reach_the_scanner(
    model: str,
    role_args: str,
    key: str | None,
    region: str | None,
    max_processes: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    _write_credentials_job(tmp_path, model, role_args)

    result = _scan_credentials_job(
        "--limit", "2", "--max-processes", str(max_processes)
    )

    assert result.exit_code == 0, result.output
    for credential in JOB_CREDENTIALS:
        assert credential not in result.output
    (scan_dir,) = (tmp_path / "scans").iterdir()
    values = _role_values(str(scan_dir), in_workers=max_processes > 1)
    assert values == [f"{model} key={_digest(key)} region={_digest(region)}"] * 2
    _assert_no_job_credentials(tmp_path / "scans")


@MULTI_PROCESS
def test_model_role_option_replaces_a_job_role_with_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    _write_credentials_job(tmp_path, "openai/gpt-4o-mini", "api_key: job-key")

    result = _scan_credentials_job(
        "--limit", "2", "--max-processes", "2", "--model-role", "grader=mockllm/other"
    )

    assert result.exit_code == 0, result.output
    (scan_dir,) = (tmp_path / "scans").iterdir()
    values = _role_values(str(scan_dir), in_workers=True)
    assert values == [f"mockllm/other key={_digest(None)} region={_digest(None)}"] * 2
    _assert_no_job_credentials(tmp_path / "scans")


@MULTI_PROCESS
@pytest.mark.parametrize("form", ["job", "list", "tuple"])
def test_parallel_scan_after_preview_uses_the_job_key(
    form: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    _write_credentials_job(tmp_path, "openai/gpt-4o-mini", "api_key: job-key")
    job = scanjob_from_config_file(tmp_path / "job.yaml")
    expected = f"openai/gpt-4o-mini key={_digest('job-key')} region={_digest(None)}"
    preview = scan(job, scans="preview", limit=1, display="none")
    assert preview.complete
    assert _role_values(preview.location, in_workers=False) == [expected]
    _assert_no_job_credentials(tmp_path / "preview")

    assert job.model_roles is not None
    grader = job.model_roles["grader"]
    assert isinstance(grader, Model)
    assert grader.api.api_key == "job-key"
    roles: ModelRoles | None = None
    if form == "list":
        roles = {"grader": [grader]}
    elif form == "tuple":
        roles = {"grader": (grader,)}

    status = scan(
        job,
        scans="parallel",
        limit=4,
        max_processes=2,
        model_roles=roles,
        display="none",
    )

    assert status.complete
    values = _role_values(status.location, in_workers=True)
    assert values == [expected] * 4
    _assert_no_job_credentials(tmp_path / "parallel")
