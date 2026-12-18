"""Tests for ScanJob.from_config."""

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from inspect_ai import Task, eval_async
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.dataset import Sample
from inspect_ai.model import Model, ModelConfig, ModelOutput, ModelRoles, get_model
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_scout import scan
from inspect_scout._cli.main import scout
from inspect_scout._scan import _check_model_role_args_reach_workers, scan_async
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


MARKER_SCANNER = """\
from pathlib import Path

from inspect_ai.model import get_model
from inspect_scout import Result, Scanner, Transcript, scanner


@scanner(messages="all")
def marker() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        Path("scanned").touch()
        return Result(value=str(get_model(role="grader")))

    return scan
"""


@pytest.mark.skipif(os.name == "nt", reason="scans run in one process on Windows")
@pytest.mark.parametrize(
    "model, role_args, named",
    [
        pytest.param("openai/gpt-4o-mini", "api_key: job-key", "api_key", id="api-key"),
        pytest.param("mockllm/model", "aws_region: job-region", "aws_region", id="aws"),
    ],
)
def test_multi_process_scan_refuses_role_args_workers_would_lose(
    model: str,
    role_args: str,
    named: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    (tmp_path / "scanner.py").write_text(MARKER_SCANNER)
    (tmp_path / "job.yaml").write_text(
        "scanners:\n  - name: marker\n    file: scanner.py\n"
        f"transcripts: {LOGS_DIR}\n"
        f"model_roles:\n  grader:\n    model: {model}\n"
        f"    args:\n      {role_args}\n"
    )
    job = scanjob_from_config_file(tmp_path / "job.yaml")
    assert job.model_roles is not None
    grader = job.model_roles["grader"]
    assert isinstance(grader, Model)
    if named == "api_key":
        assert grader.api.api_key == "job-key"

    def scan(*options: str) -> Result:
        return CliRunner().invoke(
            scout,
            ["scan", "job.yaml", "--scans", "scans", "--display", "none", *options],
        )

    dry_run = scan("--limit", "2", "--max-processes", "2", "--dry-run")
    assert dry_run.exit_code == 0, dry_run.output
    assert not (tmp_path / "scanned").exists()
    assert not (tmp_path / "scans").exists()

    refused = scan("--limit", "2", "--max-processes", "2")
    message = f"{refused.output}{refused.exception}"
    assert refused.exit_code != 0
    assert "Model role 'grader'" in message and named in message
    assert "--max-processes 1" in message
    assert "job-" not in message
    assert not (tmp_path / "scanned").exists()
    assert not (tmp_path / "scans").exists()

    replaced = scan(
        "--limit", "2", "--max-processes", "2", "--model-role", "grader=mockllm/other"
    )
    assert replaced.exit_code == 0, replaced.output

    (scan_dir,) = (tmp_path / "scans").iterdir()
    values = scan_results_df(str(scan_dir)).scanners["marker"]["value"].tolist()
    assert values == ["mockllm/other", "mockllm/other"]

    one_process = scan("--limit", "2", "--max-processes", "1")
    assert one_process.exit_code == 0, one_process.output
    for file in (tmp_path / "scans").rglob("*"):
        if file.is_file():
            assert b"job-" not in file.read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="scans run in one process on Windows")
@pytest.mark.parametrize("form", ["job", "list", "tuple"])
def test_parallel_scan_after_preview_rejects_job_key(
    form: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    (tmp_path / "scanner.py").write_text(MARKER_SCANNER)
    (tmp_path / "job.yaml").write_text(
        "scanners:\n  - name: marker\n    file: scanner.py\n"
        f"transcripts: {LOGS_DIR}\n"
        "model_roles:\n  grader:\n    model: openai/gpt-4o-mini\n"
        "    args:\n      api_key: job-key\n"
    )
    job = scanjob_from_config_file(tmp_path / "job.yaml")
    scan(job, scans="preview", limit=1, display="none")
    marker = tmp_path / "scanned"
    marker.unlink()

    assert job.model_roles is not None
    grader = job.model_roles["grader"]
    assert isinstance(grader, Model)
    assert grader.api.api_key == "job-key"
    roles: ModelRoles | None = None
    if form == "list":
        roles = {"grader": [grader]}
    elif form == "tuple":
        roles = {"grader": (grader,)}

    with pytest.raises(PrerequisiteError, match="grader.*api_key") as exc:
        scan(
            job,
            scans="parallel",
            limit=4,
            max_processes=2,
            model_roles=roles,
            display="none",
        )
    assert "job-key" not in str(exc.value)
    assert not marker.exists()
    assert not (tmp_path / "parallel").exists()


def test_multi_process_scan_checks_the_role_models_in_use() -> None:
    config = ScanJobConfig(
        scanners={},
        model_roles={
            "grader": ModelConfig(model="mockllm/model", args={"api_key": "k"})
        },
    )
    job = ScanJob.from_config(config)
    if os.name == "nt":
        _check_model_role_args_reach_workers(job, job.model_roles)
        return

    _check_model_role_args_reach_workers(job, {})
    _check_model_role_args_reach_workers(job, {"grader": "mockllm/other"})
    with pytest.raises(PrerequisiteError, match="grader.*api_key"):
        _check_model_role_args_reach_workers(job, job.model_roles)

    assert job.model_roles is not None
    grader = job.model_roles["grader"]
    assert isinstance(grader, Model)
    replacement = get_model("mockllm/model", memoize=False)
    with pytest.raises(PrerequisiteError, match="judge.*api_key"):
        _check_model_role_args_reach_workers(job, {"judge": (replacement, grader)})

    job._model_roles = {"grader": replacement}
    _check_model_role_args_reach_workers(job, job.model_roles)

    built = get_model("mockllm/model", memoize=False, aws_region="r")
    with pytest.raises(PrerequisiteError, match="judge.*aws_region"):
        _check_model_role_args_reach_workers(job, {"judge": built})

    job._max_processes = 1
    _check_model_role_args_reach_workers(job, {"judge": built})


@pytest.mark.skipif(os.name == "nt", reason="scans run in one process on Windows")
@pytest.mark.asyncio
async def test_refused_parallel_scan_keeps_caller_model(tmp_path: Path) -> None:
    def model(name: str) -> Model:
        return get_model(
            f"mockllm/{name}",
            custom_outputs=[ModelOutput.from_content(name, content=name)],
            memoize=False,
        )

    job = ScanJobConfig(
        scanners={},
        transcripts=str(LOGS_DIR),
        model_roles={
            "grader": ModelConfig(model="mockllm/grader", args={"api_key": "job-key"})
        },
    )

    @solver
    def scan_then_generate() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            with pytest.raises(PrerequisiteError, match="grader.*api_key"):
                await scan_async(
                    job,
                    model=model("scan"),
                    max_processes=2,
                    scans=str(tmp_path / "scans"),
                )
            state.output = await get_model().generate("hi")
            return state

        return solve

    (log,) = await eval_async(
        Task(dataset=[Sample(input="hi")], solver=scan_then_generate()),
        model=model("caller"),
        log_dir=str(tmp_path / "logs"),
    )
    assert log.samples
    assert log.samples[0].output.completion == "caller"
