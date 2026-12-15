"""Tests for ScanJob.from_config."""

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner
from inspect_ai.model import Model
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
