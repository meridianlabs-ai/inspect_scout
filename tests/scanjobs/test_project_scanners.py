import asyncio
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import ChatMessageUser
from inspect_scout import (
    ScanJobConfig,
    Scanner,
    Status,
    Transcript,
    grep_scanner,
    scan,
    scan_results_df,
    transcripts_db,
    transcripts_from,
)
from inspect_scout._cli.main import scout
from inspect_scout._scancontext import scanners_from_spec_dict
from inspect_scout._scanspec import ScannerSpec

SCANNERS = """\
from inspect_scout import Result, Scanner, Transcript, scanner


@scanner(messages="all")
def tagged(tag: str) -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        return Result(value=tag)

    return scan


@scanner(messages="all")
def tagged_1(tag: str) -> Scanner[Transcript]:
    return tagged(tag)


@scanner(messages="all")
def Tagged(tag: str) -> Scanner[Transcript]:
    return tagged(tag)
"""

ELSEWHERE = """\
from inspect_scout import Result, Scanner, Transcript, scanner


@scanner(messages="all")
def tagged(tag: str) -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        return Result(value=f"elsewhere-{tag}")

    return scan
"""

OTHER_JOB = (
    "scanners:\n  other: {name: tagged, file: scanners.py, params: {tag: job}}\n"
)


@pytest.fixture(autouse=True)
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    Path("scanners.py").write_text(SCANNERS)
    Path("elsewhere.py").write_text(ELSEWHERE)
    Path("t1.csv").write_text("id,target\nt1,a\n")
    Path("t2.csv").write_text("id,target\nt2,a\n")
    asyncio.run(_add_transcripts())


async def _add_transcripts() -> None:
    message = ChatMessageUser(content="error, then timeout")

    async with transcripts_db("transcripts") as db:
        await db.insert(
            [Transcript(transcript_id=id, messages=[message]) for id in ("t1", "t2")]
        )


def _listed(*scanners: tuple[str, str]) -> str:
    return "scanners:\n" + "".join(
        f"  - {{name: {name}, file: scanners.py, params: {{tag: {tag}}}}}\n"
        for name, tag in scanners
    )


def _scan(project: str) -> Status:
    Path("scout.yaml").write_text(project)

    return scan(
        scanners={"other": grep_scanner("then")},
        transcripts=transcripts_from("transcripts"),
        scans="scans",
        max_processes=1,
        display="none",
    )


def _keyed(*scanners: tuple[str, str], file: str = "scanners.py") -> str:
    return "scanners:\n" + "".join(
        f"  {key}: {{name: tagged, file: {file}, params: {{tag: {tag}}}}}\n"
        for key, tag in scanners
    )


def _rescan(scanners: ScanJobConfig | dict[str, Scanner[Any]]) -> Status:
    return scan(
        scanners=scanners,
        transcripts=transcripts_from("transcripts"),
        scans="scans",
        max_processes=1,
        display="none",
    )


def _job_config(tags: Mapping[str, object]) -> ScanJobConfig:
    return ScanJobConfig.model_validate(
        {
            "scanners": {
                key: {"name": "tagged", "file": "scanners.py", "params": {"tag": tag}}
                for key, tag in tags.items()
            }
        }
    )


def _params(status: Status) -> dict[str, dict[str, object]]:
    return {name: spec.params for name, spec in status.spec.scanners.items()}


