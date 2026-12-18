"""Tests for the PyPI publish jobs of the release workflow (.github/workflows/release.yaml).

Covers the check-tag/build/verify/publish job split, the release gate, the
hashed build toolchain and its Dependabot entry, the release-tag check (run
against a throwaway git repo) and the dist gate (scripts/verify_dist.py, run on
fabricated distributions).
"""

import io
import os
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "release.yaml"
REQUIREMENTS = REPO / "scripts" / "build-dist" / "requirements.txt"
VERIFY_DIST = "scripts/verify_dist.py"
PYPI_PUBLISH = "pypa/gh-action-pypi-publish@"
SHA_PIN = re.compile(r"@[0-9a-f]{40} # v\S+$")
# meridianlabs-ai/actions has no version tag for the pinned commit.
SHARED_PIN = re.compile(r"uses: meridianlabs-ai/actions/\S+@[0-9a-f]{40} # main$")
SHARED_BUILD = re.compile(
    r"meridianlabs-ai/actions/\.github/workflows/build-python-dist\.yml@[0-9a-f]{40}"
)
RELEASE_CREATED = "${{ needs.release-please.outputs.release_created }}"
TAG = "${{ needs.release-please.outputs.tag_name }}"


def _load(path: Path) -> dict[Any, Any]:
    loaded = yaml.safe_load(path.read_text())
    assert isinstance(loaded, dict)
    return loaded


def _jobs() -> dict[str, Any]:
    jobs: dict[str, Any] = _load(WORKFLOW)["jobs"]
    return jobs


def _step(job: str, name: str) -> dict[str, Any]:
    step: dict[str, Any] = next(
        s for s in _jobs()[job]["steps"] if s.get("name") == name
    )
    return step


# ---------------------------------------------------------------------------
# Workflow wiring
# ---------------------------------------------------------------------------


def test_only_the_publish_job_holds_the_publish_token() -> None:
    workflow = _load(WORKFLOW)
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {}
    assert jobs["pypi-approval-ping"]["permissions"] == {}
    # pinged only once the dist passed the check and the publish job will wait
    assert jobs["pypi-approval-ping"]["needs"] == ["release-please", "verify"]
    assert jobs["check-tag"]["permissions"] == {"contents": "read"}
    assert jobs["check-tag"]["needs"] == "release-please"
    assert jobs["build"]["permissions"] == {"contents": "read"}
    assert jobs["build"]["needs"] == ["release-please", "check-tag"]
    # docs: see test_docs_job_runs_only_the_shared_docs_workflow; npm-publish
    # holds npm's id-token (test_npm_publish_workflow.py).
    assert [
        name
        for name, job in jobs.items()
        if (job.get("permissions") or {}).get("id-token") == "write"
    ] == ["publish", "docs", "npm-publish"]
    assert "environment" not in jobs["build"]
    assert jobs["verify"]["permissions"] == {"contents": "read"}
    assert jobs["verify"]["needs"] == ["release-please", "build"]
    assert "environment" not in jobs["verify"]
    assert jobs["publish"]["permissions"] == {"contents": "read", "id-token": "write"}
    # PyPI's trusted publisher matches this workflow file and environment.
    assert jobs["publish"]["environment"]["name"] == "pypi"
    assert jobs["publish"]["needs"] == ["release-please", "build", "verify"]


def _triggers(workflow: dict[Any, Any]) -> Any:
    # PyYAML reads a bare `on` key as True and a quoted "on" as a string.
    return workflow[True] if True in workflow else workflow["on"]


@pytest.mark.parametrize(
    "text,on_release",
    [
        ("on: push", False),
        ('"on": push', False),
        ("on: [push, release]", True),
        ('"on":\n  release:\n    types: [published]', True),
    ],
)
def test_triggers_reads_either_spelling_of_on(text: str, on_release: bool) -> None:
    assert ("release" in _triggers(yaml.safe_load(text))) is on_release


