"""Tests for the npm publish jobs of the release workflow (.github/workflows/release.yaml).

The npm-build job installs the ts-mono workspace, runs its checks and packs the
viewer without the publishing id-token. The npm-publish job holds the id-token,
runs nothing from the repository, and uploads the packed tarball only after
checking its name and version against the release tag.
"""

import io
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from typing import Any, NamedTuple

import pytest
import yaml

REPO = pathlib.Path(__file__).parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "release.yaml"
VIEWER_PACKAGE = REPO / "src" / "inspect_scout" / "_view" / "ts-mono" / "apps" / "scout"
PACKAGE_NAME = "@meridianlabs/inspect-scout-viewer"
TAG = "${{ needs.release-please.outputs.tag_name }}"

# npm lifecycle scripts that `npm publish` from the package directory runs and
# a tarball publish (or `npm pack --ignore-scripts`) does not.
PUBLISH_LIFECYCLE_SCRIPTS = {
    "prepublish",
    "prepare",
    "prepublishOnly",
    "prepack",
    "postpack",
    "publish",
    "postpublish",
}


def workflow() -> dict[str, Any]:
    config: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text())
    return config


def job(name: str) -> dict[str, Any]:
    config: dict[str, Any] = workflow()["jobs"][name]
    return config


def job_steps(name: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = job(name)["steps"]
    return steps


def npm_upgrade_spec(job_name: str) -> str:
    upgrade = next(s for s in job_steps(job_name) if "npm-upgrade" in s.get("run", ""))
    (install,) = [
        shlex.split(line)
        for line in upgrade["run"].splitlines()
        if line.strip().startswith("npm install")
    ]
    assert "--ignore-scripts" in install
    (spec,) = [token for token in install if token.startswith("npm@")]
    return spec


def test_npm_upgrade_is_pinned_without_install_scripts() -> None:
    # The npm-publish job holds the npm publishing id-token, so the npm it
    # runs must not float or run install scripts. The npm-build job packs with
    # the same npm.
    spec = npm_upgrade_spec("npm-publish")
    assert re.fullmatch(r"npm@\d+\.\d+\.\d+", spec), spec
    assert npm_upgrade_spec("npm-build") == spec


def test_only_the_publish_job_holds_the_id_token() -> None:
    assert workflow()["permissions"] == {}
    ping = job("npm-approval-ping")
    assert ping["permissions"] == {}
    # pinged only once the package is built and the publish job will wait
    assert ping["needs"] == ["release-please", "npm-build"]

    build = job("npm-build")
    assert build["permissions"] == {"contents": "read"}
    assert build["needs"] == "release-please"
    assert "environment" not in build

    publish = job("npm-publish")
    assert publish["needs"] == ["release-please", "npm-build"]
    assert publish["permissions"] == {"contents": "read", "id-token": "write"}
    # npm's trusted publisher matches this workflow file and environment.
    assert publish["environment"] == "npm"


def test_npm_approval_ping_cannot_fail_the_release() -> None:
    # On the job: a step's setting does not cover a failed action download.
    assert job("npm-approval-ping")["continue-on-error"] is True
    (step,) = job_steps("npm-approval-ping")
    assert step["timeout-minutes"] == 2
    inputs = step["with"]
    assert inputs["webhook"] == "${{ secrets.SLACK_APPROVALS_WEBHOOK_URL }}"
    assert TAG in inputs["message"]
    assert inputs["run-url"] == (
        "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"
    )


def test_publish_job_downloads_the_artifact_that_npm_build_uploaded() -> None:
    # A re-run of npm-build uploads under a new ID and hands on that one.
    upload = job_steps("npm-build")[-1]
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert job("npm-build")["outputs"] == {
        "artifact-id": f"${{{{ steps.{upload['id']}.outputs.artifact-id }}}}"
    }
    artifact_id = "${{ needs.npm-build.outputs.artifact-id }}"
    steps = job_steps("npm-publish")
    i = next(
        i
        for i, s in enumerate(steps)
        if s.get("uses", "").startswith("actions/download-artifact@")
    )
    assert steps[i]["with"] == {"artifact-ids": artifact_id, "path": "npm-package/"}
    assert steps[i - 1]["name"] == "Require the artifact ID"
    assert steps[i - 1]["env"] == {"ARTIFACT_ID": artifact_id}


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
@pytest.mark.parametrize("artifact_id,ok", [("123", True), ("", False)])
def test_publish_job_refuses_an_empty_artifact_id(artifact_id: str, ok: bool) -> None:
    script = next(
        s
        for s in job_steps("npm-publish")
        if s.get("name") == "Require the artifact ID"
    )["run"]
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        env={**os.environ, "ARTIFACT_ID": artifact_id},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is ok, result.stdout
    assert ("::error::The npm-build job reported no artifact ID" in result.stdout) is (
        not ok
    )


def test_build_checks_out_the_release_tag_without_credentials() -> None:
    checkout = next(
        s
        for s in job_steps("npm-build")
        if s.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["persist-credentials"] is False
    # The run's commit need not be the release's.
    assert checkout["with"]["ref"] == f"refs/tags/{TAG}"


def test_no_dependency_cache() -> None:
    # Release builds resolve every dependency from the lockfile and the
    # registry, never from a cache another workflow saved.
    for name in ("npm-build", "npm-publish"):
        for step in job_steps(name):
            uses = step.get("uses", "")
            assert not uses.startswith("actions/cache"), (name, uses)
            inputs = step.get("with", {})
            assert "cache" not in inputs, (name, uses)
            if uses.startswith("actions/setup-node@"):
                assert inputs["package-manager-cache"] is False, name


def test_release_jobs_cannot_write_the_cache_that_ci_restores() -> None:
    # The run's ref is main, so its caches would be in main's scope.
    config = workflow()
    assert config["cache-mode"] == "none"
    # A job's own setting would override the workflow's.
    for name, release_job in config["jobs"].items():
        assert "cache-mode" not in release_job, name


def test_publish_job_runs_nothing_from_the_repository() -> None:
    steps = job_steps("npm-publish")
    actions = [s["uses"].split("@")[0] for s in steps if "uses" in s]
    assert actions == ["actions/setup-node", "actions/download-artifact"]
    for step in steps:
        assert "pnpm" not in step.get("run", "")
    publish = next(s for s in steps if s.get("name") == "Publish to NPM")
    assert 'npm publish "$TARBALL" --ignore-scripts' in publish["run"]


def test_publish_job_publishes_only_a_checked_release() -> None:
    # The package is versioned from, and checked against, the tag of the
    # release this run created and checked.
    prepare = next(
        s
        for s in job_steps("npm-build")
        if s.get("name") == "Prepare package for publishing"
    )
    assert prepare["env"] == {"TAG": TAG}
    assert 'npm version "$TAG" --no-git-tag-version' in prepare["run"]

    steps = job_steps("npm-publish")
    check = next(s for s in steps if s.get("id") == "package")
    assert check["env"] == {"TAG": TAG}
    publish = next(s for s in steps if s.get("name") == "Publish to NPM")
    assert publish["if"] == "${{ steps.npm-version.outputs.published != 'true' }}"
    assert publish["env"] == {
        "TARBALL": "${{ steps.package.outputs.tarball }}",
        "NAME": "${{ steps.package.outputs.name }}",
        "VERSION": "${{ steps.package.outputs.version }}",
    }


def test_build_runs_prepublish_before_packing() -> None:
    # Publishing a tarball runs no lifecycle scripts, so the build job must run
    # prepublishOnly itself.
    runs = [s.get("run", "") for s in job_steps("npm-build")]
    prepublish = next(i for i, r in enumerate(runs) if "run prepublishOnly" in r)
    pack = next(i for i, r in enumerate(runs) if "npm pack" in r)
    assert prepublish < pack
    assert "--ignore-scripts" in runs[pack]


@pytest.mark.skipif(
    not (VIEWER_PACKAGE / "package.json").exists(),
    # CI's py-test job checks out without submodules, so this runs locally.
    reason="ts-mono submodule not initialized",
)
def test_viewer_has_no_other_publish_lifecycle_scripts() -> None:
    # The build job runs prepublishOnly explicitly; any other publish
    # lifecycle script would be silently skipped by the tarball publish.
    scripts = json.loads((VIEWER_PACKAGE / "package.json").read_text())["scripts"]
    assert PUBLISH_LIFECYCLE_SCRIPTS & set(scripts) == {"prepublishOnly"}


class PackageCheck(NamedTuple):
    returncode: int
    stdout: str
    outputs: dict[str, str]


def run_package_check(
    tmp_path: pathlib.Path,
    version: str,
    tag: str,
    name: str = PACKAGE_NAME,
    tarballs: int = 1,
    manifest: dict[str, Any] | None = None,
    members: tuple[str, ...] = (),
    tarball_name: str = "pkg{i}.tgz",
    artifact: tuple[str, ...] = (),
    stubs: dict[str, str] | None = None,
) -> PackageCheck:
    """Run the publish job's "Check the package" script on packed tarballs.

    ``members`` names extra tarball members, and ``artifact`` extra entries
    in the downloaded artifact; both are files, or directories when ending
    in ``/``. ``tarball_name`` is formatted with the tarball's index ``i``.
    ``stubs`` maps command names to bash scripts put first on ``PATH``.
    """
    package = tmp_path / "package"
    package.mkdir()
    (package / "package.json").write_text(
        json.dumps({"name": name, "version": version, **(manifest or {})})
    )
    (tmp_path / "npm-package").mkdir(exist_ok=True)
    for i in range(tarballs):
        tarball = tmp_path / "npm-package" / tarball_name.format(i=i)
        with tarfile.open(tarball, "w:gz") as tar:
            tar.add(package, arcname="package")
            for member in members:
                info = tarfile.TarInfo(member)
                if member.endswith("/"):
                    info.type = tarfile.DIRTYPE
                    tar.addfile(info)
                else:
                    info.size = 2
                    tar.addfile(info, io.BytesIO(b"{}"))
    for entry in artifact:
        if entry.endswith("/"):
            (tmp_path / "npm-package" / entry).mkdir()
        else:
            (tmp_path / "npm-package" / entry).write_text("{}")
    output = tmp_path / "github_output"
    output.touch()
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for command, body in (stubs or {}).items():
        (bin_dir / command).write_text(f"#!/bin/bash\n{body}")
        (bin_dir / command).chmod(0o755)

    script = next(s for s in job_steps("npm-publish") if s.get("id") == "package")[
        "run"
    ]
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "TAG": tag,
            "GITHUB_OUTPUT": str(output),
            "TMPDIR": str(scratch),
            "RUNNER_TEMP": str(runner_temp),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert not any(scratch.iterdir()), "the check left temporary files behind"
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return PackageCheck(result.returncode, result.stdout, outputs)


_no_package_check = sys.platform == "win32" or shutil.which("jq") is None


def tar_logger() -> str:
    """A ``tar`` stub that records its archive argument, then runs tar."""
    tar = shutil.which("tar")
    assert tar is not None
    return f'printf "%s\\0" "$2" >> "$PWD/tar.log"\nexec {shlex.quote(tar)} "$@"\n'


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize("tarball_name", ["pkg{i}.tgz", ".pkg\n{i}.tgz"])
def test_package_check_hands_npm_an_absolute_tarball_path(
    tmp_path: pathlib.Path, tarball_name: str
) -> None:
    # npm reads a relative `dir/file.tgz` as a GitHub `user/repo` shorthand.
    check = run_package_check(
        tmp_path,
        "0.6.2",
        "0.6.2",
        manifest={"description": "Inspect Scout viewer"},
        members=("package/lib/", "package/lib/a.js"),
        tarball_name=tarball_name,
        stubs={"tar": tar_logger()},
    )
    assert check.returncode == 0, check.stdout
    tarball = pathlib.Path(check.outputs["tarball"])
    assert tarball.is_absolute()
    # A path the workflow chose, holding the checked artifact's bytes.
    assert tarball == tmp_path / "runner_temp" / "inspect-scout-viewer.tgz"
    assert tarball.is_file() and not tarball.is_symlink()
    source = tmp_path / "npm-package" / tarball_name.format(i=0)
    assert tarball.read_bytes() == source.read_bytes()
    checked = (tmp_path / "tar.log").read_text().split("\0")[:-1]
    assert checked == [str(tarball)] * 2
    assert check.outputs["name"] == PACKAGE_NAME
    assert check.outputs["version"] == "0.6.2"


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "tarball_name,artifact",
    [
        ("pkg{i}\n.tgz", ("pkg0/",)),
        ("pkg{i}.tgz", ("extra.js",)),
        ("pkg{i}.tgz", ("extra/",)),
        ("pkg{i}.tgz", (".extra",)),
    ],
)
def test_package_check_rejects_anything_else_in_the_artifact(
    tmp_path: pathlib.Path, tarball_name: str, artifact: tuple[str, ...]
) -> None:
    check = run_package_check(
        tmp_path, "0.6.2", "0.6.2", tarball_name=tarball_name, artifact=artifact
    )
    assert check.returncode != 0
    error = "Expected only the package tarball in the artifact, found 2 entries"
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
def test_package_check_rejects_a_link_beside_the_tarball(
    tmp_path: pathlib.Path,
) -> None:
    (tmp_path / "npm-package").mkdir()
    (tmp_path / "npm-package" / "extra").symlink_to(tmp_path / "missing")
    check = run_package_check(tmp_path, "0.6.2", "0.6.2")
    assert check.returncode != 0
    error = "Expected only the package tarball in the artifact, found 2 entries"
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
def test_package_check_stops_when_the_copy_fails(tmp_path: pathlib.Path) -> None:
    check = run_package_check(
        tmp_path, "0.6.2", "0.6.2", stubs={"cp": "exit 1\n", "tar": tar_logger()}
    )
    assert check.returncode != 0
    assert not (tmp_path / "tar.log").exists()
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize("kind", ["directory", "link"])
def test_package_check_rejects_a_tarball_that_is_not_a_regular_file(
    tmp_path: pathlib.Path, kind: str
) -> None:
    (tmp_path / "npm-package").mkdir()
    entry = tmp_path / "npm-package" / "pkg.tgz"
    if kind == "directory":
        entry.mkdir()
    else:
        with tarfile.open(tmp_path / "elsewhere.tgz", "w:gz"):
            pass
        entry.symlink_to(tmp_path / "elsewhere.tgz")
    check = run_package_check(tmp_path, "0.6.2", "0.6.2", tarballs=0)
    assert check.returncode != 0
    assert "::error::The package tarball is not a regular file" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "version,tag,ok",
    [
        ("0.6.2", "0.6.2", True),
        ("0.6.2", "0.6.1", False),
        ("0.6.2", "", False),
        ("0.6.3-beta.1761500000", "0.6.3", False),
    ],
)
def test_package_check_publishes_only_the_release_version(
    tmp_path: pathlib.Path, version: str, tag: str, ok: bool
) -> None:
    check = run_package_check(tmp_path, version, tag)
    assert (check.returncode == 0) is ok, check.stdout


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "name,tarballs,error",
    [
        (PACKAGE_NAME, 0, "Expected one package tarball, found 0"),
        (PACKAGE_NAME, 2, "Expected one package tarball, found 2"),
        ("scout", 1, "Unexpected package name 'scout'"),
    ],
)
def test_package_check_rejects_anything_but_one_viewer_tarball(
    tmp_path: pathlib.Path, name: str, tarballs: int, error: str
) -> None:
    check = run_package_check(tmp_path, "0.6.2", "0.6.2", name=name, tarballs=tarballs)
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
def test_package_check_rejects_a_tarball_not_named_tgz(tmp_path: pathlib.Path) -> None:
    check = run_package_check(tmp_path, "0.6.2", "0.6.2", tarball_name="pkg{i}.tar.gz")
    assert check.returncode != 0
    assert "::error::Expected one package tarball, found 0" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "manifest,members,error",
    [
        ({}, ("packages/a.js",), "Tarball member outside package/: packages/a.js"),
        ({}, ("/package/x.js",), "Tarball member outside package/: /package/x.js"),
        ({}, ("package/../x.js",), "Tarball member with a .. component"),
        (
            {},
            ("package/a.js", "package/a.js"),
            "Duplicate tarball member: package/a.js",
        ),
        ({}, ("package/lib/package.json",), "Unexpected package.json in tarball"),
        ({}, ("package/lib/package.json/",), "Unexpected package.json in tarball"),
        ({}, ("",), "Tarball member outside package/: "),
        ({"publishConfig": None}, (), "package.json must not set publishConfig or tag"),
        ({"tag": None}, (), "package.json must not set publishConfig or tag"),
    ],
)
def test_package_check_rejects_other_manifests_and_publish_settings(
    tmp_path: pathlib.Path,
    manifest: dict[str, Any],
    members: tuple[str, ...],
    error: str,
) -> None:
    check = run_package_check(
        tmp_path, "0.6.2", "0.6.2", manifest=manifest, members=members
    )
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell and jq")
@pytest.mark.parametrize(
    "name,version_matches,exit_code",
    [
        (PACKAGE_NAME, True, 0),
        (PACKAGE_NAME, False, 0),
        ("@meridianlabs/other", True, 0),
        # npm fails the dry-run (e.g. the version exists) after printing JSON.
        (PACKAGE_NAME, True, 1),
    ],
)
def test_publish_checks_what_npm_reads_and_pins_the_registry(
    tmp_path: pathlib.Path,
    name: str,
    version_matches: bool,
    exit_code: int,
) -> None:
    expected_version = "0.6.2"
    other_version = "0.6.1"
    reported_version = expected_version if version_matches else other_version
    stub = tmp_path / "npm"
    stub.write_text(
        '#!/bin/bash\nprintf "%q " "$@" >> calls; echo >> calls\n'
        '[[ " $* " == *" --dry-run "* ]] || exit 0\n'
        'jq -n --arg n "$REPORTED_NAME" --arg v "$REPORTED_VERSION" '
        "'{($n): {name: $n, version: $v}}'\n"
        'exit "$NPM_EXIT"\n'
    )
    stub.chmod(0o755)
    publish = next(
        s for s in job_steps("npm-publish") if s.get("name") == "Publish to NPM"
    )
    result = subprocess.run(
        # The default Actions shell is `bash -e {0}`, without pipefail.
        ["bash", "-e", "-c", publish["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "TARBALL": "/npm-package/pkg.tgz",
            "NAME": PACKAGE_NAME,
            "VERSION": expected_version,
            "REPORTED_NAME": name,
            "REPORTED_VERSION": reported_version,
            "NPM_EXIT": str(exit_code),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    mismatch = name != PACKAGE_NAME or not version_matches
    published = exit_code == 0 and not mismatch
    assert (result.returncode == 0) is published, result.stdout + result.stderr
    if mismatch:
        assert f"::error::npm reads '{name}@{reported_version}'" in result.stdout
    calls = [
        shlex.split(line) for line in (tmp_path / "calls").read_text().splitlines()
    ]
    command = "publish /npm-package/pkg.tgz --ignore-scripts --access public"
    command += " --registry https://registry.npmjs.org/"
    command += " --@meridianlabs:registry=https://registry.npmjs.org/"
    expected = command.split()
    assert calls == [expected + ["--dry-run", "--json"]] + (
        [expected] if published else []
    )
