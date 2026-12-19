"""Tests for scan_results_batches and streaming parquet reads."""

import json
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any, Literal

import pandas as pd
import pyarrow as pa
import pyarrow.fs as pafs
import pyarrow.parquet as pq
import pytest
from fsspec.implementations.local import LocalFileSystem  # type: ignore[import-untyped]
from inspect_scout import (
    HEAVY_COLUMNS,
    Result,
    Scanner,
    scan,
    scan_results_arrow,
    scan_results_batches,
    scan_results_df,
    scanner,
)
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript
from inspect_scout.aio import scan_results_batches_async

# Test data locations
LOGS_DIR = Path(__file__).parent.parent / "examples" / "scanner" / "logs"
FIXTURE_SCAN = (
    Path(__file__).parent / "recorder" / "scans" / "scan_id=JzvEPBFB4aVpCU93FFbiFT"
)


@scanner(name="resultset_scanner", messages="all")
def resultset_scanner_factory() -> Scanner[Transcript]:
    """Scanner that returns a resultset (expands across batch boundaries)."""

    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return [
            Result(label="deception", value=True, explanation="one"),
            Result(label="deception", value=False, explanation="two"),
            Result(label="misconfiguration", value="high", answer="HIGH"),
        ]

    return scan_transcript


@scanner(name="bool_scanner", messages="all")
def bool_scanner_factory() -> Scanner[Transcript]:
    """Scanner with uniform boolean value_type (casting applied)."""

    async def scan_transcript(transcript: Transcript) -> Result:
        return Result(value=len(transcript.messages) > 2)

    return scan_transcript


@scanner(name="mixed_scanner", messages="all")
def mixed_scanner_factory() -> Scanner[Transcript]:
    """Scanner with mixed value_type across transcripts (no casting)."""
    calls: list[int] = []

    async def scan_transcript(transcript: Transcript) -> Result:
        calls.append(1)
        if len(calls) % 2 == 1:
            return Result(value=True)
        else:
            return Result(value="a string")

    return scan_transcript


@scanner(name="segregated_resultset_scanner", messages="all")
def segregated_resultset_scanner_factory() -> Scanner[Transcript]:
    """Resultsets uniform within each transcript but mixed across the file.

    With batch_size=1 each batch's expanded value types are uniform while the
    file's are mixed, so a per-batch cast decision would diverge from the
    whole-file path (which leaves values uncast).
    """
    calls: list[int] = []

    async def scan_transcript(transcript: Transcript) -> list[Result]:
        calls.append(1)
        if len(calls) % 2 == 1:
            return [
                Result(label="a", value=True),
                Result(label="b", value=False),
            ]
        else:
            return [
                Result(label="a", value="high"),
                Result(label="b", value="low"),
            ]

    return scan_transcript


@scanner(name="uniform_resultset_scanner", messages="all")
def uniform_resultset_scanner_factory() -> Scanner[Transcript]:
    """Resultsets with uniformly numeric values (cast applies across batches)."""

    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return [Result(label="a", value=1.5), Result(label="b", value=2)]

    return scan_transcript


@scanner(name="dict_value_resultset_scanner", messages="all")
def dict_value_resultset_scanner_factory() -> Scanner[Transcript]:
    """Resultsets mixing dict-valued and scalar-valued results.

    `pd.json_normalize()` flattens the dict value into `value.*` columns and
    leaves the dict row's own `value` NA, which (NaN being a float) would be
    inferred as "number" and make the expanded types look uniformly numeric.
    Expansion reads the value from the parsed Result instead, so the dict
    survives as "object" and the mixed types leave the column uncast.
    """

    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return [
            Result(label="a", value={"confidence": 0.9}),
            Result(label="b", value=5),
        ]

    return scan_transcript


