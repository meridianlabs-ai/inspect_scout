"""Model roles from a project's scout.yaml reach the scan."""

import asyncio
import json
import os
import threading
from pathlib import Path
from typing import Any

import inspect_scout._cli.scan
import inspect_scout._scan
import pytest
from click.testing import CliRunner
from inspect_ai import Task, eval_async
from inspect_ai.dataset import Sample
from inspect_ai.model import ModelUsage, get_model
from inspect_ai.model._model import (
    init_role_usage,
    init_sample_role_usage,
    role_usage,
    sample_role_usage,
)
from inspect_scout import (
    Result,
    Scanner,
    Transcript,
    scan,
    scanner,
    transcripts_from,
)
from inspect_scout._cli.main import scout
from inspect_scout._project import ProjectConfig
from inspect_scout._scan import scan_async, scan_resume_async
from inspect_scout._scanjob import ScanJob, merge_project_into_scanjob
from inspect_scout._scanresults import scan_results_df

from tests.helpers import temp_active_scans_store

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
UNAVAILABLE_ROLE = "model_roles:\n  grader: uninstalled/grader\n"
UNAVAILABLE_ENV_ROLE = {"SCOUT_SCAN_MODEL_ROLE": 'grader={"model":"uninstalled/env"}'}


@scanner(messages="all")
def role_model() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        return Result(value=str(get_model(role="grader")))

    return scan


@scanner(messages="all")
def role_credentials() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        grader = get_model(role="grader")
        return Result(
            value=" ".join(
                [
                    str(grader.api.api_key),
                    str(grader.model_args.get("aws_region")),
                    str((grader.config.extra_headers or {}).get("X-Api-Key")),
                ]
            )
        )

    return scan


@scanner(messages="all")
def role_model_failing_once(marker: str) -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        if not Path(marker).exists():
            raise RuntimeError("Transient scanner failure")
        return Result(value=str(get_model(role="grader")))

    return scan


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    (tmp_path / "scanner.py").write_text(ROLE_SCANNER)
    return tmp_path


def _role_values(scans: Path) -> list[str]:
    (scan_dir,) = scans.iterdir()
    values = scan_results_df(str(scan_dir)).scanners["role_model"]["value"]
    return list(values)


@pytest.mark.parametrize(
    ("project", "job", "args", "env", "expected"),
    [
        pytest.param(PROJECT_ROLE, "", [], {}, "mockllm/project", id="project"),
        pytest.param(
            "model_roles:\n  grader:\n    model: mockllm/project-config\n",
            "",
            [],
            {},
            "mockllm/project-config",
            id="project-model-config",
        ),
        pytest.param(
            UNAVAILABLE_ROLE,
            "model_roles:\n  grader: mockllm/job\n",
            [],
            UNAVAILABLE_ENV_ROLE,
            "mockllm/job",
            id="job-wins",
        ),
        pytest.param(
            UNAVAILABLE_ROLE,
            "",
            ["--model-role", "grader=mockllm/cli"],
            UNAVAILABLE_ENV_ROLE,
            "mockllm/cli",
            id="cli-wins",
        ),
        pytest.param(
            PROJECT_ROLE,
            "",
            [],
            UNAVAILABLE_ENV_ROLE,
            "mockllm/project",
            id="project-beats-env",
        ),
        pytest.param(
            "",
            "",
            [],
            {"SCOUT_SCAN_MODEL_ROLE": "grader=mockllm/env"},
            "mockllm/env",
            id="env",
        ),
    ],
)
def test_cli_project_model_roles(
    project_dir: Path,
    project: str,
    job: str,
    args: list[str],
    env: dict[str, str],
    expected: str,
) -> None:
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n" + project)
    (project_dir / "job.yaml").write_text(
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
            str(project_dir / "scans"),
            "--limit",
            "1",
            "--max-processes",
            "1",
            "--display",
            "none",
            *args,
        ],
        env=env,
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert _role_values(project_dir / "scans") == [expected]


