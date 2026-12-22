"""Expanded result rows match main's in every reader, except named changes.

`resultset_reader_parity_main.json` records what `main` (f688f04d) read for
each shape. To regenerate it, call `record()` from plain Python with main's
`src` first on `sys.path` (pytest's `pythonpath` setting puts this `src` first).
"""

import json
import math
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from typing import Any, Callable, NamedTuple

import pandas as pd
import pyarrow.parquet as pq
import pytest
from inspect_scout import (
    AnswerStructured,
    Result,
    Scanner,
    columns,
    scan,
    scan_results_batches,
    scan_results_df,
    scanner,
)
from inspect_scout._llm_scanner._reducer import aggregate_results
from inspect_scout._scanner.result import as_resultset
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript
from inspect_scout.aio import scan_results_batches_async, scan_results_df_async
from pydantic import BaseModel, JsonValue

LOGS_DIR = Path(__file__).parent.parent / "examples" / "scanner" / "logs"
EXPECTED = Path(__file__).parent / "resultset_reader_parity_main.json"

# read in this order (sorted by id)
_FIRST, _SECOND = "RPwen98ZVF6Dw9Aknws3Lz", "mTiLhkqVEN7PTKpDjLjeAi"

# name -> (value, declared type)
ITEMS: dict[str, tuple[JsonValue, str | None]] = {
    "true": (True, None),
    "x": ("x", None),
    "text5": ("5", None),
    "one": (1, None),
    "half": (0.5, None),
    "big53": (2**53 + 1, None),
    "big65": (2**65 + 1, None),
    "null": (None, None),
    "empty": ({}, None),
    "dict": ({"acc": 1}, None),
    "list": ([1, 2], None),
    "num_text5": ("5", "number"),
    "num_null": (None, "number"),
    "num_dict": ({"acc": 1}, "number"),
    "score5": (5, "score"),
    "category_x": ("x", "category"),
    "bool_list": ([True, False], "boolean"),
}
SCALARS = ("true", "x", "one", "half", "null")

# split: first transcript [a], second [b]; unsplit: both [a, b];
# joined: both the 991 join of segments [a] and [b]; scalar: first a, second [b]
LAYOUTS = ("split", "unsplit", "joined", "scalar")

READERS = (
    "df",
    "df_async",
    "batches_1",
    "batches_async_1",
    "batches_1024",
    "batches_async_1024",
)


Observation = dict[str, Any]


class Shape(NamedTuple):
    layout: str
    a: str
    b: str

    @property
    def key(self) -> str:
        return f"{self.layout}_{self.a}_{self.b}"


SHAPES = [
    Shape(layout, a, b)
    for layout in LAYOUTS
    for a in (SCALARS if layout == "scalar" else ITEMS)
    for b in ITEMS
]


class _Finding(BaseModel):
    label: str


def _result(name: str) -> Result:
    value, type = ITEMS[name]
    return Result(label=name, value=value, type=type)


@scanner(name="parity", messages="all")
def parity_scanner(layout: str, a: str, b: str) -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> Result | list[Result]:
        first = transcript.transcript_id == _FIRST
        match layout:
            case "split":
                return [_result(a if first else b)]
            case "unsplit":
                return [_result(a), _result(b)]
            case "joined":
                return await aggregate_results(
                    results=[
                        (None, as_resultset([_result(a)])),
                        (None, as_resultset([_result(b)])),
                    ],
                    timeline=False,
                    answer=AnswerStructured(type=list[_Finding]),
                    reducer=None,
                )
            case _:
                return _result(a) if first else [_result(b)]

    return scan_transcript


def _cell(v: Any) -> str:
    if isinstance(v, (list, dict)):
        return f"{type(v).__name__}:{json.dumps(v)}"
    if v is None or v is pd.NA or (isinstance(v, float) and math.isnan(v)):
        return "null"
    v = v.item() if hasattr(v, "item") else v
    return f"{type(v).__name__}:{v!r}"


