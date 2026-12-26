"""Shuffling treats 0 as a seed, False as off, and wins over `order_by()`."""

import asyncio
import hashlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from inspect_scout import (
    Result,
    ScanJob,
    Scanner,
    Transcript,
    Transcripts,
    scan,
    scanner,
    transcripts_db,
    transcripts_from,
)
from inspect_scout import columns as c
from inspect_scout._transcript.database.parquet.types import INDEX_DIR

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
    limit: int | None = LIMIT,
    **options: Any,
) -> list[str]:
    seen: list[str] = []
    status = scan(
        ScanJob(scanners=[order_probe(seen)], shuffle=job_shuffle),
        transcripts=transcripts,
        scans=str(tmp_path / "scans"),
        limit=limit,
        max_transcripts=1,
        max_processes=1,
        display="none",
        **options,
    )
    assert status.complete
    return seen


def _selected_ids(transcripts: Transcripts, limit: int | None = LIMIT) -> list[str]:
    if limit is not None:
        transcripts = transcripts.limit(limit)

    async def read() -> list[str]:
        async with transcripts.reader() as reader:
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


@pytest.mark.parametrize("limit", [None, LIMIT])
@pytest.mark.parametrize("shuffle,seed", [(0, 0), (42, 42), (None, 0)])
def test_scan_shuffle_parquet_without_index(
    tmp_path: Path, shuffle: int | None, seed: int, limit: int | None
) -> None:
    lake = tmp_path / "lake"
    lake.mkdir()
    ids = [f"t{i:03d}" for i in range(30)]
    for i in range(3):
        part = ids[i::3]
        messages = ['[{"role": "user", "content": "hi"}]'] * len(part)
        pq.write_table(
            pa.table({"transcript_id": part, "messages": messages}),
            lake / f"part-{i}.parquet",
        )
    expected = sorted(
        ids, key=lambda id: hashlib.sha256(f"{id}:{seed}".encode()).digest()
    )

    transcripts = transcripts_from(str(lake)).shuffle(shuffle)

    assert _scanned_ids(tmp_path, transcripts, limit=limit) == expected[:limit]


@pytest.fixture(scope="module")
def sources(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """The same transcripts as eval logs, and as parquet with and without an index."""
    root = tmp_path_factory.mktemp("sources")
    indexed, unindexed = root / "indexed", root / "unindexed"

    async def convert() -> None:
        async with transcripts_db(str(indexed)) as db:
            await db.insert(transcripts_from(LOGS_DIR))

    asyncio.run(convert())
    shutil.copytree(indexed, unindexed, ignore=shutil.ignore_patterns(INDEX_DIR))
    return {"logs": LOGS_DIR, "indexed": indexed, "unindexed": unindexed}


def _sorted(transcripts: Transcripts) -> Transcripts:
    return transcripts.order_by(c.model).order_by(c.transcript_id)


CHAINS: dict[str, Callable[[Transcripts, int], Transcripts]] = {
    "shuffle": lambda transcripts, seed: transcripts.shuffle(seed),
    "order_by-shuffle": lambda transcripts, seed: _sorted(transcripts).shuffle(seed),
    "shuffle-order_by": lambda transcripts, seed: _sorted(transcripts.shuffle(seed)),
}
SOURCES = ["logs", "indexed", "unindexed"]


@pytest.mark.parametrize("limit", [None, LIMIT])
@pytest.mark.parametrize("chain", CHAINS)
@pytest.mark.parametrize("seed", [0, 42])
def test_reader_shuffle_order_without_index(
    sources: dict[str, Path], seed: int, chain: str, limit: int | None
) -> None:
    """Every read without an index gives the sequence of the indexed read."""
    expected = _selected_ids(
        transcripts_from(str(sources["indexed"])).shuffle(seed), limit
    )
    transcripts = CHAINS[chain](transcripts_from(str(sources["unindexed"])), seed)

    reads = [_selected_ids(transcripts, limit) for _ in range(4)]

    assert len(expected) == (limit or 217)
    assert reads == [expected] * 4


@pytest.mark.parametrize("limit", [None, LIMIT])
@pytest.mark.parametrize("chain", ["order_by-shuffle", "shuffle-order_by"])
@pytest.mark.parametrize("source", SOURCES)
def test_reader_shuffle_takes_precedence_over_order_by(
    sources: dict[str, Path], source: str, chain: str, limit: int | None
) -> None:
    transcripts = transcripts_from(str(sources[source]))

    for seed in (0, 42):
        ids = _selected_ids(CHAINS[chain](transcripts, seed), limit)
        assert ids == _selected_ids(transcripts.shuffle(seed), limit)
    off = _selected_ids(CHAINS[chain](transcripts, False), limit)
    assert off == _selected_ids(_sorted(transcripts), limit)


@pytest.mark.parametrize("shuffle", [0, 42, False])
@pytest.mark.parametrize("chain", [None, "order_by-shuffle", "shuffle-order_by"])
@pytest.mark.parametrize("source", SOURCES)
def test_scan_shuffle_with_order_by(
    tmp_path: Path,
    sources: dict[str, Path],
    source: str,
    chain: str | None,
    shuffle: bool | int,
) -> None:
    """`shuffle` replaces the sort, and False keeps it."""
    transcripts = transcripts_from(str(sources[source]))
    by_model = _selected_ids(_sorted(transcripts))
    ordered = CHAINS[chain](transcripts, 7) if chain else _sorted(transcripts)

    ids = _scanned_ids(tmp_path, ordered, shuffle=shuffle)

    if shuffle is False:
        assert ids == by_model
    else:
        assert ids == _selected_ids(transcripts.shuffle(shuffle))
        assert ids != by_model


def test_scan_dry_run_shuffle_zero_with_order_by() -> None:
    transcripts = transcripts_from(LOGS_DIR)

    status = scan(
        [order_probe([])],
        transcripts=transcripts.order_by(c.model),
        shuffle=0,
        limit=LIMIT,
        dry_run=True,
        display="none",
    )

    assert status.spec.transcripts is not None
    ids = list(status.spec.transcripts.transcript_ids)
    assert ids == _selected_ids(transcripts.shuffle())
