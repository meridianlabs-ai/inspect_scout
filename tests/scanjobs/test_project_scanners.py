import asyncio
from pathlib import Path

import pytest
from click.testing import CliRunner
from inspect_ai.model import ChatMessageUser
from inspect_scout import (
    ScanJobConfig,
    Status,
    Transcript,
    grep_scanner,
    scan,
    scan_results_df,
    transcripts_db,
    transcripts_from,
)
from inspect_scout._cli.main import scout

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

OTHER_JOB = (
    "scanners:\n  other: {name: tagged, file: scanners.py, params: {tag: job}}\n"
)


@pytest.fixture(autouse=True)
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    Path("scanners.py").write_text(SCANNERS)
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
    ],
)
def test_listed_scanners(project: str, job: str, expected: dict[str, str]) -> None:
    results = _results(_scan_with_cli(project, job))

    assert results == {name: f"t1={tag} t2={tag}" for name, tag in expected.items()}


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


@pytest.mark.parametrize("pattern", ["error", "timeout"])
def test_replay_with_legacy_alias(pattern: str) -> None:
    first = _scan(
        "scanners:\n  - {name: inspect_scout/grep_scanner, params: {pattern: error}}\n"
    )
    saved = first.spec.scanners.copy()
    original = saved["inspect_scout/grep_scanner"]
    saved["inspect_scout_grep_scanner"] = original.model_copy(
        update={"params": {"pattern": pattern}}
    )
    again = scan(
        scanners=ScanJobConfig(scanners=saved),
        transcripts=transcripts_from("transcripts"),
        scans="scans",
        max_processes=1,
        display="none",
    )
    expected = first.spec.scanners if pattern == "error" else saved
    assert {name: spec.params for name, spec in again.spec.scanners.items()} == {
        name: spec.params for name, spec in expected.items()
    }


def test_case_colliding_project_names_survive_replay() -> None:
    status = _scan(
        "scanners:\n"
        "  Tagged: {name: tagged, file: scanners.py, params: {tag: a}}\n"
        "  tagged: {name: tagged, file: scanners.py, params: {tag: b}}\n"
    )
    expected = {name: spec.params for name, spec in status.spec.scanners.items()}
    assert set(expected) == {"Tagged_1", "tagged_2", "other"}
    saved = status.spec.scanners.copy()
    # Before numbering, a saved spec used the original project keys.
    saved["Tagged"] = saved.pop("Tagged_1")
    saved["tagged"] = saved.pop("tagged_2")
    for attempt in range(3):
        if attempt:
            status = scan(
                scanners=ScanJobConfig(scanners=saved),
                transcripts=transcripts_from("transcripts"),
                scans="scans",
                max_processes=1,
                display="none",
            )
            saved = status.spec.scanners
        actual = {name: spec.params for name, spec in status.spec.scanners.items()}
        assert actual == expected
        results = scan_results_df(status.location).scanners
        assert sorted(
            list(df["value"]) for name, df in results.items() if name != "other"
        ) == [["a", "a"], ["b", "b"]]


@pytest.mark.parametrize(
    "project",
    [
        THREE_LISTED,
        _listed(("Tagged", "a")),
        "scanners:\n"
        "  tag-a: {name: tagged, file: scanners.py, params: {tag: a}}\n"
        "  tag_a: {name: tagged, file: scanners.py, params: {tag: b}}\n",
        "scanners:\n"
        "  tag-a: {name: tagged, file: scanners.py, params: {tag: a}}\n"
        "  tag_a: {name: tagged, file: scanners.py, params: {tag: a}}\n",
        "scanners:\n  - {name: inspect_scout/grep_scanner, params: {pattern: error}}\n",
        "scanners:\n"
        "  - {name: inspect_scout/grep_scanner, params: {pattern: error}}\n"
        "  - {name: inspect_scout/grep_scanner, params: {pattern: timeout}}\n",
    ],
    ids=[
        "listed",
        "mixed-case",
        "same-safe-form",
        "same-spec-distinct-project-keys",
        "package",
        "package-listed-twice",
    ],
)
def test_scan_again_from_an_earlier_spec(project: str) -> None:
    first = _scan(project)

    again = scan(
        scanners=ScanJobConfig(scanners=first.spec.scanners),
        transcripts=transcripts_from("transcripts"),
        scans="scans",
        max_processes=1,
        display="none",
    )

    assert {name: spec.params for name, spec in again.spec.scanners.items()} == {
        name: spec.params for name, spec in first.spec.scanners.items()
    }