def _scan_with_cli(project: str, job: str = OTHER_JOB, *args: str) -> str:
    Path("scout.yaml").write_text(project)
    Path("job.yaml").write_text(job)

    options = ["-T", "transcripts", "--scans", "scans", "--max-processes", "1"]
    result = CliRunner().invoke(
        scout,
        ["scan", "job.yaml", *options, "--display", "none", *args],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    (scan_dir,) = Path("scans").iterdir()
    return str(scan_dir)


def _results(location: str) -> dict[str, str]:
    return {
        name: " ".join(sorted(df["transcript_id"] + "=" + df["value"]))
        for name, df in scan_results_df(location).scanners.items()
    }


def _validated(location: str) -> dict[str, str]:
    return {
        name: " ".join(df[df["validation_target"].notna()]["transcript_id"])
        for name, df in scan_results_df(location).scanners.items()
    }


def test_package_scanner_listed_twice() -> None:
    status = _scan(
        "scanners:\n"
        "  - {name: inspect_scout/grep_scanner, params: {pattern: error}}\n"
        "  - {name: inspect_scout/grep_scanner, params: {pattern: timeout}}\n"
    )

    patterns = {
        name: spec.params["pattern"] for name, spec in status.spec.scanners.items()
    }
    assert patterns == {
        "inspect_scout/grep_scanner_1": "error",
        "inspect_scout/grep_scanner_2": "timeout",
        "other": "then",
    }
    assert set(scan_results_df(status.location).scanners) == set(patterns)


@pytest.mark.parametrize(
    ("project", "job", "expected"),
    [
        pytest.param(
            _listed(("tagged", "a"), ("tagged", "b")),
            OTHER_JOB,
            {"tagged_1": "a", "tagged_2": "b", "other": "job"},
            id="twice",
        ),
        pytest.param(
            _listed(("tagged", "a"), ("tagged", "b"), ("tagged_1", "c")),
            OTHER_JOB,
            {"tagged_1": "c", "tagged_2": "a", "tagged_3": "b", "other": "job"},
            id="number-used-in-project",
        ),
        pytest.param(
            _listed(("tagged", "a"), ("tagged", "b")),
            _listed(("tagged", "c")),
            {"tagged": "c"},
            id="job-replaces-name",
        ),
        pytest.param(
            _listed(("tagged", "a"), ("tagged", "b"), ("tagged", "c")),
            _listed(("tagged", "d"), ("tagged", "e")),
            {
                "tagged_1": "d",
                "tagged_2": "e",
                "tagged_3": "a",
                "tagged_4": "b",
                "tagged_5": "c",
            },
            id="job-lists-it-twice-too",
        ),
        pytest.param(
            _listed(("tagged", "a"), ("tagged", "a")),
            "scanners:\n"
            "  tagged_1: {name: tagged, file: scanners.py, params: {tag: a}}\n",
            {"tagged_1": "a", "tagged_2": "a"},
            id="job-has-one-of-two-equal",
        ),
        pytest.param(
            _listed(("Tagged", "a"), ("Tagged", "b")),
            _listed(("tagged_1", "job")),
            {"tagged_1": "job", "Tagged_2": "a", "Tagged_3": "b"},
            id="names-that-differ-in-case",
        ),
        pytest.param(
            "scanners:\n  Tagged_1: {name: tagged, file: scanners.py, params: {tag: a}}\n",
            _listed(("tagged", "b"), ("tagged", "c")),
            {"Tagged_1": "a", "tagged_2": "b", "tagged_3": "c"},
            id="job-number-used-in-project-with-different-case",
        ),
        pytest.param(
            _listed(("Tagged", "a")),
            _listed(("tagged", "b")),
            {"Tagged": "a", "tagged_1": "b"},
            id="distinct-names-sharing-a-filename",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")),
            OTHER_JOB,
            {"Tagged": "a", "tagged_1": "b", "other": "job"},
            id="project-names-that-differ-only-in-case",
        ),
        pytest.param(
            _keyed(("tagged", "a"), ("TAGGED", "b")),
            OTHER_JOB,
            {"tagged": "a", "TAGGED_1": "b", "other": "job"},
            id="project-names-that-differ-only-in-case-upper-later",
        ),
        pytest.param(
            _keyed(("tagΣ", "a"), ("tagσ", "b")),
            OTHER_JOB,
            {"tagΣ": "a", "tagσ_1": "b", "other": "job"},
            id="project-names-that-differ-only-in-unicode-case",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")),
            _keyed(("tagged", "c")),
            {"Tagged_1": "a", "tagged": "c"},
            id="job-replaces-later-case-spelling",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")),
            _keyed(("Tagged", "c")),
            {"Tagged": "c", "tagged_1": "b"},
            id="job-replaces-first-case-spelling",
        ),
        pytest.param(
            _keyed(("Tagged", "a")),
            _keyed(("Tagged", "c"), ("tagged", "d")),
            {"Tagged": "c", "tagged_1": "d"},
            id="job-has-exact-name-and-case-alias",
        ),
        pytest.param(
            _keyed(("tagged", "a")),
            _keyed(("Tagged", "c"), ("tagged", "d")),
            {"tagged": "d", "tagged_1": "c"},
            id="job-has-lowercase-exact-name-and-case-alias",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")),
            _keyed(("tagged", "c"), ("TAGGED", "d")),
            {"Tagged_2": "a", "tagged": "c", "tagged_1": "d"},
            id="job-replaces-later-case-spelling-beside-an-alias",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")),
            _keyed(("tagged_1", "b"), file="elsewhere.py"),
            {"Tagged": "a", "tagged_1": "elsewhere-b", "tagged_2": "b"},
            id="job-scanner-from-another-file-named-like-a-numbered-one",
        ),
        pytest.param(
            _listed(("tagged", "a"), ("tagged", "b")),
            _keyed(("tagged_1", "a"), file="elsewhere.py"),
            {"tagged_1": "elsewhere-a", "tagged_2": "a", "tagged_3": "b"},
            id="job-scanner-from-another-file-named-like-a-listed-one",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b"), ("tagged/1", "c")),
            OTHER_JOB,
            {"Tagged": "a", "tagged_2": "b", "tagged/1": "c", "other": "job"},
            id="number-whose-results-path-another-name-uses",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b"), ("./tagged_1", "c")),
            OTHER_JOB,
            # Results are read back by file name, so `./tagged_1` reads as `tagged_1`.
            {"Tagged": "a", "tagged_2": "b", "tagged_1": "c", "other": "job"},
            id="number-whose-results-file-another-name-uses",
        ),
    ],
)
def test_listed_scanners(project: str, job: str, expected: dict[str, str]) -> None:
    results = _results(_scan_with_cli(project, job))

    assert results == {name: f"t1={tag} t2={tag}" for name, tag in expected.items()}
    assert len({name.casefold() for name in results}) == len(results)


@pytest.mark.parametrize(
    ("project", "job", "entries"),
    [
        (("a", "b"), {"Tagged": "c", "tagged": "d"}, ["Tagged", "tagged"]),
        (("a", "b"), {"TAGGED": "c", "Tagged": "d"}, ["Tagged", "TAGGED"]),
        (("1", "2"), {"Tagged": True, "tagged": 3}, ["Tagged", "tagged"]),
    ],
)
def test_job_replaces_both_case_spellings(
    project: tuple[str, str], job: dict[str, object], entries: list[str]
) -> None:
    Path("scout.yaml").write_text(
        _keyed(("Tagged", project[0]), ("tagged", project[1]))
    )

    with pytest.raises(PrerequisiteError, match=re.escape(f"entries {entries}")):
        _rescan(_job_config(job))


@pytest.mark.parametrize(
    ("project", "job", "expected"),
    [
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b"), ("tagged_1", "b")) + "worklist:\n"
            "  - {scanner: tagged, transcripts: [t1]}\n"
            "  - {scanner: tagged_1, transcripts: [t2]}\n",
            {"other": "job"},
            {"tagged_2": "t1=b", "tagged_1": "t2=b"},
            id="project-key-like-a-number",
        ),
        pytest.param(
            _listed(("tagged", "a"), ("tagged", "b")) + "worklist:\n"
            "  - {scanner: tagged_2, transcripts: [t1]}\n"
            "  - {scanner: tagged_9, transcripts: [t2]}\n",
            {"tagged_9": "b"},
            {"tagged_2": "t1=b", "tagged_9": "t2=b"},
            id="job-key-like-a-later-number",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")),
            {"tagged_1": "c", "tagged-1": "d"},
            {
                "Tagged": "t1=a t2=a",
                "tagged_1": "t1=b t2=b",
                "tagged_1_1": "t1=c t2=c",
                "tagged_1_2": "t1=d t2=d",
            },
            id="number-the-job-gave-up",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")) + "worklist:\n"
            "  - {scanner: tagged_1, transcripts: [t1]}\n",
            {"tagged_1": "c", "tagged-1": "d"},
            {"tagged_1": "t1=b"},
            id="number-the-job-gave-up-in-a-worklist",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")),
            {"tagged": "c", "TAGGED": "d"},
            {
                "Tagged_2": "t1=a t2=a",
                "tagged": "t1=c t2=c",
                "tagged_1": "t1=d t2=d",
            },
            id="exact-name-beside-an-alias",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b"), ("tagged/1", "c")),
            {"other": "job"},
            {
                "Tagged": "t1=a t2=a",
                "tagged_2": "t1=b t2=b",
                "tagged/1": "t1=c t2=c",
                "other": "t1=job t2=job",
            },
            id="number-whose-results-path-another-name-uses",
        ),
    ],
)
def test_scan_again_keeps_each_scanner_and_its_results(
    project: str, job: dict[str, str], expected: dict[str, str]
) -> None:
    Path("scout.yaml").write_text(project)
    first = _rescan(_job_config(job))
    again = _rescan(ScanJobConfig(scanners=first.spec.scanners))
    third = _rescan(ScanJobConfig(scanners=again.spec.scanners))

    assert [_results(status.location) for status in (first, again, third)] == [
        expected
    ] * 3
    assert _params(again) == _params(first)
    assert _params(third) == _params(first)


