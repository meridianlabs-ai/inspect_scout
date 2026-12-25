"""The `shuffle` option of `scan()` treats 0 as a seed and False as off."""

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from inspect_scout import (
    Result,
    ScanJob,
    Scanner,
    Transcript,
    Transcripts,
    scan,
    scanner,
    transcripts_from,
)

LOGS_DIR = Path(__file__).resolve().parent.parent / "recorder" / "logs"
LIMIT = 10


@scanner(name="shuffle_order_probe", messages="all")
def order_probe(seen: list[str]) -> Scanner[Transcript]:
    async def run(transcript: Transcript) -> Result:
        seen.append(transcript.transcript_id)
        return Result(value=True)

    return run


def _scanned_ids(
    tmp_path: Path,
    transcripts: Transcripts,
    job_shuffle: bool | int | None = None,
    **options: Any,
) -> list[str]:
    seen: list[str] = []
    status = scan(
        ScanJob(scanners=[order_probe(seen)], shuffle=job_shuffle),
        transcripts=transcripts,
        scans=str(tmp_path / "scans"),
        limit=LIMIT,
        max_transcripts=1,
        max_processes=1,
        display="none",
        **options,
    )
    assert status.complete
    return seen


def _selected_ids(transcripts: Transcripts) -> list[str]:
    async def read() -> list[str]:
        async with transcripts.limit(LIMIT).reader() as reader:
            return [info.transcript_id async for info in reader.index()]

    return asyncio.run(read())


@pytest.mark.parametrize("seed", [0, 1, 42])
def test_scan_shuffle_seed(tmp_path: Path, seed: int) -> None:
    transcripts = transcripts_from(LOGS_DIR)

    ids = _scanned_ids(tmp_path, transcripts, shuffle=seed)

    assert ids == _selected_ids(transcripts.shuffle(seed))
    assert ids != _selected_ids(transcripts)


def test_scan_shuffle_zero_matches_default_shuffle(tmp_path: Path) -> None:
    transcripts = transcripts_from(LOGS_DIR)

    ids = _scanned_ids(tmp_path, transcripts, shuffle=0)

    assert ids == _selected_ids(transcripts.shuffle())


def test_scan_job_shuffle_zero(tmp_path: Path) -> None:
    transcripts = transcripts_from(LOGS_DIR)

    ids = _scanned_ids(tmp_path, transcripts, job_shuffle=0)

    assert ids == _selected_ids(transcripts.shuffle())
    assert ids != _selected_ids(transcripts)


def test_scan_project_shuffle_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    (tmp_path / "scout.yaml").write_text("shuffle: 0\n")
    transcripts = transcripts_from(LOGS_DIR)

    ids = _scanned_ids(tmp_path, transcripts)

    assert ids == _selected_ids(transcripts.shuffle())
    assert ids != _selected_ids(transcripts)


def test_scan_shuffle_true_uses_seed_one(tmp_path: Path) -> None:
    transcripts = transcripts_from(LOGS_DIR)

    ids = _scanned_ids(tmp_path, transcripts, shuffle=True)

    assert ids == _selected_ids(transcripts.shuffle(1))


@pytest.mark.parametrize(
    "options",
    [{}, {"shuffle": False}, {"job_shuffle": False}],
    ids=["unset", "false", "job-false"],
)
def test_scan_without_shuffle(tmp_path: Path, options: dict[str, Any]) -> None:
    transcripts = transcripts_from(LOGS_DIR)

    ids = _scanned_ids(tmp_path, transcripts, **options)

    assert ids == _selected_ids(transcripts)


@pytest.mark.parametrize(
    "options", [{"shuffle": False}, {"job_shuffle": False}], ids=["scan", "job"]
)
def test_scan_shuffle_false_overrides_shuffled_transcripts(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    transcripts = transcripts_from(LOGS_DIR)

    ids = _scanned_ids(tmp_path, transcripts.shuffle(42), **options)

    assert ids == _selected_ids(transcripts)
