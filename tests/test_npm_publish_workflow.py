"""Tests for .github/workflows/npm-publish.yml.

The build job installs the ts-mono workspace, runs its checks and packs the
viewer without the publishing id-token. The publish job holds the id-token,
runs nothing from the repository, and uploads the packed tarball only after
checking its members, name and version. The manifest may not set a dist-tag
or publishConfig, and the publish command names the registry.
"""

import gzip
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
from typing import Any, Literal, NamedTuple

import pytest
import yaml

REPO = pathlib.Path(__file__).parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "npm-publish.yml"
VIEWER_PACKAGE = REPO / "src" / "inspect_scout" / "_view" / "ts-mono" / "apps" / "scout"
PACKAGE_NAME = "@meridianlabs/inspect-scout-viewer"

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
    # The publish job holds the npm publishing id-token, so the npm it runs
    # must not float or run install scripts. The build job's dry-run uses the
    # same npm, so it applies the same publish checks.
    spec = npm_upgrade_spec("publish")
    assert re.fullmatch(r"npm@\d+\.\d+\.\d+", spec), spec
    assert npm_upgrade_spec("build") == spec


def test_only_the_publish_job_holds_the_id_token() -> None:
    assert workflow()["permissions"] == {}
    assert "permissions" not in job("notify-approval")

    build = job("build")
    assert build["permissions"] == {"contents": "read"}
    assert "environment" not in build

    publish = job("publish")
    assert publish["needs"] == "build"
    assert publish["permissions"] == {"contents": "read", "id-token": "write"}
    assert publish["environment"] == "npm"


