"""Tests for the parquet page reader."""

import random
import threading
import time
import tracemalloc
from pathlib import Path
from typing import Any, Literal

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from inspect_scout._transcript.database.parquet import page_reader
from inspect_scout._transcript.database.parquet.page_reader import (
    STREAM_CHUNK_SIZE,
    PageReaderUnsupportedError,
    ParquetContentReader,
    _parse_page_header,
)
from upath import UPath

# NULL, empty, non-BMP, repeated and multi-page values. With nine rows in the first
# row group, its definition levels take more than one byte.
VALUES: list[str | None] = [
    '[{"role":"user","content":"héllo→世界😀 ' + "a" * 50_000 + '"}]',
    None,
    "",
    '[{"big":"' + "b" * 2_000_000 + '"}]',
    "[]",
    '[{"role":"assistant","content":"' + "c" * 300_000 + '"}]',
    None,
    "[]",
    '[{"role":"user","content":"' + "d" * 1_200_000 + '"}]',
    '[{"role":"assistant","content":"' + "c" * 300_000 + '"}]',
    '[{"seq":7}]',
]

LAYOUTS: dict[str, dict[str, Any]] = {
    # what Scout writes: one dictionary page holds a row group's values
    "dictionary": {"use_dictionary": True},
    "plain": {"use_dictionary": False},
    "plain-page-per-value": {"use_dictionary": False, "write_batch_size": 1},
    # the dictionary overflows, so later pages of the chunk are PLAIN
    "dictionary-then-plain": {"use_dictionary": True, "write_batch_size": 1},
    "uncompressed": {"use_dictionary": False, "compression": "NONE"},
}


def write_file(
    path: str, values: list[str | None], *, nullable: bool = True, **kwargs: Any
) -> None:
    schema = pa.schema(
        [
            pa.field("transcript_id", pa.large_string()),
            pa.field("events", pa.large_string(), nullable=nullable),
        ]
    )
    table = pa.table(
        {"transcript_id": [f"tr_{i}" for i in range(len(values))], "events": values},
        schema=schema,
    )
    options: dict[str, Any] = {"compression": "zstd", "row_group_size": 9, **kwargs}
    pq.write_table(table, path, **options)


def read_cell(path: str, row: int, column: str = "events") -> bytes | None:
    with ParquetContentReader(path, row) as reader:
        cell = reader.cells([column])[column]
        if cell is None:
            return None
        chunks = list(cell.chunks)
        assert all(len(chunk) <= STREAM_CHUNK_SIZE for chunk in chunks)
        assert sum(map(len, chunks)) == cell.size
        return b"".join(chunks)


def expected(values: list[str | None]) -> list[bytes | None]:
    return [None if value is None else value.encode() for value in values]


@pytest.mark.parametrize("read_size", [4 * 1024 * 1024, 1000])
@pytest.mark.parametrize("version", ["1.0", "2.0"])
@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_every_row_matches_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
    version: str,
    read_size: int,
) -> None:
    monkeypatch.setattr(page_reader, "FILE_READ_SIZE", read_size)
    path = str(tmp_path / "data.parquet")
    write_file(path, VALUES, data_page_version=version, **LAYOUTS[layout])

    assert [read_cell(path, row) for row in range(len(VALUES))] == expected(VALUES)


@pytest.mark.parametrize("version", ["1.0", "2.0"])
@pytest.mark.parametrize("layout", ["dictionary", "plain"])
def test_required_column_matches_source(
    tmp_path: Path, layout: str, version: str
) -> None:
    values: list[str | None] = [value for value in VALUES if value is not None]
    path = str(tmp_path / "data.parquet")
    write_file(
        path, values, nullable=False, data_page_version=version, **LAYOUTS[layout]
    )

    assert [read_cell(path, row) for row in range(len(values))] == expected(values)


def test_remote_filesystem_matches_source() -> None:
    url = UPath("memory://page-reader-tests/data.parquet")
    url.parent.mkdir(parents=True, exist_ok=True)
    with url.open("wb") as f:
        pq.write_table(pa.table({"events": VALUES}), f, compression="zstd")
    try:
        cells = [read_cell(str(url), row) for row in range(len(VALUES))]
    finally:
        url.unlink()

    assert cells == expected(VALUES)


@pytest.mark.parametrize("location", ["local", "memory://page-reader-tests"])
def test_file_name_with_double_colon_is_read(tmp_path: Path, location: str) -> None:
    """Fsspec would take the parts of such a name for chained filesystems."""
    directory = UPath(tmp_path if location == "local" else location)
    directory.mkdir(parents=True, exist_ok=True)
    path = f"{directory}/batch::draft::v2.parquet"
    with directory.fs.open(path, "wb") as f:
        pq.write_table(pa.table({"events": ["[]"]}), f, compression="zstd")

    assert read_cell(path, 0) == b"[]"


def test_cells_cover_only_columns_in_the_file(tmp_path: Path) -> None:
    path = str(tmp_path / "data.parquet")
    write_file(path, VALUES)

    with ParquetContentReader(path, 0) as reader:
        assert list(reader.cells(["timelines", "events", "messages"])) == ["events"]


def test_nested_field_does_not_shadow_top_level_column(tmp_path: Path) -> None:
    path = str(tmp_path / "data.parquet")
    table = pa.table(
        {
            "events": pa.array(["top"], pa.large_string()),
            "extra": pa.array([{"events": "nested"}]),
        }
    )
    pq.write_table(table, path, compression="zstd")

    assert read_cell(path, 0) == b"top"


