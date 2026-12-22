import json
from pathlib import Path
from typing import Any

import anyio
import pytest
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import ChatMessageUser
from inspect_scout import (
    Result,
    ScanJob,
    Scanner,
    ScannerWork,
    Status,
    Transcript,
    ValidationCase,
    ValidationSet,
    scan,
    scan_results_df,
    scan_resume,
    scanner,
    transcripts_db,
    transcripts_from,
)
from pydantic import JsonValue

LONG = "x" * 54


@scanner(name="tagged", messages="all")
def tagged(tag: str, fail_until: str | None = None) -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> Result:
        if fail_until is not None and not Path(fail_until).exists():
            raise RuntimeError("Transient scanner failure")

        return Result(value=tag)

    return scan_transcript


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> str:
    location = str(tmp_path_factory.mktemp("names") / "transcripts")
    transcripts = [
        Transcript(transcript_id=name, messages=[ChatMessageUser(content=name)])
        for name in ("t0", "t1", "t2", "t3")
    ]

    async def insert() -> None:
        async with transcripts_db(location) as db:
            await db.insert(transcripts)

    anyio.run(insert)

    return location


def _scanners(
    names: list[str], fail_until: Path | None = None
) -> list[tuple[str, Scanner[Transcript]]]:
    marker = str(fail_until) if fail_until else None
    tags = ("first", "second", "third", "fourth")

    return [(name, tagged(tag, marker)) for name, tag in zip(names, tags, strict=False)]


def _scan(
    database: str,
    scans: Path,
    scanners: Any,
    worklist: dict[str, str] | None = None,
    **kwargs: Any,
) -> Status:
    entries = (
        [ScannerWork(scanner=name, transcripts=ids) for name, ids in _split(worklist)]
        if worklist is not None
        else None
    )

    return scan(
        scanners=scanners,
        transcripts=transcripts_from(database),
        worklist=entries,
        scans=str(scans),
        display="none",
        **kwargs,
    )


def _split(worklist: dict[str, str]) -> list[tuple[str, list[str]]]:
    return [(name, ids.split()) for name, ids in worklist.items()]


def _edit_stored_spec(status: Status, **changes: Any) -> None:
    spec_file = Path(status.location) / "_scan.json"
    spec = json.loads(spec_file.read_text())

    spec_file.write_text(json.dumps({**spec, **changes}))


def _results(status: Status) -> dict[str, str]:
    results: dict[str, str] = {}

    for name, frame in scan_results_df(status.location).scanners.items():
        found = frame[frame["scan_error"].isna()].sort_values("transcript_id")

        if not found.empty:
            tag = found["value"].iloc[0]
            results[name] = f"{tag}: {' '.join(found['transcript_id'])}"

    return results


def _validated(status: Status) -> dict[str, list[str]]:
    frames = scan_results_df(status.location).scanners

    return {
        name: list(frame[frame["validation_result"].notna()]["transcript_id"])
        for name, frame in frames.items()
    }


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        (["same", "same"], ["same_1", "same_2"]),
        (["count-hello", "count_hello"], ["count_hello_1", "count_hello_2"]),
        (["a_b", "a_b", "a_b_1"], ["a_b_2", "a_b_3", "a_b_1"]),
    ],
)
def test_colliding_names_keep_every_scanner(
    given: list[str], stored: list[str]
) -> None:
    scanners = _scanners(given)

    job = ScanJob(scanners=scanners)

    assert list(job.scanners) == stored
    assert list(job.scanners.values()) == [fn for _, fn in scanners]