VERSIONED = """\
from pathlib import Path

from inspect_scout import Result, Scanner, Transcript, scanner

VERSION = int(Path("version.txt").read_text())


@scanner(messages="all", version=VERSION)
def tagged(tag: str) -> Scanner[Transcript]:
    async def scan(transcript: Transcript) -> Result:
        return Result(value=f"v{VERSION}-{tag}")

    return scan
"""


def test_job_scanner_from_an_earlier_version_of_a_project_scanner() -> None:
    Path("versioned.py").write_text(VERSIONED)
    Path("version.txt").write_text("1")
    earlier = scanners_from_spec_dict(
        {
            "tagged_1": ScannerSpec(
                name="tagged", file="versioned.py", params={"tag": "a"}
            )
        }
    )
    Path("version.txt").write_text("2")
    Path("scout.yaml").write_text(
        "scanners:\n"
        "  - {name: tagged, file: versioned.py, params: {tag: a}}\n"
        "  - {name: tagged, file: versioned.py, params: {tag: b}}\n"
    )

    status = _rescan(earlier)

    assert _results(status.location) == {
        "tagged_1": "t1=v1-a t2=v1-a",
        "tagged_2": "t1=v2-a t2=v2-a",
        "tagged_3": "t1=v2-b t2=v2-b",
    }