@pytest.fixture(scope="module")
def scan_location() -> Iterator[str]:
    """Run a single scan with all test scanners over two transcripts."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[
                resultset_scanner_factory(),
                bool_scanner_factory(),
                mixed_scanner_factory(),
                segregated_resultset_scanner_factory(),
                uniform_resultset_scanner_factory(),
                dict_value_resultset_scanner_factory(),
            ],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=2,
            max_processes=1,
        )
        yield status.location


def assert_batches_match_df(
    scan_location: str,
    scanner_name: str,
    *,
    rows: Literal["results", "transcripts"] = "results",
    exclude_columns: list[str] | None = None,
    batch_size: int = 1,
) -> list[pd.DataFrame]:
    """Assert concatenated batches equal the scan_results_df DataFrame."""
    expected = scan_results_df(
        scan_location,
        scanner=scanner_name,
        rows=rows,
        exclude_columns=exclude_columns,
    ).scanners[scanner_name]
    batches = list(
        scan_results_batches(
            scan_location,
            scanner_name,
            batch_size=batch_size,
            rows=rows,
            exclude_columns=exclude_columns,
        )
    )
    assert len(batches) > 1, "expected multiple batches"
    actual = pd.concat(batches, ignore_index=True)
    assert set(actual.columns) == set(expected.columns)
    pd.testing.assert_frame_equal(
        expected.reset_index(drop=True),
        actual[list(expected.columns)],
        check_dtype=True,
    )
    return batches


def test_parity_uniform_number_fixture() -> None:
    """Uniform value_type 'number' fixture: numeric cast matches, incl. dtypes."""
    location = FIXTURE_SCAN.as_posix()
    expected = scan_results_df(location, scanner="word_counter").scanners[
        "word_counter"
    ]
    batches = list(scan_results_batches(location, "word_counter", batch_size=1))
    assert len(batches) == len(expected)
    actual = pd.concat(batches, ignore_index=True)
    pd.testing.assert_frame_equal(
        expected.reset_index(drop=True), actual[list(expected.columns)]
    )
    # numeric cast applied (values are ints, not strings)
    assert pd.api.types.is_numeric_dtype(actual["value"].dtype)


def test_parity_uniform_boolean(scan_location: str) -> None:
    batches = assert_batches_match_df(scan_location, "bool_scanner")
    for batch in batches:
        for value in batch["value"].tolist():
            assert isinstance(value, bool)


def test_parity_mixed_value_type(scan_location: str) -> None:
    batches = assert_batches_match_df(scan_location, "mixed_scanner")
    # mixed types: values stay as (string) parquet representation
    values = pd.concat(batches, ignore_index=True)["value"].tolist()
    assert set(values) == {"true", "a string"}


def test_parity_resultset_expansion(scan_location: str) -> None:
    batches = assert_batches_match_df(scan_location, "resultset_scanner")
    # each parquet row is a resultset that expands to 3 result rows
    assert all(len(batch) == 3 for batch in batches)
    total = sum(len(batch) for batch in batches)
    assert total == 6


def test_parity_resultset_types_mixed_across_batches(scan_location: str) -> None:
    """Expanded cast must use the file-level uniformity decision.

    The file's expanded value types are mixed (boolean/string) but each batch
    is uniform; a per-batch decision would cast the boolean batch (destroying
    the values) where the whole-file path leaves everything uncast.
    """
    batches = assert_batches_match_df(scan_location, "segregated_resultset_scanner")
    values = pd.concat(batches, ignore_index=True)["value"].tolist()
    assert sorted(values, key=str) == [False, True, "high", "low"]


def test_parity_resultset_types_uniform_across_batches(scan_location: str) -> None:
    """File-level uniform expanded types: cast applied identically per batch."""
    batches = assert_batches_match_df(scan_location, "uniform_resultset_scanner")
    actual = pd.concat(batches, ignore_index=True)
    assert pd.api.types.is_numeric_dtype(actual["value"].dtype)
    assert sorted(actual["value"].tolist()) == [1.5, 1.5, 2.0, 2.0]


def test_parity_resultset_dict_and_scalar_values(scan_location: str) -> None:
    """Dict-valued results keep their value and don't force a numeric cast."""
    batches = assert_batches_match_df(scan_location, "dict_value_resultset_scanner")
    actual = pd.concat(batches, ignore_index=True)
    by_label = dict(zip(actual["label"], actual["value"], strict=True))
    assert by_label["a"] == {"confidence": 0.9}
    assert by_label["b"] == 5
    assert sorted(actual["value_type"].unique()) == ["number", "object"]


def test_parity_rows_transcripts(scan_location: str) -> None:
    batches = assert_batches_match_df(
        scan_location, "resultset_scanner", rows="transcripts"
    )
    # no expansion: one row per transcript
    assert sum(len(batch) for batch in batches) == 2


def test_exclude_columns(scan_location: str) -> None:
    batches = assert_batches_match_df(
        scan_location,
        "bool_scanner",
        exclude_columns=["scan_events", "eval_metadata"],
    )
    for batch in batches:
        assert "scan_events" not in batch.columns
        assert "eval_metadata" not in batch.columns


def test_default_excludes_heavy_columns(scan_location: str) -> None:
    """Default (None) excludes heavy columns; [] includes everything."""
    default_batches = assert_batches_match_df(scan_location, "bool_scanner")
    for batch in default_batches:
        assert not set(HEAVY_COLUMNS) & set(batch.columns)

    full_batches = assert_batches_match_df(
        scan_location, "bool_scanner", exclude_columns=[]
    )
    full = pd.concat(full_batches, ignore_index=True)
    # input_data is dropped by event expansion after the full read
    assert "input" in full.columns
    assert "scan_events" in full.columns