@pytest.mark.parametrize("row", [0, 3], ids=["the-large-cell", "its-small-neighbour"])
def test_memory_does_not_grow_with_the_largest_cell(tmp_path: Path, row: int) -> None:
    """Reading from a row group with a 32 MB cell allocates a fraction of it."""
    large = random.Random(0).randbytes(16 * 1024 * 1024).hex()
    values: list[str | None] = [large, None, "", "[]"]
    path = str(tmp_path / "data.parquet")
    write_file(path, values, use_dictionary=True)

    tracemalloc.start()
    try:
        with ParquetContentReader(path, row) as reader:
            cell = reader.cells(["events"])["events"]
            assert cell is not None
            size = sum(len(chunk) for chunk in cell.chunks)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert size == cell.size == len(values[row] or "")
    assert peak < 12 * 1024 * 1024


@pytest.mark.parametrize(
    "values,compression,match",
    [
        (["[]"], "snappy", "codec SNAPPY"),
        (["[]"], "gzip", "codec GZIP"),
        ([1], "zstd", "physical type INT64"),
        ([["[]"]], "zstd", "column events is nested"),
    ],
    ids=["snappy", "gzip", "not-a-string", "nested"],
)
def test_unsupported_shapes_raise(
    tmp_path: Path,
    values: list[Any],
    compression: Literal["snappy", "gzip", "zstd"],
    match: str,
) -> None:
    path = str(tmp_path / "data.parquet")
    pq.write_table(pa.table({"events": values}), path, compression=compression)

    with ParquetContentReader(path, 0) as reader:
        with pytest.raises(PageReaderUnsupportedError, match=match):
            reader.cells(["events"])


@pytest.mark.parametrize("compression", ["zstd", "none"])
def test_large_chunk_is_read_in_few_requests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, compression: str
) -> None:
    """The last of 25 values, 12 MB into a dictionary page; a read is a request."""
    rng = random.Random(0)
    values: list[str | None] = [rng.randbytes(250_000).hex() for _ in range(25)]
    path = str(tmp_path / "data.parquet")
    write_file(path, values, row_group_size=25, compression=compression)
    sizes: list[int] = []
    read_at = page_reader._ChunkSource.read_at

    def counted(chunk: page_reader._ChunkSource, offset: int, size: int) -> bytes:
        sizes.append(size)
        return read_at(chunk, offset, size)

    monkeypatch.setattr(page_reader._ChunkSource, "read_at", counted)

    assert read_cell(path, 24) == expected(values)[24]
    assert len(sizes) <= 10


@pytest.mark.parametrize("short_answers", [False, True])
def test_remote_file_is_read_ahead_in_parallel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, short_answers: bool
) -> None:
    """A server may send less than the range it was asked for."""
    monkeypatch.setattr(page_reader, "FILE_READ_SIZE", 1000)
    path = str(tmp_path / "data.parquet")
    value = random.Random(0).randbytes(20_000).hex()
    write_file(path, ["[]", value, "[]"], compression="none")
    data = Path(path).read_bytes()
    lock = threading.Lock()
    running = most = 0

    def fetch_range(start: int, end: int) -> bytes:
        nonlocal running, most
        assert end - start <= 1000
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.01)
        with lock:
            running -= 1
        return data[start : end - 57 if short_answers and start % 3 == 0 else end]

    with ParquetContentReader(path, 1) as reader:
        reader._fetch_range = fetch_range
        cell = reader.cells(["events"])["events"]
        assert cell is not None
        assert b"".join(cell.chunks) == value.encode()

    assert 1 < most <= 8


def test_row_beyond_the_file_raises(tmp_path: Path) -> None:
    path = str(tmp_path / "data.parquet")
    write_file(path, VALUES)

    with pytest.raises(PageReaderUnsupportedError, match="row 11 is beyond"):
        ParquetContentReader(path, len(VALUES))


# A v1 data page header, field by field (thrift compact protocol):
# 1 type=DATA_PAGE, 2 uncompressed size=10, 3 compressed size=10,
# 5 DataPageHeader{1 num_values=1, 2 encoding=PLAIN, 3 and 4 level encodings=RLE}
VALID_HEADER = bytes.fromhex("1500151415142c15021500150615060000")


def test_valid_page_header_parses() -> None:
    page = _parse_page_header(VALID_HEADER, 100)

    assert (page.data_offset, page.compressed_size, page.num_values) == (
        100 + len(VALID_HEADER),
        10,
        1,
    )


@pytest.mark.parametrize(
    "header",
    [
        VALID_HEADER.replace(bytes.fromhex("15141514"), bytes.fromhex("15141501")),
        VALID_HEADER.replace(bytes.fromhex("2c1502"), bytes.fromhex("2c1501")),
        bytes.fromhex("1502") + VALID_HEADER[2:],
        bytes.fromhex("19") + VALID_HEADER,
        VALID_HEADER[:6] + bytes.fromhex("00"),
        VALID_HEADER.replace(bytes.fromhex("15001506"), bytes.fromhex("15001508")),
    ],
    ids=[
        "negative-compressed-size",
        "negative-num-values",
        "index-page",
        "list-field",
        "no-data-page-header",
        "bit-packed-levels",
    ],
)
def test_invalid_page_header_raises(header: bytes) -> None:
    with pytest.raises(PageReaderUnsupportedError):
        _parse_page_header(header, 0)


def test_truncated_page_header_asks_for_more_bytes() -> None:
    with pytest.raises(IndexError):
        _parse_page_header(VALID_HEADER[:-3], 0)