def test_no_workflow_publishes_on_the_release_event() -> None:
    # Publishing runs only in the release run, from the outputs of a release
    # that passed the reusable workflow's checks, never for any release that
    # is published.
    for path in [*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")]:
        assert "release" not in _triggers(_load(path)), path.name


def test_every_publish_job_needs_a_checked_release() -> None:
    workflow = _load(WORKFLOW)
    assert set(_triggers(workflow)) == {"push", "workflow_dispatch"}
    jobs = workflow["jobs"]
    assert jobs["release-please"]["uses"].startswith(
        "meridianlabs-ai/actions/.github/workflows/release-please-python.yml@"
    )
    for name, job in jobs.items():
        if name == "release-please":
            continue
        needs = job["needs"]
        assert "release-please" in ([needs] if isinstance(needs, str) else needs)
        if name == "build":
            # The PyPI path, and the docs after it, need a tag on main too.
            assert job["if"] == (
                "${{ needs.release-please.outputs.release_created"
                " && needs.check-tag.outputs.on-main == 'true' }}"
            )
            assert needs == ["release-please", "check-tag"]
        else:
            assert job["if"] == RELEASE_CREATED, name
    # Every other PyPI job and the docs need the build, so they skip with it.
    assert jobs["verify"]["needs"] == ["release-please", "build"]
    assert "build" in jobs["publish"]["needs"]
    assert "publish" in jobs["docs"]["needs"]


def test_docs_job_runs_only_the_shared_docs_workflow() -> None:
    # Its id-token is for the shared workflow's Pages deploy, which runs in the
    # github-pages environment, so PyPI's trusted publisher (environment pypi)
    # refuses it.
    docs = _jobs()["docs"]
    assert docs["permissions"] == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }
    assert docs["needs"] == ["release-please", "publish"]
    assert docs["uses"].startswith(
        "meridianlabs-ai/actions/.github/workflows/publish-docs.yml@"
    )
    # The run's ref is main, so the shared workflow renders the release tag.
    assert docs["with"]["tag"] == TAG
    assert "steps" not in docs
    assert "environment" not in docs


@pytest.mark.parametrize(
    "job,last",
    [
        # checks the dist before approval is requested
        ("verify", []),
        # checks again the exact files that it uploads
        ("publish", [PYPI_PUBLISH.rstrip("@")]),
    ],
)
def test_dist_jobs_verify_the_build_artifact_and_build_nothing(
    job: str, last: list[str]
) -> None:
    steps = _jobs()[job]["steps"]
    assert [s.get("uses", "").split("@")[0] or s["run"] for s in steps] == [
        "actions/checkout",
        "actions/download-artifact",
        f'python3 -I {VERIFY_DIST} "$TAG"',
        *last,
    ]
    assert steps[2]["env"] == {"TAG": TAG}
    checkout, download = steps[0]["with"], steps[1]["with"]
    assert checkout == {
        "sparse-checkout": VERIFY_DIST,
        "sparse-checkout-cone-mode": False,
        "persist-credentials": False,
    }
    # bound to this run's build artifact, not any artifact named dist
    assert download == {
        "artifact-ids": "${{ needs.build.outputs.artifact-id }}",
        "path": "dist/",
    }


def test_check_tag_job_fetches_tags_with_no_credentials() -> None:
    checkout = _jobs()["check-tag"]["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": False}


def test_build_job_uses_the_shared_build_with_lfs() -> None:
    build = _jobs()["build"]
    assert SHARED_BUILD.fullmatch(build["uses"]), build["uses"]
    assert "steps" not in build
    # the built viewer is in Git LFS
    assert build["with"] == {"python-version": "3.11", "lfs": True}


def test_pr_ci_builds_with_the_release_toolchain() -> None:
    build_yaml = REPO / ".github" / "workflows" / "build.yaml"
    steps = _load(build_yaml)["jobs"]["py-build"]["steps"]
    build = next(s for s in steps if s.get("name") == "Build package")
    assert build["run"].strip().splitlines() == [
        'uv venv --python .venv/bin/python "$RUNNER_TEMP/build-venv"',
        'uv pip install --no-config --python "$RUNNER_TEMP/build-venv/bin/python" '
        "--require-hashes --only-binary :all: --no-deps "
        "-r scripts/build-dist/requirements.txt",
        '"$RUNNER_TEMP/build-venv/bin/python" -m build --no-isolation',
    ]


def test_requirements_pin_every_package_with_hashes() -> None:
    requirements = REQUIREMENTS.read_text()
    pins = re.findall(r"^([A-Za-z0-9_.-]+)==\S+ \\$", requirements, re.MULTILINE)
    assert {"build", "hatchling", "hatch-vcs"} <= set(pins)
    requirement_lines = [
        line
        for line in requirements.splitlines()
        if line and not line.startswith(("#", " "))
    ]
    assert len(requirement_lines) == len(pins)
    assert requirements.count("--hash=sha256:") >= len(pins)
    assert '--exclude-newer "7 days"' in WORKFLOW.read_text()