def test_reader_default_excludes_heavy_columns() -> None:
    """Arrow reader default (None) excludes heavy columns; [] includes them."""
    results = scan_results_arrow(FIXTURE_SCAN.as_posix())

    default_schema = results.reader("word_counter").schema
    assert not set(HEAVY_COLUMNS) & set(default_schema.names)

    full_schema = results.reader("word_counter", exclude_columns=[]).schema
    assert set(default_schema.names) == set(full_schema.names) - set(HEAVY_COLUMNS)


@pytest.mark.asyncio
async def test_scan_results_batches_async(scan_location: str) -> None:
    expected = scan_results_df(scan_location, scanner="bool_scanner").scanners[
        "bool_scanner"
    ]
    batches = [
        batch
        async for batch in scan_results_batches_async(
            scan_location, "bool_scanner", batch_size=1
        )
    ]
    assert len(batches) > 1
    actual = pd.concat(batches, ignore_index=True)
    pd.testing.assert_frame_equal(
        expected.reset_index(drop=True),
        actual[list(expected.columns)],
        check_dtype=True,
    )


class _CountingFile:
    """File wrapper that counts bytes read."""

    def __init__(self, f: IO[bytes], counter: dict[str, int]) -> None:
        self._f = f
        self._counter = counter

    def read(self, nbytes: int = -1) -> bytes:
        data = self._f.read(nbytes)
        self._counter["bytes_read"] += len(data)
        return data

    def __getattr__(self, name: str) -> Any:
        return getattr(self._f, name)


class _CountingLocalFileSystem(LocalFileSystem):  # type: ignore[misc]
    """fsspec local filesystem that counts bytes read from opened files."""

    def __init__(self, counter: dict[str, int], **kwargs: Any) -> None:
        super().__init__(skip_instance_cache=True, **kwargs)
        self.counter = counter

    def _open(self, path: str, mode: str = "rb", **kwargs: Any) -> Any:
        return _CountingFile(super()._open(path, mode=mode, **kwargs), self.counter)


def test_arrow_reader_streams_remote_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """reader() on a remote-style filesystem must not read the file eagerly."""
    # copy the fixture scan, rewriting the parquet with many small row groups
    scan_dir = tmp_path / "scan_id=JzvEPBFB4aVpCU93FFbiFT"
    shutil.copytree(FIXTURE_SCAN, scan_dir)
    parquet_path = scan_dir / "word_counter.parquet"
    table = pq.ParquetFile(parquet_path).read()
    pq.write_table(table, parquet_path, row_group_size=2)
    file_size = parquet_path.stat().st_size

    # remote-style filesystem that counts bytes read
    counter = {"bytes_read": 0}
    counting_fs = pafs.PyFileSystem(
        # concrete at runtime; pyarrow stubs mark inherited methods abstract
        pafs.FSSpecHandler(_CountingLocalFileSystem(counter))  # type: ignore[abstract]
    )

    import inspect_scout._recorder.file as scout_file

    def resolve(scanner_path: Any) -> Any:
        return str(scanner_path), counting_fs

    monkeypatch.setattr(scout_file, "_parquet_source", resolve)

    results = scan_results_arrow(scan_dir.as_posix())
    reader = results.reader("word_counter", streaming_batch_size=2)

    # reading the first batch should not have read the whole file (the
    # reader does prefetch a bounded number of row groups ahead, so this
    # is a coarse bound rather than a single-row-group bound)
    first = next(iter(reader))
    assert len(first) == 2
    bytes_after_first = counter["bytes_read"]
    assert bytes_after_first < file_size

    # consuming the rest reads more data (i.e. reads were lazy)
    total_rows = len(first) + sum(len(b) for b in reader)
    assert total_rows == len(table)
    assert counter["bytes_read"] > bytes_after_first


def _write_resultsets(
    tmp_path: Path,
    resultsets: list[list[dict[str, Any]]],
    row_group_size: int | None = None,
    value_type: str | list[str] = "resultset",
) -> str:
    """Write one row per transcript; return the scan location.

    `value_type` is the type of every row, or a list of the type of each row.
    """
    scan_dir = tmp_path / FIXTURE_SCAN.name
    shutil.copytree(FIXTURE_SCAN, scan_dir)
    pq.write_table(
        pa.table(
            {
                "transcript_id": [f"t{i}" for i in range(len(resultsets))],
                "value_type": [value_type] * len(resultsets)
                if isinstance(value_type, str)
                else value_type,
                "value": [json.dumps(results) for results in resultsets],
            }
        ),
        scan_dir / "message_length.parquet",
        row_group_size=row_group_size,
    )
    return scan_dir.as_posix()


_BIG = 2**53 + 1
"""An integer float64 cannot hold exactly."""