@pytest.mark.parametrize(
    ("names", "worklist", "expected"),
    [
        pytest.param(
            ["Gave-Up"],
            {"Gave-Up": "t0 t1"},
            {"gave_up": "first: t0 t1"},
            id="given-name",
        ),
        pytest.param(
            ["count-hello", "count_hello"],
            {"count-hello": "t0 t1", "count_hello": "t2"},
            {"count_hello_1": "first: t0 t1", "count_hello_2": "second: t2"},
            id="names-that-collide",
        ),
        pytest.param(
            ["count-hello", "count_hello"],
            {"count_hello": "t2"},
            {"count_hello_2": "second: t2"},
            id="only-one-of-two-that-collide",
        ),
        pytest.param(
            ["a_b", "a-b", "a_b_1", "a-b-1"],
            {"a_b": "t0", "a-b": "t1", "a_b_1": "t2", "a-b-1": "t3"},
            {
                "a_b_2": "first: t0",
                "a_b_3": "second: t1",
                "a_b_1_1": "third: t2",
                "a_b_1_2": "fourth: t3",
            },
            id="names-that-look-like-suffixes",
        ),
        pytest.param(
            ["same", "same"],
            {"same": "t0"},
            {"same_1": "first: t0", "same_2": "second: t0"},
            id="given-name-two-scanners-share",
        ),
        pytest.param(
            ["a-b", "a.b"],
            {"a_b": "t0"},
            {"a_b_1": "first: t0", "a_b_2": "second: t0"},
            id="another-form-two-scanners-share",
        ),
        pytest.param(
            [f"{LONG}-one", f"{LONG}-two"],
            {f"{LONG}_": "t0"},
            {f"{LONG}__1": "first: t0", f"{LONG}__2": "second: t0"},
            id="shortened-name-two-scanners-share",
        ),
        pytest.param(
            ["same", "same"],
            {"same_1": "t0", "same_2": "t1"},
            {"same_1": "first: t0", "same_2": "second: t1"},
            id="stored-names",
        ),
        pytest.param(
            ["Same", "Same"],
            {"Same_1": "t0"},
            {"same_1": "first: t0"},
            id="another-form-of-a-stored-name",
        ),
        pytest.param(
            ["Gave-Up"],
            {"gave_up": "t0", "Gave-Up": "t1"},
            {"gave_up": "first: t0"},
            id="stored-name-beats-given-name",
        ),
        pytest.param(
            ["Gave-Up"],
            {"Gave-Up": "t0", "gave up": "t1"},
            {"gave_up": "first: t0"},
            id="given-name-beats-another-form",
        ),
        pytest.param(
            ["good"],
            {"good": "t0", "检查": "t1"},
            {"good": "first: t0"},
            id="unknown-name-that-cannot-be-stored",
        ),
    ],
)
def test_worklist_entries_reach_their_scanners(
    names: list[str],
    worklist: dict[str, str],
    expected: dict[str, str],
    database: str,
    tmp_path: Path,
) -> None:
    status = _scan(database, tmp_path, _scanners(names), worklist)

    assert _results(status) == expected


def test_empty_worklist_scans_nothing(database: str, tmp_path: Path) -> None:
    status = _scan(database, tmp_path, _scanners(["any"]), worklist={})

    assert _results(status) == {}