def test_dependabot_updates_the_build_toolchain_with_a_cooldown() -> None:
    updates = _load(REPO / ".github" / "dependabot.yml")["updates"]
    (update,) = [u for u in updates if u.get("directory") == "/scripts/build-dist"]
    assert update["package-ecosystem"] == "uv"
    assert update["cooldown"]["default-days"] == 7
    assert update["schedule"]["interval"] == "weekly"
    assert [group["patterns"] for group in update["groups"].values()] == [["*"]]


def test_actions_are_pinned_to_commit_shas() -> None:
    uses = [
        line.strip()
        for line in WORKFLOW.read_text().splitlines()
        if line.strip().startswith(("uses:", "- uses:"))
    ]
    assert uses
    for line in uses:
        assert SHA_PIN.search(line) or SHARED_PIN.search(line), line


# ---------------------------------------------------------------------------
# Release-tag check
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    config = [
        "user.name=t",
        "user.email=t@t",
        "commit.gpgsign=false",
        "tag.gpgsign=false",
    ]
    flags = [arg for c in config for arg in ("-c", c)]
    subprocess.run(
        ["git", "-C", str(repo), *flags, *args], check=True, capture_output=True
    )


@pytest.fixture
def tagged_repo(tmp_path: Path) -> Path:
    """A repo with 1.2.3 and v1.2.3, then annotated 1.2.4 on origin/main.

    1.3.1 is on a maintenance branch cut from 1.2.3, off main.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "a")
    _git(repo, "tag", "1.2.3")
    _git(repo, "tag", "v1.2.3")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "b")
    _git(repo, "tag", "-a", "-m", "b", "1.2.4")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-q", "-b", "hotfix/1.2.x", "1.2.3")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "c")
    _git(repo, "tag", "1.3.1")
    return repo


def _rev(repo: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"{ref}^{{commit}}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.mark.parametrize(
    "tag,run_commit,error,on_main",
    [
        ("1.2.3", "1.2.3", None, True),
        # an annotated tag resolves to its commit
        ("1.2.4", "1.2.4", None, True),
        # a maintenance release: npm only, PyPI by hand
        ("1.3.1", "1.3.1", None, False),
        # a release created by another run than the one its tag points at
        ("1.2.3", "1.2.4", "not this run's commit", False),
        ("1.2.4", "1.2.3", "not this run's commit", False),
        ("v1.2.3", "1.2.3", "is not a release version", False),
        ("1.2.3-rc.1", "1.2.3", "is not a release version", False),
        ("", "1.2.3", "is not a release version", False),
        ("1.2.9", "1.2.4", "is not in the checkout", False),
    ],
)
def test_check_tag_requires_a_release_tag_on_the_run_commit(
    tagged_repo: Path, tag: str, run_commit: str, error: str | None, on_main: bool
) -> None:
    _git(tagged_repo, "checkout", "-q", "--detach", run_commit)
    output = tagged_repo.parent / "github_output"
    output.touch()
    summary = tagged_repo.parent / "step_summary"
    summary.touch()
    step = _step("check-tag", "Check release tag")
    assert step["env"] == {"TAG": TAG}
    assert _jobs()["check-tag"]["outputs"] == {
        "on-main": "${{ steps.tag.outputs.on-main }}"
    }
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tagged_repo,
        env={
            **os.environ,
            "TAG": tag,
            "GITHUB_SHA": _rev(tagged_repo, run_commit),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        capture_output=True,
        check=False,
        text=True,
    )
    assert (result.returncode == 0) == (error is None), result.stdout + result.stderr
    if error:
        assert error in result.stdout
    assert output.read_text() == ("on-main=true\n" if on_main else "")
    if error is None and not on_main:
        assert "not publishing it to PyPI" in result.stdout
        # in the run's summary too, since the run can still finish green
        assert summary.read_text() == (
            f"Publish the verified PyPI distributions for {tag} by hand."
            " This run skips the docs.\n"
        )
    else:
        assert summary.read_text() == ""


def test_check_tag_fails_when_it_cannot_check_main(tagged_repo: Path) -> None:
    # A git error is not "off main": it must not skip PyPI quietly.
    _git(tagged_repo, "checkout", "-q", "--detach", "1.2.3")
    _git(tagged_repo, "update-ref", "-d", "refs/remotes/origin/main")
    output = tagged_repo.parent / "github_output"
    output.touch()
    result = subprocess.run(
        ["bash", "-e", "-c", _step("check-tag", "Check release tag")["run"]],
        cwd=tagged_repo,
        env={
            **os.environ,
            "TAG": "1.2.3",
            "GITHUB_SHA": _rev(tagged_repo, "1.2.3"),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Could not check whether tag 1.2.3 is on main" in result.stdout
    assert output.read_text() == ""


# ---------------------------------------------------------------------------
# Dist gate
# ---------------------------------------------------------------------------

VIEW = "inspect_scout/_view/dist/"
GOOD_WHEEL = {
    "inspect_scout/__init__.py": b"",
    VIEW + "index.html": b"<!doctype html>",
    VIEW + "content-security-policy.json": b'{"version": 1}',
    VIEW + "assets/index-abc.js": b"console.log(1)",
    VIEW + "assets/index-abc.css": b"body{}",
}
LFS_POINTER = b"version https://git-lfs.github.com/spec/v1\noid sha256:00\nsize 1\n"


def _write_dist(
    dist: Path,
    wheel_members: dict[str, bytes],
    version: str = "1.2.3",
    sdist_version: str | None = None,
) -> None:
    dist.mkdir()
    with zipfile.ZipFile(dist / f"inspect_scout-{version}-py3-none-any.whl", "w") as zf:
        for name, data in wheel_members.items():
            zf.writestr(name, data)
    sdist_version = sdist_version or version
    with tarfile.open(dist / f"inspect_scout-{sdist_version}.tar.gz", "w:gz") as tf:
        info = tarfile.TarInfo(f"inspect_scout-{sdist_version}/PKG-INFO")
        tf.addfile(info, io.BytesIO(b""))


def _verify(dist: Path, version: str = "1.2.3") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-I",
            str(REPO / VERIFY_DIST),
            version,
            "--dist-dir",
            str(dist),
        ],
        capture_output=True,
        check=False,
        text=True,
    )


def test_gate_accepts_a_complete_dist(tmp_path: Path) -> None:
    _write_dist(tmp_path / "dist", GOOD_WHEEL)
    result = _verify(tmp_path / "dist")
    assert result.returncode == 0, result.stdout


def _without(*names: str) -> dict[str, bytes]:
    return {k: v for k, v in GOOD_WHEEL.items() if k not in names}


@pytest.mark.parametrize(
    "members,error",
    [
        ({"inspect_scout/__init__.py": b""}, "index.html is missing"),
        (_without(VIEW + "index.html"), "index.html is missing"),
        ({**GOOD_WHEEL, VIEW + "index.html": b""}, "index.html is empty"),
        (_without(VIEW + "assets/index-abc.js"), "no non-empty .js assets"),
        ({**GOOD_WHEEL, VIEW + "assets/index-abc.js": b""}, "no non-empty .js assets"),
        (_without(VIEW + "assets/index-abc.css"), "no non-empty .css assets"),
        (
            _without(VIEW + "content-security-policy.json"),
            "content-security-policy.json is missing",
        ),
        (
            {**GOOD_WHEEL, VIEW + "content-security-policy.json": LFS_POINTER},
            "content-security-policy.json is not valid JSON",
        ),
    ],
)
def test_gate_rejects_a_wheel_without_the_viewer(
    tmp_path: Path, members: dict[str, bytes], error: str
) -> None:
    _write_dist(tmp_path / "dist", members)
    result = _verify(tmp_path / "dist")
    assert result.returncode == 1
    assert error in result.stdout


@pytest.mark.parametrize(
    "version,sdist_version,error",
    [
        ("1.2.4.dev3", None, "-py3-none-any.whl has version 1.2.4.dev3"),
        ("1.2.3", "1.2.4.dev3", ".tar.gz has version 1.2.4.dev3"),
    ],
)
def test_gate_rejects_the_wrong_version(
    tmp_path: Path, version: str, sdist_version: str | None, error: str
) -> None:
    _write_dist(tmp_path / "dist", GOOD_WHEEL, version, sdist_version)
    result = _verify(tmp_path / "dist")
    assert result.returncode == 1
    assert f"{error}, expected 1.2.3" in result.stdout


def test_gate_rejects_extra_or_missing_files(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    _write_dist(dist, GOOD_WHEEL)
    (dist / "inspect_scout-1.2.3-py3-none-any.whl.metadata").write_text("")
    result = _verify(dist)
    assert result.returncode == 1
    assert "exactly one wheel and one sdist" in result.stdout

    assert _verify(tmp_path / "missing").returncode == 1