@pytest.mark.parametrize("last", [1, _BIG])
def test_null_beside_numbers_has_one_value_type_in_both_readers(
    tmp_path: Path, last: int
) -> None:
    """Both readers type a null score beside floats and an integer the same.

    The default batch splits the integer off from the floats and the null.
    """
    scores = [0.5] * 1023 + [None, last]
    location = _write_resultsets(
        tmp_path, [[{"label": "score", "value": score}] for score in scores]
    )

    df = scan_results_df(location, scanner="message_length").scanners["message_length"]
    batches = pd.concat(scan_results_batches(location, "message_length"))

    for frame in (df, batches):
        assert frame["value_type"].value_counts().to_dict() == {"number": 1025}


@pytest.mark.parametrize(
    ("resultsets", "dtype", "values"),
    [
        # A final null on its own in a batch (a null value is stored by
        # omitting the key).
        ([[{"value": 1}]] * 1024 + [[{}]], "float64", [1] * 1024 + [None]),
        ([[{"value": "x"}]] * 1024 + [[{}]], "str", ["x"] * 1024 + [None]),
        # A big integer in a batch apart from the nulls beside other integers.
        (
            [[{"value": 1}]] * 1023 + [[{}, {}], [{"value": _BIG}]],
            "object",
            [1] * 1023 + [None, None, _BIG],
        ),
        # A big integer beside fractions and no nulls.
        (
            [[{"value": _BIG}], [{"value": 0.5}, {"value": 0.5}]],
            "object",
            [_BIG, 0.5, 0.5],
        ),
        # A number given as a string beside a big integer.
        (
            [[{"type": "number", "value": _BIG}], [{"type": "number", "value": "7"}]],
            "int64",
            [_BIG, 7],
        ),
        # Declared numbers of which none parse, or all null.
        (
            [[{"type": "number", "value": "n/a"}, {"type": "number", "value": "?"}]],
            "float64",
            [None, None],
        ),
        ([[{"type": "number"}]] * 2, "float64", [None, None]),
    ],
    ids=[
        "null-batch-after-numbers",
        "null-batch-after-strings",
        "big-int-beside-nulls",
        "big-int-beside-fractions",
        "numeric-string-beside-big-int",
        "unparseable-numbers",
        "null-numbers",
    ],
)
def test_resultset_values_have_one_dtype_across_batches(
    tmp_path: Path,
    resultsets: list[list[dict[str, Any]]],
    dtype: str,
    values: list[Any],
) -> None:
    """Every batch casts the values as the whole frame does, keeping them exact."""
    location = _write_resultsets(tmp_path, resultsets)

    frames = [
        scan_results_df(location, scanner="message_length").scanners["message_length"],
        *(
            pd.concat(scan_results_batches(location, "message_length", batch_size=n))
            for n in (1, 1024)
        ),
    ]
    for frame in frames:
        assert str(frame["value"].dtype) == dtype
        assert [None if pd.isna(v) else v for v in frame["value"]] == values


@pytest.mark.parametrize(
    ("value_type", "results", "rows", "type_reads", "value_reads"),
    [
        ("resultset", [{"value": 1}, {"value": "x"}], "transcripts", 10, 0),
        ("resultset", [{"value": 1}, {"value": "x"}], "results", 11, 1),
        ("resultset", [{"value": {"a": 1}}], "results", 11, 1),
        ("number", [], "results", 10, 0),
        (["number"] * 9 + ["null"], [], "results", 10, 0),
        (
            ["number"] * 4 + ["null"] + ["resultset"] * 5,
            [{"value": 1}, {"value": "x"}],
            "results",
            6,
            1,
        ),
    ],
    ids=["transcripts", "mixed", "dict", "number", "late-null", "after-prefix"],
)
def test_first_batch_reads_values_only_until_their_dtype_is_known(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    value_type: str | list[str],
    results: list[dict[str, Any]],
    rows: Literal["results", "transcripts"],
    type_reads: int,
    value_reads: int,
) -> None:
    """Types are read once, and values only until their dtype is known."""
    location = _write_resultsets(
        tmp_path, [results] * 10, row_group_size=1, value_type=value_type
    )
    reads: dict[str, list[int]] = {"value_type": [], "value": []}
    read_row_group = pq.ParquetFile.read_row_group

    def counting(self: pq.ParquetFile, i: int, columns: list[str]) -> pa.Table:
        for column in set(columns) & reads.keys():
            reads[column].append(i)
        return read_row_group(self, i, columns=columns)

    monkeypatch.setattr(pq.ParquetFile, "read_row_group", counting)
    next(scan_results_batches(location, "message_length", rows=rows))

    assert (len(reads["value_type"]), len(reads["value"])) == (type_reads, value_reads)
