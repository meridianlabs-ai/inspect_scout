"""Build the static-bundle conformance fixture.

Each engine directory holds a bundle's catalogs (``api/``), a matrix of
listing and distinct requests (``cases.json.zst``), and what the live
``scout view`` API returned for each (``expected.json.zst``). The viewer's
static API runs the same cases against the same catalogs and must return
the same results (ts-mono, ``apps/scout/src/api/static-http``).

Regenerate with::

    .venv/bin/python -m tests.view.static_conformance.generate [OUT_DIR]

``OUT_DIR`` defaults to the ``fixture`` directory beside this file. Copy the
result into ts-mono after regenerating.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import anyio
import zstandard
from fastapi.testclient import TestClient
from inspect_ai._util.path import chdir
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_ai.model._model_config import ModelConfig
from inspect_scout._recorder.summary import Summary
from inspect_scout._scanspec import ScannerSpec, ScanSpec
from inspect_scout._transcript.types import Transcript
from inspect_scout._view._api_v2 import v2_api_app
from inspect_scout._view._bundle import bundle_view
from inspect_scout._view.types import ViewConfig

FIXTURE_DIR = Path(__file__).parent / "fixture"
LOGS_DIR = Path(__file__).parent.parent.parent / "recorder" / "logs"

# Paths inside the fixture are written under this root, so the fixture
# doesn't depend on where it was built.
ROOT = "/scout-conformance"
GENERATED_AT = "2026-01-01T00:00:00+00:00"
PARQUET_FILE_NAME = re.compile(r"transcripts_\d{8}T\d{6}_[0-9a-f]+\.parquet")

# Small shards, so default-order paging crosses shard boundaries.
SHARD_SIZE = 16
PAGE_LIMIT = 7
ALL_ROWS = 10_000  # one page holding every row

Case = dict[str, Any]

# Cases the live API rejected (non-200), by engine; reported, not recorded.
SKIPPED: list[tuple[str, Case]] = []


@dataclass(frozen=True)
class Kind:
    """A catalog the viewer lists: what to query and how."""

    name: str  # "transcripts" | "scans"
    id_column: str
    columns: list[str]  # columns the matrix filters, sorts and lists
    order_columns: list[str]


TRANSCRIPTS = Kind(
    name="transcripts",
    id_column="transcript_id",
    columns=[
        "date",
        "model",
        "score",
        "task_set",
        "task_id",
        "success",
        "total_tokens",
        "total_time",
        "agent_args",
        "error",
    ],
    order_columns=["date", "model", "score", "total_tokens", "task_id"],
)
SCANS = Kind(
    name="scans",
    id_column="scan_id",
    columns=[
        "timestamp",
        "scan_name",
        "model",
        "status",
        "tags",
        "scanners",
        "total_results",
    ],
    order_columns=["timestamp", "scan_name", "model", "total_results"],
)

# Operands beyond the catalog's own values: number-like and boolean-like
# text, unicode case, LIKE wildcards and escapes, date spellings.
EXTRA_OPERANDS: list[Any] = [
    "1",
    "1.0",
    "10",
    "0x10",
    "true",
    "é",
    "É",
    "",
    "2025-01-01T00:00:00.000Z",
    "2025-01-01T00:00:00+00:00",
    0,
    1,
    1.5,
    True,
    False,
]
LIKE_PATTERNS = [
    "%",
    "%é%",
    "%É%",
    "%1.0%",
    "%10",
    "%: %",
    '%"k"%',
    "%\\_%",
    "%\\%%",
    "_",
    "%\n%",
    "%2025-01-01%",
    "%+00:00",
    "%Z",
    "%claude%",
    "%CLAUDE%",
]


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else FIXTURE_DIR
    if out.exists():
        shutil.rmtree(out)
    with tempfile.TemporaryDirectory() as work:
        anyio.run(build_fixture, out, Path(work))
    print(f"Wrote {out}")
    for engine, case in SKIPPED:
        print(f"live API rejected ({engine}): {json.dumps(case, ensure_ascii=False)}")


async def build_fixture(out: Path, work: Path, sample: int = 1) -> None:
    """Write the fixture for every engine into ``out``.

    Args:
        out: Directory to write the fixture to.
        work: Scratch directory for the projects and bundles.
        sample: Run only every ``sample``-th case against the live API. Case
            ids don't depend on it, so a sampled fixture is a subset of the
            full one.
    """
    for name, populate in ENGINES.items():
        project = work / name / "project"
        await populate(project)
        await _build_engine(
            project, work / name / "bundle", out / name, str(work), sample
        )


async def _build_engine(
    project: Path, bundle: Path, out: Path, work_root: str, sample: int
) -> None:
    with chdir(str(project)):
        await bundle_view(config=ViewConfig(), output_dir=bundle, shard_size=SHARD_SIZE)
        _copy_catalogs(bundle / "api", out / "api", work_root)

        manifest = json.loads((bundle / "api" / "manifest.json").read_text())
        client = TestClient(v2_api_app(), raise_server_exceptions=False)
        cases: list[Case] = []
        expected: dict[str, Any] = {}
        for kind in (TRANSCRIPTS, SCANS):
            section = manifest.get(kind.name)
            if section is None or section["row_count"] == 0:
                continue
            directory = _local_dir(project, kind)
            rows = _catalog_rows(bundle / "api", section)
            for index, case in enumerate(_cases(kind, rows)):
                if index % sample:
                    continue
                case = {"id": f"{kind.name[0]}-{index:04d}", **case}
                result = _run_live(client, kind, directory, case)
                if result is None:
                    SKIPPED.append((out.name, case))
                    continue
                cases.append(case)
                expected[case["id"]] = result

    _write_json_zst(out / "cases.json.zst", cases)
    _write_json_zst(out / "expected.json.zst", expected)


def _write_json_zst(path: Path, value: object) -> None:
    text = json.dumps(value, indent=1, ensure_ascii=False)
    path.write_bytes(zstandard.ZstdCompressor(level=19).compress(text.encode()))


def _local_dir(project: Path, kind: Kind) -> str:
    return str(project / kind.name)


# ---- catalogs --------------------------------------------------------------


def _copy_catalogs(src: Path, dst: Path, work_root: str) -> None:
    """Copy a bundle's catalogs, leaving out per-item files.

    Paths under the build directory and the home directory are rewritten
    under ``ROOT``, and parquet file names (which carry the write time) to
    one fixed name.
    """
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        # scanners.json lists whatever scanners the process has registered.
        if path.is_dir() or "items" in rel.parts or rel.name == "scanners.json":
            continue
        data = path.read_bytes()
        if path.suffix == ".zst":
            data = _decompress(data)
        text = data.decode()
        for spelling in (work_root, quote(work_root)):
            text = text.replace(spelling, ROOT)
        text = PARQUET_FILE_NAME.sub("transcripts_fixture.parquet", text)
        if rel.as_posix() == "manifest.json":
            manifest = json.loads(text)
            manifest["generated_at"] = GENERATED_AT
            text = json.dumps(manifest, indent=2)
        elif rel.as_posix() == "config.json":
            config = json.loads(text)
            config["home_dir"] = f"file://{ROOT}/home"
            text = json.dumps(config, indent=2)
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".zst":
            target.write_bytes(zstandard.ZstdCompressor().compress(text.encode()))
        else:
            target.write_text(text)


def _catalog_rows(api: Path, section: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for shard in section["shards"]:
        rows.extend(json.loads(_decompress((api / shard["path"]).read_bytes())))
    return rows


def _decompress(data: bytes) -> bytes:
    return zstandard.ZstdDecompressor().stream_reader(data).read()


# ---- cases -----------------------------------------------------------------


def _cases(kind: Kind, rows: list[dict[str, Any]]) -> Iterator[Case]:
    """The request matrix for one catalog, built from its own values."""
    # Every listing is paginated, as the viewer's grids are: without
    # pagination the server applies no order at all, not even order_by.
    yield {"kind": kind.name, "request": {"pagination": _page(ALL_ROWS)}}
    yield {"kind": kind.name, "request": {"pagination": _page()}}

    for column in kind.order_columns:
        for direction in ("ASC", "DESC"):
            order = [{"column": column, "direction": direction}]
            yield {
                "kind": kind.name,
                "request": {"order_by": order, "pagination": _page()},
            }

    for column in kind.columns:
        values = _operands(rows, column)
        for condition in _conditions(column, values):
            yield {
                "kind": kind.name,
                "request": {"filter": condition, "pagination": _page(ALL_ROWS)},
            }
        yield {"kind": kind.name, "distinct": {"column": column, "filter": None}}

    # Filters combined with paging, and with distinct values.
    for column in kind.columns[:3]:
        not_null = _cond(column, "IS NOT NULL", None)
        yield {
            "kind": kind.name,
            "request": {"filter": not_null, "pagination": _page()},
        }
        for other in kind.columns:
            if other != column:
                yield {
                    "kind": kind.name,
                    "distinct": {"column": other, "filter": not_null},
                }


def _page(limit: int = PAGE_LIMIT) -> dict[str, Any]:
    return {"limit": limit, "cursor": None, "direction": "forward"}


def _operands(rows: list[dict[str, Any]], column: str) -> list[Any]:
    """A deterministic sample of a column's scalar values, plus extras."""
    seen: dict[str, Any] = {}
    for row in rows:
        value = row.get(column)
        if value is None or isinstance(value, (dict, list)):
            continue
        seen.setdefault(json.dumps(value), value)
    sample = [seen[key] for key in sorted(seen)]
    step = max(1, len(sample) // 6)
    return [*sample[::step][:6], *EXTRA_OPERANDS]


def _conditions(column: str, values: list[Any]) -> Iterator[dict[str, Any]]:
    for value in values:
        for operator in ("=", "!=", "<", "<=", ">", ">="):
            yield _cond(column, operator, value)
    for pattern in LIKE_PATTERNS:
        for operator in ("LIKE", "NOT LIKE", "ILIKE", "NOT ILIKE"):
            yield _cond(column, operator, pattern)
    for operator in ("IS NULL", "IS NOT NULL"):
        yield _cond(column, operator, None)
    for operator in ("IN", "NOT IN"):
        yield _cond(column, operator, values[:2])
        yield _cond(column, operator, [values[0], None])
        yield _cond(column, operator, [])
    if len(values) >= 2:
        low, high = values[0], values[1]
        for operator in ("BETWEEN", "NOT BETWEEN"):
            yield _cond(column, operator, [low, high])
    # Three-valued logic: NOT and OR over a comparison that can be unknown.
    first = _cond(column, "=", values[0])
    yield _compound("NOT", first, None)
    yield _compound("OR", first, _cond(column, "IS NULL", None))
    yield _compound(
        "AND", _cond(column, "IS NOT NULL", None), _compound("NOT", first, None)
    )


def _cond(column: str, operator: str, right: Any) -> dict[str, Any]:
    return {"left": column, "operator": operator, "right": right, "is_compound": False}


def _compound(
    operator: str, left: dict[str, Any], right: dict[str, Any] | None
) -> dict[str, Any]:
    return {"left": left, "operator": operator, "right": right, "is_compound": True}


# ---- live results ----------------------------------------------------------


def _run_live(
    client: TestClient, kind: Kind, directory: str, case: Case
) -> dict[str, Any] | None:
    """What the live API returns for a case; None if it rejects the request."""
    base = f"/{kind.name}/{_b64(directory)}"
    if "distinct" in case:
        response = client.post(f"{base}/distinct", json=case["distinct"])
        if response.status_code != 200:
            return None
        return {"values": response.json()}

    request = dict(case["request"])
    pages: list[list[Any]] = []
    total_count: int | None = None
    while True:
        response = client.post(base, json=request)
        if response.status_code != 200:
            return None
        body = response.json()
        total_count = body["total_count"]
        pages.append([item[kind.id_column] for item in body["items"]])
        cursor = body.get("next_cursor")
        if cursor is None:
            break
        request["pagination"] = {**request["pagination"], "cursor": cursor}
    return {"pages": pages, "total_count": total_count}


def _b64(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).rstrip(b"=").decode()


# ---- projects --------------------------------------------------------------


async def _eval_logs_project(project: Path) -> None:
    """Real eval logs (the SQLite transcript index) and hand-made scans."""
    shutil.copytree(LOGS_DIR, project / "transcripts")
    _write_scans(project / "scans")


async def _parquet_project(project: Path) -> None:
    """A parquet transcript database (DuckDB) holding edge-case values."""
    from inspect_scout import transcripts_db

    project.mkdir(parents=True)
    async with transcripts_db(str(project / "transcripts")) as db:
        await db.insert(_edge_transcripts())


DATES: list[str | None] = [
    "2025-01-01T00:00:00+00:00",
    "2025-01-01T00:00:00Z",
    "2025-01-01T00:00:00.000Z",
    "2025-01-01T05:00:00+05:00",
    "2024-12-31T19:00:00-05:00",
    "2025-01-01 00:00:00+00:00",
    None,
    "2025-06-15T12:30:00+00:00",
]
MODELS: list[str | None] = [
    "claude-3",
    "Claude-É",
    "claude-é",
    "gpt-4o",
    "\U0001f600x",
    "～",
    None,
    "multi\nline",
    "50%_off\\",
    "",
]
SCORES: list[Any] = [
    None,
    0,
    1,
    1.0,
    10.0,
    1e-7,
    1e20,
    -2.5,
    True,
    False,
    "1",
    "C",
    "I",
    "0x10",
    "true",
    {"k": "é"},
    {"temperature": 0.5},
]
AGENT_ARGS: list[dict[str, Any] | None] = [
    None,
    {"temperature": 0.5},
    {"k": "é"},
    {"a": [1, 2], "b": None},
    {},
]


def _edge_transcripts() -> list[Transcript]:
    return [
        Transcript(
            transcript_id=f"t{i:03d}",
            source_type="test",
            source_id=f"source-{i % 3}",
            source_uri=f"test://{i}",
            date=DATES[i % len(DATES)],
            task_set=["alpha", "beta", None, "Ünïcode"][i % 4],
            task_id=str(i % 9) if i % 5 else None,
            model=MODELS[i % len(MODELS)],
            score=SCORES[i % len(SCORES)],
            agent_args=AGENT_ARGS[i % len(AGENT_ARGS)],
            success=[True, False, None][i % 3],
            total_tokens=None if i % 7 == 0 else (i * 37) % 500,
            total_time=None if i % 6 == 0 else [0.5, 1.0, 1e-7, 12.25][i % 4],
            error=None if i % 4 else f"error {i}",
            messages=[ChatMessageUser(content=f"message {i}")],
            events=[],
        )
        for i in range(60)
    ]


def _write_scans(scans: Path) -> None:
    """Scans with edge-case names, models, tags and timestamps."""
    utc = timezone.utc
    base = datetime(2025, 1, 1, tzinfo=utc)
    timestamps = [
        base,
        base,
        base + timedelta(seconds=1),
        datetime(2025, 1, 1, 5, tzinfo=timezone(timedelta(hours=5))),
        datetime(2024, 12, 31, 19, tzinfo=timezone(timedelta(hours=-5))),
        base + timedelta(days=30, microseconds=500),
    ]
    names = ["alpha", "Ålpha", "beta", "beta", "~tilde", "\U0001f600"]
    models = [None, "mockllm/model", "openai/gpt-4o", "anthropic/Claude-É"]
    tag_sets = [[], ["x"], ["x", "y"], ["É"]]
    scanner_sets = [["refusal"], ["refusal", "deception"], ["deception"]]
    for i in range(12):
        scanners = scanner_sets[i % 3]
        model = models[i % len(models)]
        spec = ScanSpec(
            scan_id=f"scan-{i:03d}",
            scan_name=names[i % len(names)],
            timestamp=timestamps[i % len(timestamps)],
            model=ModelConfig(model=model) if model else None,
            tags=tag_sets[i % len(tag_sets)],
            scanners={s: ScannerSpec(name=s) for s in scanners},
        )
        scan_dir = scans / ("nested" if i % 2 else "") / f"scan_id={spec.scan_id}"
        scan_dir.mkdir(parents=True)
        # ScanSpec serializes timestamps in the local time zone; keep each
        # one's own offset so the fixture doesn't depend on the machine.
        spec_json = json.loads(spec.model_dump_json())
        spec_json["timestamp"] = spec.timestamp.isoformat()
        (scan_dir / "_scan.json").write_text(json.dumps(spec_json))
        summary = Summary(scanners=scanners)
        summary.complete = i % 4 != 0
        (scan_dir / "_summary.json").write_text(summary.model_dump_json())


ENGINES: dict[str, Callable[[Path], Awaitable[None]]] = {
    "eval-logs": _eval_logs_project,
    "parquet": _parquet_project,
}


if __name__ == "__main__":
    main()