def _observe(frames: list[pd.DataFrame] | Exception, repeat: int) -> Observation:
    """The value dtype and each distinct (label, value_type, value) row's count.

    Counts are per stored row: a reader of rows repeated `repeat` times
    divides by it.
    """
    try:
        if isinstance(frames, Exception):
            raise frames
        df = pd.concat(frames)
        cells = [
            json.dumps([label, value_type, _cell(value)])
            for label, value_type, value in zip(
                df["label"], df["value_type"], df["value"], strict=True
            )
        ]
    except Exception as ex:
        return {"error": type(ex).__name__}
    counts = Counter(cells)
    return {
        "dtype": str(df["value"].dtype),
        "rows": [[json.loads(cell), n // repeat] for cell, n in counts.items()],
    }


def _scan_shapes(tmp_path: Path, shapes: list[Shape]) -> str:
    status = scan(
        {shape.key: parity_scanner(*shape) for shape in shapes},
        transcripts=transcripts_from(LOGS_DIR).where(
            columns.transcript_id.in_([_FIRST, _SECOND])
        ),
        scans=str(tmp_path),
        max_processes=1,
        display="none",
    )
    return status.location


async def _read_batches(
    batches: Iterator[pd.DataFrame] | AsyncIterator[pd.DataFrame],
) -> list[pd.DataFrame] | Exception:
    try:
        if isinstance(batches, AsyncIterator):
            return [b async for b in batches]
        return list(batches)
    except Exception as ex:
        return ex


async def _observe_shape(
    location: str, name: str, frames: list[pd.DataFrame | Exception]
) -> dict[str, Observation]:
    """A shape's observation in each reader, given its whole-frame reads."""
    reads = [
        *frames,
        await _read_batches(scan_results_batches(location, name, batch_size=1)),
        await _read_batches(scan_results_batches_async(location, name, batch_size=1)),
    ]
    # each transcript's row repeated 1,024 times: every default-size batch is
    # one transcript's rows
    path = Path(location) / f"{name}.parquet"
    table = pq.read_table(path).sort_by("transcript_id")
    pq.write_table(
        table.take([i for i in range(len(table)) for _ in range(1024)]), path
    )
    reads.append(await _read_batches(scan_results_batches(location, name)))
    reads.append(await _read_batches(scan_results_batches_async(location, name)))
    return {
        reader: _observe(
            [read] if isinstance(read, pd.DataFrame) else read,
            1024 if reader.endswith("1024") else 1,
        )
        for reader, read in zip(READERS, reads, strict=True)
    }


async def _observe_all(
    location: str, shapes: list[Shape]
) -> dict[str, dict[str, Observation]]:
    """Each shape's observation in each reader."""
    results = scan_results_df(location).scanners
    results_async = (await scan_results_df_async(location)).scanners
    return {
        shape.key: await _observe_shape(
            location,
            shape.key,
            [_get(results, shape.key), _get(results_async, shape.key)],
        )
        for shape in shapes
    }


def _get(frames: Mapping[str, pd.DataFrame], name: str) -> pd.DataFrame | Exception:
    try:
        return frames[name]
    except Exception as ex:
        return ex


def _grouped(observed: dict[str, Observation]) -> list[list[Any]]:
    """[readers, observation] pairs, one per distinct observation."""
    groups: list[list[Any]] = []
    for reader, observation in observed.items():
        group = next((g for g in groups if g[1] == observation), None)
        if group:
            group[0].append(reader)
        else:
            groups.append([[reader], observation])
    return groups


def _ungrouped(groups: list[list[Any]]) -> dict[str, Observation]:
    return {reader: obs for readers, obs in groups for reader in readers}


async def record(tmp_path: Path, path: Path = EXPECTED) -> None:
    """Record observations (run with main's source first on the path)."""
    shapes = [shape for shape in SHAPES if shape.layout != "joined"]
    location = _scan_shapes(tmp_path, shapes)
    observed = await _observe_all(location, shapes)
    lines = [f"{json.dumps(k)}: {json.dumps(_grouped(v))}" for k, v in observed.items()]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n")


# Differences from main that this PR means, each a predicate on one difference.

Cell = tuple[str, str]
"""(value_type, value) as `_cell()` writes it."""


class CellDiff(NamedTuple):
    shape: Shape
    reader: str
    item: str
    main: Cell
    pr: Cell
    pr_frame: list[Cell]
    """The item's cells in the PR's whole frame."""


class FrameDiff(NamedTuple):
    shape: Shape
    reader: str
    main: Observation
    pr: Observation
    pr_frame: Observation
    """The PR's whole frame."""


class Change(NamedTuple):
    reason: str
    applies: Callable[[Any], bool]


def _stored(item: str) -> Cell:
    """The item as stored: its declared or inferred type and its value."""
    value, declared = ITEMS[item]
    inferred = next(
        (name for kind, name in _TYPE_NAMES if isinstance(value, kind)), "null"
    )
    return (declared or inferred, _cell(value))


_TYPE_NAMES: list[tuple[type, str]] = [
    (bool, "boolean"),
    (int, "number"),
    (float, "number"),
    (str, "string"),
    (list, "array"),
    (dict, "object"),
]


def _number(cell: str) -> int | float | None:
    kind, _, text = cell.partition(":")
    return int(text) if kind == "int" else float(text) if kind == "float" else None


def _same_number(a: Cell, b: Cell) -> bool:
    """Same type and the same number, held as an int or a float."""
    n = _number(a[1])
    return a[0] == b[0] and n is not None and n == _number(b[1])


def _rounded(rounded: Cell, exact: Cell) -> bool:
    """`rounded` holds `exact`'s integer rounded to float64."""
    n = _number(exact[1])
    return isinstance(n, int) and _kept(exact[1]) and _number(rounded[1]) == float(n)


def _null_only_batch(shape: Shape) -> bool:
    """Whether one transcript's resultset holds only a null finding."""
    match shape.layout:
        case "split":
            return _null(shape.a) or _null(shape.b)
        case "scalar":
            return _null(shape.b)
        case _:
            return False


def _batch(reader: str) -> bool:
    return reader.startswith("batches")


def _null(item: str) -> bool:
    return ITEMS[item][0] is None


def _kept(cell: str) -> bool:
    """A value main's cast or normalize lost: a list, a dict or an exact integer."""
    n = _number(cell)
    return cell.startswith(("list:", "dict:")) or (isinstance(n, int) and float(n) != n)


CELL_CHANGES: dict[str, Change] = {
    "null findings typed by their tag": Change(
        "main's whole frame read an omitted value as NaN and typed it number",
        lambda d: _null(d.item) and d.main[1] == "null" and d.pr == _stored(d.item),
    ),
    "empty dict kept": Change(
        "json_normalize makes no column for {}, so main read it as null",
        lambda d: d.item == "empty" and d.main[1] == "null" and d.pr == _stored(d.item),
    ),
    "lists and dicts tagged number kept": Change(
        "main's numeric cast coerced them to NaN",
        lambda d: (
            _kept(_stored(d.item)[1])
            and d.main[1] == "null"
            and d.pr == _stored(d.item)
        ),
    ),
    "integers float64 would round kept exact": Change(
        "main's numeric cast rounded integers past 2**53",
        lambda d: d.pr == _stored(d.item) and _rounded(d.main, d.pr),
    ),
    "int or float for the same number": Change(
        "beside a kept value the column is object, so a number keeps its "
        "stored int or its cast float",
        lambda d: _same_number(d.main, d.pr),
    ),
    "uncast beside an empty dict": Change(
        "main typed {} number, which made number-tagged values uniform and "
        "cast; as a dict it leaves the frame's types mixed, as any dict did "
        "on main",
        lambda d: (
            not _batch(d.reader)
            and "empty" in (d.shape.a, d.shape.b)
            and d.pr == _stored(d.item)
        ),
    ),
    "batches cast like the whole frame": Change(
        "main's batch readers skipped the cast when the file held a null "
        "finding, so batches disagreed with the whole frame (never by rounding)",
        lambda d: (
            _batch(d.reader)
            and d.main == _stored(d.item)
            and not _rounded(d.pr, d.main)
            and any(d.pr == c or _same_number(d.pr, c) for c in d.pr_frame)
        ),
    ),
}

FRAME_CHANGES: dict[str, Change] = {
    "a value column when no value is set": Change(
        "json_normalize makes no value column for null or {} values, so main "
        "raised KeyError",
        lambda d: (
            d.main.get("error") == "KeyError"
            and "rows" in d.pr
            and all(cell[2] in ("null", "dict:{}") for cell, _ in d.pr["rows"])
        ),
    ),
    "object column for kept values": Change(
        "a kept list, dict or exact integer makes the column object",
        lambda d: (
            "dtype" in d.main
            and d.pr["dtype"] == "object"
            and any(_kept(cell[2]) for cell, _ in d.pr["rows"])
        ),
    ),
    "batches take the whole frame's dtype": Change(
        "main's batch readers skipped the cast when the file held a null finding",
        lambda d: _batch(d.reader) and d.pr["dtype"] == d.pr_frame.get("dtype"),
    ),
    "a typed value column for a null-only batch": Change(
        "main's null-only batch had no value column, so concat inferred the "
        "dtype from the other batches alone",
        lambda d: _batch(d.reader) and _null_only_batch(d.shape),
    ),
}

JOIN = (
    "the 991 join: a split resultset scan stores one flat resultset, so it "
    "reads as main read the same findings from one call (the unsplit layout)"
)


def _cells(obs: Observation) -> dict[str, list[Cell]]:
    cells: dict[str, list[Cell]] = {}
    for (label, value_type, value), _ in obs.get("rows", []):
        cells.setdefault(label, []).append((value_type, value))
    return cells


def _explained(changes: dict[str, Change], diffs: list[Any]) -> str | None:
    """The first change that explains one of the diffs, if any."""
    return next(
        (name for name, c in changes.items() for d in diffs if c.applies(d)), None
    )


def _differences(
    shape: Shape, reader: str, main: Observation, pr: Observation, frame: Observation
) -> list[str]:
    """Each difference from main that no named change explains."""
    where = f"{shape.key} {reader}"
    if "error" in main or "error" in pr:
        diff = FrameDiff(shape, reader, main, pr, frame)
        if main == pr or _explained(FRAME_CHANGES, [diff]):
            return []
        return [f"{where} {main} -> {pr}"]

    unexplained: list[str] = []
    if sum(n for _, n in main["rows"]) != sum(n for _, n in pr["rows"]):
        unexplained.append(f"{where} row count")
    main_cells, pr_cells, frame_cells = _cells(main), _cells(pr), _cells(frame)
    for item, cells in pr_cells.items():
        olds = main_cells.get(item, [])
        for new in cells:
            diffs = [
                CellDiff(shape, reader, item, old, new, frame_cells.get(item, []))
                for old in olds
            ]
            if new not in olds and not _explained(CELL_CHANGES, diffs):
                unexplained.append(f"{where} {item} {olds} -> {new}")
    if set(main_cells) != set(pr_cells):
        unexplained.append(f"{where} labels {set(main_cells) ^ set(pr_cells)}")
    diff = FrameDiff(shape, reader, main, pr, frame)
    if main["dtype"] != pr["dtype"] and not _explained(FRAME_CHANGES, [diff]):
        unexplained.append(f"{where} dtype {main['dtype']} -> {pr['dtype']}")
    return unexplained


@pytest.mark.slow
@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_readers_match_main_except_named_changes(
    layout: str, tmp_path: Path
) -> None:
    """Every reader gives main's values and dtypes, except the named changes."""
    shapes = [shape for shape in SHAPES if shape.layout == layout]
    location = _scan_shapes(tmp_path, shapes)
    observed = await _observe_all(location, shapes)
    recorded = json.loads(EXPECTED.read_text())

    unexplained: list[str] = []
    for shape in shapes:
        # JOIN: compare with main's read of the same findings from one call
        base = shape._replace(layout="unsplit") if layout == "joined" else shape
        main = _ungrouped(recorded[base.key])
        for reader in READERS:
            unexplained += _differences(
                base,
                reader,
                main[reader],
                observed[shape.key][reader],
                observed[shape.key]["df"],
            )

    assert unexplained == []