@pytest.mark.parametrize(
    ("project", "kwargs", "expected"),
    [
        pytest.param(
            UNAVAILABLE_ROLE,
            {"model_roles": {"grader": "mockllm/override"}},
            "mockllm/override",
            id="override",
        ),
        pytest.param(
            UNAVAILABLE_ROLE, {"model_roles": {}}, "mockllm/default", id="empty"
        ),
        pytest.param(PROJECT_ROLE, {}, "mockllm/project", id="omitted"),
    ],
)
def test_python_project_model_roles(
    project_dir: Path, project: str, kwargs: dict[str, Any], expected: str
) -> None:
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n" + project)

    scan(
        [role_model()],
        transcripts=transcripts_from(LOGS_DIR),
        scans=str(project_dir / "scans"),
        limit=1,
        max_processes=1,
        display="none",
        **kwargs,
    )

    assert _role_values(project_dir / "scans") == [expected]


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "scan"])
def test_reused_job_reads_project_roles_again(project_dir: Path, dry_run: bool) -> None:
    job = ScanJob(scanners=[role_model()])

    def run(project: str, scans: str, **kwargs: Any) -> None:
        (project_dir / "scout.yaml").write_text("model: mockllm/default\n" + project)
        scan(
            job,
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(project_dir / scans),
            limit=1,
            max_processes=1,
            display="none",
            **kwargs,
        )

    run("model_roles:\n  grader: mockllm/first\n", "first", dry_run=dry_run)
    run("model_roles:\n  grader: mockllm/second\n", "second")
    run(
        PROJECT_ROLE,
        "override",
        model_roles={"grader": "mockllm/override"},
        dry_run=dry_run,
    )
    run(PROJECT_ROLE, "project")
    run("", "none")

    assert _role_values(project_dir / "second") == ["mockllm/second"]
    assert _role_values(project_dir / "project") == ["mockllm/project"]
    assert _role_values(project_dir / "none") == ["mockllm/default"]


def test_merge_loads_no_role_provider() -> None:
    merge_project_into_scanjob(
        ProjectConfig(model_roles={"grader": "uninstalled/grader"}),
        ScanJob(scanners=[role_model()]),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "scan"])
async def test_caller_role_context_restored(project_dir: Path, dry_run: bool) -> None:
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n" + PROJECT_ROLE)

    await scan_async(
        ScanJob(scanners=[role_model()]),
        transcripts=transcripts_from(LOGS_DIR),
        scans=str(project_dir / "scans"),
        limit=1,
        max_processes=1,
        dry_run=dry_run,
    )

    grader = get_model(role="grader", default="mockllm/fallback")
    assert str(grader) == "mockllm/fallback"


CREDENTIAL_ROLE = """\
model_roles:
  grader:
    model: mockllm/grader
    config:
      extra_headers:
        X-Api-Key: header-secret
    args:
      api_key: key-secret
      aws_region: region-secret
"""