def test_build_checkout_does_not_persist_credentials() -> None:
    checkout = next(
        s
        for s in job_steps("build")
        if s.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["persist-credentials"] is False


def test_no_dependency_cache() -> None:
    # Release builds resolve every dependency from the lockfile and the
    # registry, never from a cache another workflow saved.
    for name in ("build", "publish"):
        for step in job_steps(name):
            uses = step.get("uses", "")
            assert not uses.startswith("actions/cache"), (name, uses)
            inputs = step.get("with", {})
            assert "cache" not in inputs, (name, uses)
            if uses.startswith("actions/setup-node@"):
                assert inputs["package-manager-cache"] is False, name


def test_publish_job_runs_nothing_from_the_repository() -> None:
    steps = job_steps("publish")
    actions = [s["uses"].split("@")[0] for s in steps if "uses" in s]
    assert actions == ["actions/setup-node", "actions/download-artifact"]
    for step in steps:
        assert "pnpm" not in step.get("run", "")
    publish = next(s for s in steps if s.get("name") == "Publish to NPM")
    assert publish["run"].startswith('npm publish "$TARBALL" --ignore-scripts')


def test_publish_job_publishes_only_a_checked_release() -> None:
    # A dispatch defaults to dry-run, which must stop before the publish job.
    publish_job = job("publish")
    assert publish_job["if"] == "${{ !inputs.dry-run }}"

    steps = job_steps("publish")
    # On the release event inputs are empty, so the tarball must match the tag.
    check = next(s for s in steps if s.get("id") == "package")
    assert check["env"] == {
        "TAG": "${{ github.ref_name }}",
        "PRERELEASE": "${{ inputs.prerelease }}",
    }
    publish = next(s for s in steps if s.get("name") == "Publish to NPM")
    assert publish["if"] == "${{ steps.npm-version.outputs.published != 'true' }}"
    assert "${{ inputs.prerelease && '--tag beta' || '' }}" in publish["run"]


def test_publish_command_sets_the_registry() -> None:
    # The package check refuses a manifest with publishConfig, and the command
    # names the registry, so the package never chooses it. A normal release
    # passes no --tag: npm then uses latest, keeping its own checks on it.
    publish = next(s for s in job_steps("publish") if s.get("name") == "Publish to NPM")
    command = shlex.split(publish["run"])
    assert command[:2] == ["npm", "publish"]
    assert command[command.index("--registry") + 1] == "https://registry.npmjs.org/"


def test_build_runs_prepublish_before_packing() -> None:
    # Publishing a tarball runs no lifecycle scripts, so the build job must run
    # prepublishOnly itself.
    runs = [s.get("run", "") for s in job_steps("build")]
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


def member(
    name: str,
    data: bytes = b"",
    kind: bytes = tarfile.REGTYPE,
    linkname: str = "",
) -> tuple[tarfile.TarInfo, bytes]:
    """A tarball member: a regular file with `data`, or a link to `linkname`."""
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    if kind == tarfile.REGTYPE:
        info.size = len(data)
    return info, data


def manifest(name: str = PACKAGE_NAME, version: str = "0.6.2", **fields: Any) -> bytes:
    return json.dumps({"name": name, "version": version, **fields}).encode()


def run_package_check(
    tmp_path: pathlib.Path,
    version: str,
    tag: str,
    prerelease: str = "",
    name: str = PACKAGE_NAME,
    tarballs: int = 1,
    members: list[tuple[tarfile.TarInfo, bytes]] | None = None,
    raw: bytes | None = None,
) -> PackageCheck:
    """Run the publish job's "Check the package" script on packed tarballs.

    Each tarball holds `members`, by default only `package/package.json`, or
    is the gzipped `raw` tar stream.
    """
    if members is None:
        members = [member("package/package.json", manifest(name, version))]
    (tmp_path / "npm-package").mkdir()
    for i in range(tarballs):
        path = tmp_path / "npm-package" / f"pkg{i}.tgz"
        if raw is not None:
            path.write_bytes(gzip.compress(raw))
            continue
        with tarfile.open(path, "w:gz", format=tarfile.USTAR_FORMAT) as tar:
            for info, data in members:
                tar.addfile(info, io.BytesIO(data) if info.isreg() else None)
    output = tmp_path / "github_output"
    output.touch()

    script = next(s for s in job_steps("publish") if s.get("id") == "package")["run"]
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "TAG": tag,
            "PRERELEASE": prerelease,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return PackageCheck(result.returncode, result.stdout, outputs)


_no_package_check = sys.platform == "win32" or not (
    shutil.which("jq") and shutil.which("python3")
)


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell, jq and python3")
def test_package_check_hands_npm_an_absolute_tarball_path(
    tmp_path: pathlib.Path,
) -> None:
    # npm reads a relative `dir/file.tgz` as a GitHub `user/repo` shorthand.
    check = run_package_check(tmp_path, "0.6.2", "0.6.2")
    assert check.returncode == 0, check.stdout
    assert pathlib.Path(check.outputs["tarball"]).is_absolute()
    assert check.outputs["name"] == PACKAGE_NAME
    assert check.outputs["version"] == "0.6.2"


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell, jq and python3")
@pytest.mark.parametrize(
    "version,tag,prerelease,ok",
    [
        ("0.6.2", "0.6.1", "", False),
        ("0.6.2", "main", "", False),
        ("0.6.2", "main", "true", False),
        ("0.6.3-beta.1761500000", "main", "true", True),
    ],
)
def test_package_check_publishes_only_the_release_version(
    tmp_path: pathlib.Path, version: str, tag: str, prerelease: str, ok: bool
) -> None:
    check = run_package_check(tmp_path, version, tag, prerelease)
    assert (check.returncode == 0) is ok, check.stdout


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell, jq and python3")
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


_MANIFEST = member("package/package.json", manifest())


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell, jq and python3")
def test_package_check_accepts_files_under_package(tmp_path: pathlib.Path) -> None:
    members = [
        _MANIFEST,
        member("package/lib/index.js", b"export {};"),
        member("package/lib/assets/font.woff2", b"font"),
    ]
    check = run_package_check(tmp_path, "0.6.2", "0.6.2", members=members)
    assert check.returncode == 0, check.stdout
    assert check.outputs["version"] == "0.6.2"


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell, jq and python3")
@pytest.mark.parametrize(
    "members,error",
    [
        pytest.param(
            [_MANIFEST, member("other/package.json", manifest())],
            "Package member 'other/package.json' is outside package/",
            id="second-manifest-outside-package",
        ),
        pytest.param(
            [_MANIFEST, member("package/lib/package.json", manifest())],
            "Unexpected manifest 'package/lib/package.json'",
            id="second-manifest-inside-package",
        ),
        pytest.param(
            [_MANIFEST, _MANIFEST],
            "Package member 'package/package.json' appears more than once",
            id="duplicate-manifest",
        ),
        pytest.param(
            [_MANIFEST, member("lib/index.js")],
            "Package member 'lib/index.js' is outside package/",
            id="outside-package",
        ),
        pytest.param(
            [_MANIFEST, member("/package/lib/index.js")],
            "Package member '/package/lib/index.js' has an absolute path",
            id="absolute",
        ),
        pytest.param(
            [_MANIFEST, member("package/../index.js")],
            "Package member 'package/../index.js' has an empty, '.' or '..' path component",
            id="dot-dot",
        ),
        pytest.param(
            [_MANIFEST, member("package/lib", kind=tarfile.SYMTYPE, linkname="/etc")],
            "Package member 'package/lib' is not a regular file (type '2')",
            id="symlink",
        ),
        pytest.param(
            [
                _MANIFEST,
                member(
                    "package/lib/index.js",
                    kind=tarfile.LNKTYPE,
                    linkname="package/package.json",
                ),
            ],
            "Package member 'package/lib/index.js' is not a regular file (type '1')",
            id="hard-link",
        ),
        pytest.param(
            [member("package/package.json", manifest(tag="next"))],
            "package/package.json sets 'tag'",
            id="manifest-tag",
        ),
        pytest.param(
            [
                member(
                    "package/package.json", manifest(publishConfig={"access": "public"})
                )
            ],
            "package/package.json sets 'publishConfig'",
            id="manifest-publish-config",
        ),
        pytest.param(
            [member("package/package.json", manifest() + manifest(tag="next"))],
            "package/package.json is not one JSON object",
            id="manifest-two-objects",
        ),
        pytest.param(
            [member("package/lib/index.js")],
            "Package has no package/package.json",
            id="no-manifest",
        ),
    ],
)
def test_package_check_rejects_unexpected_members_and_manifest_fields(
    tmp_path: pathlib.Path,
    members: list[tuple[tarfile.TarInfo, bytes]],
    error: str,
) -> None:
    check = run_package_check(tmp_path, "0.6.2", "0.6.2", members=members)
    assert check.returncode != 0
    assert f"::error::{error}" in check.stdout
    assert check.outputs == {}


def ustar(
    info: tarfile.TarInfo,
    data: bytes = b"",
    fmt: Literal[0, 1, 2] = tarfile.USTAR_FORMAT,
) -> bytes:
    """One raw tar member: its header block(s) and its data, padded."""
    info.size = len(data)
    padding = bytes(-len(data) % tarfile.BLOCKSIZE)
    return info.tobuf(format=fmt) + data + padding


_END = bytes(2 * tarfile.BLOCKSIZE)


def _raw_manifest() -> bytes:
    return ustar(tarfile.TarInfo("package/package.json"), manifest())


def _pax_path(path: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo("package/lib/index.js")
    info.pax_headers = {"path": path}
    return info


@pytest.mark.skipif(_no_package_check, reason="needs a POSIX shell, jq and python3")
@pytest.mark.parametrize(
    "raw,error",
    [
        pytest.param(
            _raw_manifest() + _END,
            None,
            id="plain-ustar",
        ),
        pytest.param(
            _raw_manifest()
            + bytes(tarfile.BLOCKSIZE)
            + ustar(tarfile.TarInfo("package/lib/index.js"))
            + _END,
            "Package tarball has data after its end-of-archive block",
            id="member-after-lone-zero-block",
        ),
        pytest.param(
            _raw_manifest() + _END + ustar(tarfile.TarInfo("package/lib/index.js")),
            "Package tarball has data after its end-of-archive block",
            id="member-after-end-of-archive",
        ),
        pytest.param(
            _raw_manifest()
            + ustar(_pax_path("package/package.json"), manifest(), tarfile.PAX_FORMAT)
            + _END,
            "is not a regular file (type 'x')",
            id="pax-path",
        ),
        pytest.param(
            _raw_manifest()
            + ustar(tarfile.TarInfo("package/" + "y" * 120), b"", tarfile.GNU_FORMAT)
            + _END,
            "Package member '././@LongLink' does not have a ustar header",
            id="gnu-long-name",
        ),
    ],
)
def test_package_check_reads_the_archive_as_npm_does(
    tmp_path: pathlib.Path, raw: bytes, error: str | None
) -> None:
    # Only plain ustar headers up to one end-of-archive block, so GNU tar and
    # npm's tar reader see the same members with the same names.
    check = run_package_check(tmp_path, "0.6.2", "0.6.2", raw=raw)
    if error is None:
        assert check.returncode == 0, check.stdout
    else:
        assert check.returncode != 0
        assert error in check.stdout
        assert check.outputs == {}