@pytest.mark.parametrize(
    ("project_name", "job_names", "entry", "expected"),
    [
        pytest.param(
            "Project-Key",
            ["other"],
            "Project-Key",
            {"Project-Key": "project: t0"},
            id="stored-as-written",
        ),
        pytest.param(
            "same",
            ["same", "same"],
            "same",
            {"same": "project: t0", "same_1": "first: t0", "same_2": "second: t0"},
            id="shared-with-the-job",
        ),
        pytest.param(
            "gave_up_1",
            ["Gave-Up", "gave-up"],
            "Gave-Up",
            {"gave_up_2": "first: t0"},
            id="job-numbers-around-it",
        ),
    ],
)
def test_project_worklist_reaches_project_and_job_scanners(
    project_name: str,
    job_names: list[str],
    entry: str,
    expected: dict[str, str],
    database: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = {
        "scanners": {project_name: {"name": "tagged", "params": {"tag": "project"}}},
        "worklist": [{"scanner": entry, "transcripts": ["t0"]}],
    }
    (tmp_path / "scout.yaml").write_text(json.dumps(project))
    monkeypatch.chdir(tmp_path)

    status = _scan(database, tmp_path / "scans", _scanners(job_names))

    assert _results(status) == expected


def test_job_numbers_around_a_project_scanner_name(
    database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = {"scanners": {"a_b_1": {"name": "tagged", "params": {"tag": "project"}}}}
    (tmp_path / "scout.yaml").write_text(json.dumps(project))
    monkeypatch.chdir(tmp_path)

    status = _scan(database, tmp_path / "scans", _scanners(["a-b", "a_b"]))

    assert _results(status) == {
        "a_b_1": "project: t0 t1 t2 t3",
        "a_b_2": "first: t0 t1 t2 t3",
        "a_b_3": "second: t0 t1 t2 t3",
    }


@pytest.mark.parametrize(
    ("names", "worklist", "older_worklist", "expected"),
    [
        pytest.param(
            ["count-hello", "count_hello"],
            {"count-hello": "t0 t1", "count_hello": "t2"},
            None,
            {"count_hello_1": "first: t0 t1", "count_hello_2": "second: t2"},
            id="this-version",
        ),
        pytest.param(
            ["gave_up"],
            {"gave_up": "t0 t1"},
            {"Gave-Up": "t0 t1"},
            {"gave_up": "first: t0 t1"},
            id="older-version",
        ),
        pytest.param(
            ["a_b"],
            {"a_b": "t2"},
            {"a_b": "t2", "a-b": "t0 t1"},
            {"a_b": "first: t2"},
            id="older-version-with-names-that-collide",
        ),
    ],
)
def test_resumed_worklist_reaches_its_scanners(
    names: list[str],
    worklist: dict[str, str],
    older_worklist: dict[str, str] | None,
    expected: dict[str, str],
    database: str,
    tmp_path: Path,
) -> None:
    marker = tmp_path / "marker"
    first = _scan(database, tmp_path / "scans", _scanners(names, marker), worklist)
    assert not first.complete

    if older_worklist is not None:
        entries = [
            {"scanner": name, "transcripts": ids}
            for name, ids in _split(older_worklist)
        ]
        _edit_stored_spec(first, worklist=entries)

    marker.touch()
    resumed = scan_resume(first.location, display="none")

    assert resumed.complete
    assert _results(resumed) == expected


@pytest.mark.parametrize("through_scan_job", [False, True])
@pytest.mark.parametrize(
    ("names", "entry", "expected"),
    [
        pytest.param(
            ["Count-Hello"], "Count-Hello", {"count_hello": ["t0"]}, id="given-name"
        ),
        pytest.param(
            ["count-hello", "count_hello"],
            "count_hello",
            {"count_hello_1": [], "count_hello_2": ["t0"]},
            id="names-that-collide",
        ),
    ],
)
def test_validation_reaches_its_scanner(
    names: list[str],
    entry: str,
    expected: dict[str, list[str]],
    through_scan_job: bool,
    database: str,
    tmp_path: Path,
) -> None:
    scanners = _scanners(names)
    validation = {entry: ValidationSet(cases=[ValidationCase(id="t0", target="first")])}

    if through_scan_job:
        job = ScanJob(scanners=scanners, validation=validation)
        status = _scan(database, tmp_path, job)
    else:
        status = _scan(database, tmp_path, scanners, validation=validation)

    assert _validated(status) == expected


@pytest.mark.parametrize(
    "stored_name",
    [
        pytest.param("count_hello", id="this-version"),
        pytest.param("Count-Hello", id="older-version"),
    ],
)
def test_resumed_validation_reaches_its_scanner(
    stored_name: str, database: str, tmp_path: Path
) -> None:
    async def equals(result: Result, target: JsonValue) -> bool:
        return result.value == target

    marker = tmp_path / "marker"
    cases = [ValidationCase(id="t0", target="first")]
    job = ScanJob(
        scanners=_scanners(["Count-Hello"], marker),
        validation={"Count-Hello": ValidationSet(cases=cases, predicate=equals)},
    )
    first = _scan(database, tmp_path / "scans", job)

    assert first.spec.validation is not None
    stored = first.spec.validation["count_hello"].model_dump(mode="json")
    _edit_stored_spec(first, validation={stored_name: stored})

    marker.touch()
    resumed = scan_resume(
        first.location, display="none", predicate_overrides={"Count-Hello": equals}
    )

    assert _validated(resumed) == {"count_hello": ["t0"]}


def test_resume_error_lists_usable_override_names(
    database: str, tmp_path: Path
) -> None:
    async def equals(result: Result, target: JsonValue) -> bool:
        return result.value == target

    marker = tmp_path / "marker"
    cases = [ValidationCase(id="t0", target="first")]
    job = ScanJob(
        scanners=_scanners(["Same", "Same"], marker),
        validation={"Same": ValidationSet(cases=cases, predicate=equals)},
    )
    first = _scan(database, tmp_path / "scans", job)
    marker.touch()

    with pytest.raises(PrerequisiteError, match="predicates: same_1, same_2$"):
        scan_resume(
            first.location, display="none", predicate_overrides={"Same": equals}
        )

    resumed = scan_resume(
        first.location,
        display="none",
        predicate_overrides={"same_1": equals, "same_2": equals},
    )

    assert _validated(resumed) == {"same_1": ["t0"], "same_2": ["t0"]}