@pytest.mark.parametrize(
    ("project", "local"),
    [
        pytest.param(CREDENTIAL_ROLE, "tags: [local]\n", id="tags-only-local"),
        pytest.param("", CREDENTIAL_ROLE, id="role-in-local"),
    ],
)
def test_local_project_file_keeps_role_credentials(
    project_dir: Path, project: str, local: str
) -> None:
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n" + project)
    (project_dir / "scout.local.yaml").write_text(local)

    status = scan(
        [role_credentials()],
        transcripts=transcripts_from(LOGS_DIR),
        scans=str(project_dir / "scans"),
        limit=1,
        max_processes=1,
        display="none",
    )

    values = scan_results_df(status.location).scanners["role_credentials"]["value"]
    assert list(values) == ["key-secret region-secret header-secret"]
    scan_json = (Path(status.location) / "_scan.json").read_text()
    assert "secret" not in scan_json


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dry_run_roles", "scan_roles", "expected"),
    [
        pytest.param(None, {}, "mockllm/default", id="empty-override-during-dry-run"),
        pytest.param(
            {"grader": "mockllm/override"},
            None,
            "mockllm/project",
            id="project-during-dry-run-override",
        ),
    ],
)
async def test_overlapping_dry_run_and_scan_keep_own_roles(
    project_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    dry_run_roles: dict[str, str] | None,
    scan_roles: dict[str, str] | None,
    expected: str,
) -> None:
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n" + PROJECT_ROLE)

    # hold the dry run in its preview, and the scan in its scanner, so that the
    # dry run starts first and finishes while the scan is still running
    in_dry_run, release_dry_run = asyncio.Event(), asyncio.Event()
    in_scanner, release_scanner = asyncio.Event(), asyncio.Event()
    scan_dry_run = inspect_scout._scan._scan_dry_run

    async def held_dry_run(scan: Any) -> Any:
        in_dry_run.set()
        await release_dry_run.wait()
        return await scan_dry_run(scan)

    monkeypatch.setattr(inspect_scout._scan, "_scan_dry_run", held_dry_run)

    @scanner(name="role_model", messages="all")
    def held_role_model() -> Scanner[Transcript]:
        async def scan(transcript: Transcript) -> Result:
            grader = str(get_model(role="grader"))
            in_scanner.set()
            await release_scanner.wait()
            return Result(value=grader)

        return scan

    job = ScanJob(scanners=[held_role_model()])

    async def run(scans: str, **kwargs: Any) -> None:
        await scan_async(
            job,
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(project_dir / scans),
            limit=1,
            max_processes=1,
            **kwargs,
        )

    dry_run = asyncio.create_task(run("dry", model_roles=dry_run_roles, dry_run=True))
    await in_dry_run.wait()
    during = asyncio.create_task(run("during", model_roles=scan_roles))
    await in_scanner.wait()
    release_dry_run.set()
    await dry_run
    release_scanner.set()
    await during
    await run("after")

    assert _role_values(project_dir / "during") == [expected]
    assert _role_values(project_dir / "after") == ["mockllm/project"]