GAVE_UP_JOB = {"tagged_1": "c", "tagged-1": "d"}


@pytest.mark.parametrize("source", ["cli", "scan", "scan-job-config"])
def test_validation_entry_for_the_number_the_job_gave_up(source: str) -> None:
    project = _keyed(("Tagged", "a"), ("tagged", "b"))
    if source == "cli":
        location = _scan_with_cli(
            project,
            "scanners:\n"
            "  tagged_1: {name: tagged, file: scanners.py, params: {tag: c}}\n"
            "  tagged-1: {name: tagged, file: scanners.py, params: {tag: d}}\n",
            "-V",
            "tagged:t1.csv",
        )
    else:
        Path("scout.yaml").write_text(project)
        job = _job_config(GAVE_UP_JOB)
        if source == "scan-job-config":
            job.validation = {"tagged": "t1.csv"}
        location = scan(
            scanners=job,
            transcripts=transcripts_from("transcripts"),
            scans="scans",
            max_processes=1,
            display="none",
            validation={"tagged": "t1.csv"} if source == "scan" else None,
        ).location

    assert _validated(location) == {
        "Tagged": "",
        "tagged_1": "t1",
        "tagged_1_1": "",
        "tagged_1_2": "",
    }


THREE_LISTED = _listed(("tagged", "a"), ("tagged", "b"), ("tagged", "c"))
VALIDATED = {"tagged_1": "t1", "tagged_2": "t1", "tagged_3": "t2", "other": ""}


def test_worklist_entry_for_listed_name() -> None:
    location = _scan_with_cli(
        THREE_LISTED + "worklist:\n"
        "  - {scanner: tagged_3, transcripts: [t2]}\n"
        "  - {scanner: tagged, transcripts: [t1]}\n"
    )

    assert _results(location) == {
        "tagged_1": "t1=a",
        "tagged_2": "t1=b",
        "tagged_3": "t2=c",
    }


def test_project_validation_entry_for_listed_name() -> None:
    status = _scan(THREE_LISTED + "validation: {tagged_3: t2.csv, tagged: t1.csv}\n")

    assert _validated(status.location) == VALIDATED


def test_cli_validation_entry_for_listed_name() -> None:
    location = _scan_with_cli(
        THREE_LISTED, OTHER_JOB, "-V", "tagged_3:t2.csv", "-V", "tagged:t1.csv"
    )

    assert _validated(location) == VALIDATED


