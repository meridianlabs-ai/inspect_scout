"""Model roles from a project's scout.yaml reach the scan."""

import os
from pathlib import Path

import pytest
from click.testing import CliRunner
from inspect_scout._cli.main import scout
from inspect_scout._scanresults import scan_results_df

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"

ROLE_SCANNER = """\
from inspect_ai.model import get_model
from inspect_scout import Result, Scanner, Transcript, scanner


@scanner(messages="all")
def role_model() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        return Result(value=str(get_model(role="grader")))

    return scan
"""

PROJECT_ROLE = "model_roles:\n  grader: mockllm/project\n"


@pytest.mark.parametrize(
    ("project", "job", "args", "expected"),
    [
        pytest.param(PROJECT_ROLE, "", [], "mockllm/project", id="project"),
        pytest.param(
            "model_roles:\n  grader:\n    model: mockllm/project-config\n",
            "",
            [],
            "mockllm/project-config",
            id="project-model-config",
        ),
        pytest.param(
            PROJECT_ROLE,
            "model_roles:\n  grader: mockllm/job\n",
            [],
            "mockllm/job",
            id="job-wins",
        ),
        pytest.param(
            PROJECT_ROLE,
            "",
            ["--model-role", "grader=mockllm/cli"],
            "mockllm/cli",
            id="cli-wins",
        ),
    ],
)
def test_project_model_roles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project: str,
    job: str,
    args: list[str],
    expected: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    (tmp_path / "scout.yaml").write_text("model: mockllm/default\n" + project)
    (tmp_path / "scanner.py").write_text(ROLE_SCANNER)
    (tmp_path / "job.yaml").write_text(
        "scanners:\n  - name: role_model\n    file: scanner.py\n" + job
    )

    result = CliRunner().invoke(
        scout,
        [
            "scan",
            "job.yaml",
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
            *args,
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    (scan_dir,) = (tmp_path / "scans").iterdir()
    values = scan_results_df(str(scan_dir)).scanners["role_model"]["value"].tolist()
    assert values == [expected]