@pytest.mark.asyncio
async def test_caller_role_context_restored_after_resume(
    project_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", str(project_dir / "buffer"))
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n" + PROJECT_ROLE)
    marker = project_dir / "recovered"

    with temp_active_scans_store():
        status = await scan_async(
            [role_model_failing_once(str(marker))],
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(project_dir / "scans"),
            limit=1,
            max_processes=1,
        )
        assert not status.complete
        marker.touch()
        resumed = await scan_resume_async(status.location)

    assert resumed.complete
    grader = get_model(role="grader", default="mockllm/fallback")
    assert str(grader) == "mockllm/fallback"


def _saved_roles(status: Any) -> Any:
    scan_json = json.loads((Path(status.location) / "_scan.json").read_text())
    return scan_json.get("model_roles")


def test_empty_role_override_wins_over_job_roles(project_dir: Path) -> None:
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n")
    job = ScanJob(scanners=[role_model()], model_roles={"grader": "mockllm/job"})

    def run(scans: str, **kwargs: Any) -> Any:
        return scan(
            job,
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(project_dir / scans),
            limit=1,
            max_processes=1,
            display="none",
            **kwargs,
        )

    empty = run("empty", model_roles={})
    run("next")

    assert _role_values(project_dir / "empty") == ["mockllm/default"]
    assert not _saved_roles(empty)
    assert _role_values(project_dir / "next") == ["mockllm/job"]


def test_preview_during_scan_keeps_scan_project_roles(
    project_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project_dir / "scout.yaml").write_text(
        "model: mockllm/default\nmodel_roles:\n  grader: mockllm/first\n"
    )
    job = ScanJob(scanners=[role_model()])

    def run(scans: str, **kwargs: Any) -> Any:
        return scan(
            job,
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(project_dir / scans),
            limit=1,
            max_processes=1,
            display="none",
            **kwargs,
        )

    # while the scan resolves its validation, change the project's grader and
    # preview the same job in another thread with its own override
    resolve_validation = inspect_scout._scan._resolve_validation

    def preview_during_validation(validation: Any, scanjob: ScanJob) -> Any:
        (project_dir / "scout.yaml").write_text(
            "model: mockllm/default\nmodel_roles:\n  grader: mockllm/second\n"
        )
        preview = threading.Thread(
            target=run,
            args=("preview",),
            kwargs={"model_roles": {"grader": "mockllm/preview"}, "dry_run": True},
        )
        preview.start()
        preview.join()
        return resolve_validation(validation, scanjob)

    monkeypatch.setattr(
        inspect_scout._scan, "_resolve_validation", preview_during_validation
    )

    status = run("scans", validation={})

    values = scan_results_df(status.location).scanners["role_model"]["value"]
    assert list(values) == ["mockllm/first"]
    assert _saved_roles(status)["grader"]["model"] == "mockllm/first"


def _scan_cli(project_dir: Path, *args: str) -> Any:
    return CliRunner().invoke(
        scout,
        [
            "scan",
            "job.yaml",
            "-T",
            str(LOGS_DIR),
            "--scans",
            str(project_dir / "scans"),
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


def test_cli_model_role_without_assignment_is_usage_error(project_dir: Path) -> None:
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n")
    (project_dir / "job.yaml").write_text(
        "scanners:\n  - name: role_model\n    file: scanner.py\n"
        "model_roles:\n  grader: mockllm/job\n"
    )

    result = _scan_cli(project_dir, "--model-role", "grader")

    assert result.exit_code == 2, result.output
    assert "--model-role" in result.output
    assert not (project_dir / "scans").exists()


@pytest.mark.parametrize(
    ("env", "first_read", "second_read", "expected", "saved_grader"),
    [
        pytest.param(
            {"SCOUT_SCAN_MODEL_ROLE": "grader=mockllm/env"},
            PROJECT_ROLE,
            "",
            "mockllm/project",
            "mockllm/project",
            id="role-removed",
        ),
        pytest.param({}, "", PROJECT_ROLE, "mockllm/default", None, id="role-added"),
    ],
)
def test_cli_chooses_roles_from_one_project_read(
    project_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    first_read: str,
    second_read: str,
    expected: str,
    saved_grader: str | None,
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n" + first_read)
    (project_dir / "job.yaml").write_text(
        "scanners:\n  - name: role_model\n    file: scanner.py\n"
    )

    # change the project's role after the CLI has read the project, before
    # the scan reads it again
    parse_validation = inspect_scout._cli.scan._parse_validation

    def change_project_role(validation: Any) -> Any:
        (project_dir / "scout.yaml").write_text(
            "model: mockllm/default\n" + second_read
        )
        return parse_validation(validation)

    monkeypatch.setattr(
        inspect_scout._cli.scan, "_parse_validation", change_project_role
    )

    result = _scan_cli(project_dir)

    assert result.exit_code == 0, result.output
    assert _role_values(project_dir / "scans") == [expected]
    (scan_dir,) = (project_dir / "scans").iterdir()
    saved = json.loads((scan_dir / "_scan.json").read_text())["model_roles"] or {}
    assert saved.get("grader", {}).get("model") == saved_grader


@scanner(messages="all")
def role_model_generating() -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        output = await get_model(role="grader").generate("rate this")
        return Result(value=output.completion)

    return scan


async def _scan_with_project_grader(project_dir: Path) -> None:
    (project_dir / "scout.yaml").write_text("model: mockllm/default\n" + PROJECT_ROLE)
    await scan_async(
        [role_model_generating()],
        transcripts=transcripts_from(LOGS_DIR),
        scans=str(project_dir / "scans"),
        limit=1,
        max_processes=1,
    )


@pytest.mark.asyncio
async def test_scan_role_usage_not_logged_by_next_eval(project_dir: Path) -> None:
    await _scan_with_project_grader(project_dir)

    (log,) = await eval_async(
        Task(dataset=[Sample(input="hi")], solver=[]),
        model="mockllm/model",
        log_dir=str(project_dir / "logs"),
    )

    assert log.stats.role_usage == {}


@pytest.mark.asyncio
async def test_scan_keeps_caller_role_usage(project_dir: Path) -> None:
    usage = {"grader": ModelUsage(input_tokens=7, output_tokens=0, total_tokens=7)}
    init_role_usage(dict(usage))
    init_sample_role_usage(usage)

    await _scan_with_project_grader(project_dir)

    assert role_usage() == usage
    assert sample_role_usage() == usage