@pytest.mark.parametrize(
    ("job_scanner", "expected", "job_validated"),
    [
        pytest.param(
            "{name: tagged, file: scanners.py, params: {tag: a}}",
            {"tagged_1": "t1=a t2=a", "tagged_2": "t1=b t2=b"},
            "t1",
            id="same-scanner",
        ),
        pytest.param(
            "{name: tagged, file: scanners.py, params: {tag: job}}",
            {
                "tagged_1": "t1=job t2=job",
                "tagged_2": "t1=a t2=a",
                "tagged_3": "t1=b t2=b",
            },
            "",
            id="different-params",
        ),
        pytest.param(
            "{name: tagged_1, file: scanners.py, params: {tag: a}}",
            {
                "tagged_1": "t1=a t2=a",
                "tagged_2": "t1=a t2=a",
                "tagged_3": "t1=b t2=b",
            },
            "",
            id="different-scanner",
        ),
    ],
)
def test_job_scanner_named_like_a_numbered_one(
    job_scanner: str, expected: dict[str, str], job_validated: str
) -> None:
    location = _scan_with_cli(
        _listed(("tagged", "a"), ("tagged", "b")) + "validation: {tagged: t1.csv}\n",
        f"scanners:\n  tagged_1: {job_scanner}\n",
    )

    assert _results(location) == expected
    assert _validated(location) == {
        **dict.fromkeys(expected, "t1"),
        "tagged_1": job_validated,
    }


def test_job_entry_for_a_scanner_the_project_lists_too() -> None:
    location = _scan_with_cli(
        _listed(("tagged", "a"), ("tagged", "b")) + "validation: {tagged: t1.csv}\n",
        "scanners:\n"
        "  Tagged-1: {name: tagged, file: scanners.py, params: {tag: a}}\n"
        "validation: {Tagged-1: t2.csv}\n",
    )

    assert _validated(location) == {
        "tagged_1": "t2",
        "tagged_2": "t1",
        "tagged_3": "t1",
    }


@pytest.mark.parametrize(
    "project",
    [
        THREE_LISTED,
        _listed(("Tagged", "a")),
        "scanners:\n"
        "  tag-a: {name: tagged, file: scanners.py, params: {tag: a}}\n"
        "  tag_a: {name: tagged, file: scanners.py, params: {tag: b}}\n",
        "scanners:\n  - {name: inspect_scout/grep_scanner, params: {pattern: error}}\n",
        "scanners:\n"
        "  - {name: inspect_scout/grep_scanner, params: {pattern: error}}\n"
        "  - {name: inspect_scout/grep_scanner, params: {pattern: timeout}}\n",
        _keyed(("Tagged", "a"), ("tagged", "b")),
        _keyed(("tagged", "a"), ("TAGGED", "b")),
    ],
    ids=[
        "listed",
        "mixed-case",
        "same-safe-form",
        "package",
        "package-listed-twice",
        "differ-only-in-case",
        "differ-only-in-case-upper-later",
    ],
)
def test_scan_again_from_an_earlier_spec(project: str) -> None:
    first = _scan(project)
    again = _rescan(ScanJobConfig(scanners=first.spec.scanners))
    third = _rescan(ScanJobConfig(scanners=again.spec.scanners))

    assert _params(again) == _params(first)
    assert _params(third) == _params(first)


@pytest.mark.parametrize(
    ("project", "spec", "expected"),
    [
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")),
            {"Tagged": "a", "tagged": "b"},
            {"Tagged": "a", "tagged_1": "b"},
            id="names-that-differ-only-in-case",
        ),
        pytest.param(
            _keyed(("Tagged", "a"), ("tagged", "b")),
            {"Tagged": "a", "tagged": "b", "tagged_1": "a", "tagged_2": "b"},
            {"Tagged": "a", "tagged_1": "a", "tagged_2": "b"},
            id="names-that-differ-only-in-case-after-a-replay",
        ),
        pytest.param(
            _keyed(("Tagged", "a")),
            {"Tagged": "a", "tagged": "a"},
            {"Tagged": "a", "tagged_1": "a"},
            id="case-alias-of-a-project-name",
        ),
    ],
)
def test_scan_again_from_a_spec_written_before_case_numbering(
    project: str, spec: dict[str, str], expected: dict[str, str]
) -> None:
    Path("scout.yaml").write_text(project)
    job = _job_config(spec)

    again = _rescan(job)
    third = _rescan(ScanJobConfig(scanners=again.spec.scanners))

    expected_params = {name: {"tag": tag} for name, tag in expected.items()}
    assert _params(again) == expected_params
    assert _params(third) == expected_params
