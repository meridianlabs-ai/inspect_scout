"""Page-level parquet reader for transcript content columns.

Streams individual content cells (large JSON strings) out of parquet pages
without materializing a cell, a page or a row group. Peak memory for each open
cell is the zstd window plus one read buffer, or up to eight on a remote store,
whatever the size of the cell or of its neighbours in the row group.

Supported shapes:

- ZSTD-compressed or uncompressed column chunks
- v1 and v2 data pages with PLAIN, RLE_DICTIONARY or PLAIN_DICTIONARY encoding
- top-level BYTE_ARRAY columns

Anything else raises :class:`PageReaderUnsupportedError`; callers fall back to
the DuckDB read path.
"""

from __future__ import annotations

import itertools
import os
import struct
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import TracebackType
from typing import IO, Any, NamedTuple, Protocol, cast

import pyarrow.parquet as pq
import zstandard
from inspect_ai._util.file import filesystem

FILE_READ_SIZE = 4 * 1024 * 1024
"""Most compressed bytes fetched in one read. Column chunks up to this size are
fetched whole; on a remote store every read is a request."""

_MAX_PARALLEL_READS = 8

STREAM_CHUNK_SIZE = 64 * 1024
"""Size of the decompressed pieces a cell is streamed in."""

_HEADER_SLICE = 8 * 1024

_PAGE_TYPE_DATA = 0
_PAGE_TYPE_DICTIONARY = 2
_PAGE_TYPE_DATA_V2 = 3
_ENC_PLAIN = 0
_ENC_PLAIN_DICTIONARY = 2
_ENC_RLE = 3
_ENC_RLE_DICTIONARY = 8
_DICT_DATA_ENCODINGS = frozenset({_ENC_PLAIN_DICTIONARY, _ENC_RLE_DICTIONARY})
_DICT_PAGE_ENCODINGS = frozenset({_ENC_PLAIN, _ENC_PLAIN_DICTIONARY})


class PageReaderUnsupportedError(Exception):
    """A parquet shape the page reader does not support; callers fall back."""


class Cell(NamedTuple):
    """One stored value: its size in bytes and its bytes, streamed once."""

    size: int
    chunks: Iterator[bytes]


# --- page headers ---


class _ThriftReader:
    """Thrift compact protocol, as far as a parquet PageHeader uses it.

    Reading past the end of the buffer raises IndexError.
    """

    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.pos = 0

    def varint(self) -> int:
        result = shift = 0
        while True:
            byte = self.buf[self.pos]
            self.pos += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7

    def zigzag(self) -> int:
        n = self.varint()
        return (n >> 1) ^ -(n & 1)

    def struct(self) -> dict[int, Any]:
        fields: dict[int, Any] = {}
        field_id = 0
        while True:
            header = self.buf[self.pos]
            self.pos += 1
            if header == 0:
                return fields
            delta = header >> 4
            field_id = field_id + delta if delta else self.zigzag()
            fields[field_id] = self.value(header & 0x0F)

    def value(self, ftype: int) -> Any:
        if ftype in (1, 2):  # bool, carried by the type itself
            return ftype == 1
        if ftype in (4, 5, 6):  # i16, i32, i64
            return self.zigzag()
        if ftype == 8:  # binary (page statistics): skipped
            size = self.varint()
            self.pos += size
            if self.pos > len(self.buf):
                raise IndexError("binary field extends past buffer")
            return None
        if ftype == 12:
            return self.struct()
        raise PageReaderUnsupportedError(f"thrift type {ftype} in a page header")


@dataclass(frozen=True)
class _PageInfo:
    data_offset: int
    page_type: int
    compressed_size: int
    num_values: int
    encoding: int
    levels_size: int | None
    """v2 only: byte length of the definition levels, which sit uncompressed
    ahead of the values."""
    compressed: bool


def _int_field(fields: dict[int, Any], field_id: int) -> int:
    """Read a non-negative int field, rejecting missing/wrong/negative values.

    Corrupt headers otherwise reach the walk as negative sizes, where they
    send it backwards forever, or as absent fields, where they KeyError.
    """
    value = fields.get(field_id)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise PageReaderUnsupportedError(f"invalid thrift field {field_id}: {value!r}")
    return value


def _struct_field(fields: dict[int, Any], field_id: int) -> dict[int, Any]:
    value = fields.get(field_id)
    if not isinstance(value, dict):
        raise PageReaderUnsupportedError(f"invalid thrift field {field_id}: {value!r}")
    return value


def _parse_page_header(buf: bytes, header_offset: int) -> _PageInfo:
    """Parse one PageHeader from buf.

    Raises IndexError when buf is too short (callers re-read with a larger
    slice) and PageReaderUnsupportedError for page types the reader cannot
    decode and for structurally invalid fields.
    """
    r = _ThriftReader(buf)
    fields = r.struct()
    page_type = _int_field(fields, 1)
    levels_size: int | None = None
    compressed = True
    if page_type == _PAGE_TYPE_DATA:
        header = _struct_field(fields, 5)  # DataPageHeader
        encoding = _int_field(header, 2)
        if _int_field(header, 3) != _ENC_RLE:
            raise PageReaderUnsupportedError("definition levels are not RLE")
    elif page_type == _PAGE_TYPE_DICTIONARY:
        header = _struct_field(fields, 7)  # DictionaryPageHeader
        encoding = _int_field(header, 2)
    elif page_type == _PAGE_TYPE_DATA_V2:
        header = _struct_field(fields, 8)  # DataPageHeaderV2
        encoding = _int_field(header, 4)
        levels_size = _int_field(header, 5)
        compressed = header.get(7) is not False
    else:
        raise PageReaderUnsupportedError(f"unsupported page type {page_type}")
    return _PageInfo(
        data_offset=header_offset + r.pos,
        page_type=page_type,
        compressed_size=_int_field(fields, 3),
        num_values=_int_field(header, 1),
        encoding=encoding,
        levels_size=levels_size,
        compressed=compressed,
    )


class _ChunkSource:
    """Byte access within one column chunk.

    Keeps the last range it read, which for a chunk of up to FILE_READ_SIZE is
    the whole chunk. Of a larger chunk, only the ranges asked for are fetched.
    """

    def __init__(
        self,
        fileobj: IO[bytes],
        start: int,
        total_compressed: int,
        fetch_range: Callable[[int, int], bytes] | None = None,
    ) -> None:
        """`fetch_range(start, end)` reads from a remote file, in any thread."""
        self._fileobj = fileobj
        self._fetch_range = fetch_range
        self.start = start
        self.end = start + total_compressed
        self._buf = b""
        self._buf_start = start
        if total_compressed <= FILE_READ_SIZE:
            self.read_at(start, total_compressed)

    def read_at(self, offset: int, size: int) -> bytes:
        size = min(size, self.end - offset)
        if size <= 0:
            return b""
        rel = offset - self._buf_start
        if rel < 0 or rel + size > len(self._buf):
            self._fileobj.seek(offset)
            self._buf = self._fileobj.read(size)
            self._buf_start = offset
            rel = 0
        return self._buf[rel : rel + size]

    def read_ahead(self, offset: int, size: int, count: int) -> list[bytes]:
        """Read up to `count` pieces of FILE_READ_SIZE, at once on a remote store.

        The pieces are adjacent, but may end early: continue after the last.
        """
        end = min(offset + size, self.end)
        starts = range(offset, end, FILE_READ_SIZE)[:count]
        if len(starts) < 2 or self._fetch_range is None:
            return [self.read_at(offset, min(size, FILE_READ_SIZE))]
        ends = [min(start + FILE_READ_SIZE, end) for start in starts]
        self._buf = b""
        with ThreadPoolExecutor(len(starts)) as pool:
            pieces = list(pool.map(self._fetch_range, starts, ends))
        for i, (piece, start, stop) in enumerate(
            zip(pieces, starts, ends, strict=True)
        ):
            if len(piece) != stop - start:
                return pieces[: i + 1]
        return pieces


def _walk_pages(chunk: _ChunkSource) -> Iterator[_PageInfo]:
    """Yield page infos in file order, reading only page headers."""
    position = chunk.start
    while position < chunk.end:
        slice_size = _HEADER_SLICE
        while True:
            buf = chunk.read_at(position, slice_size)
            try:
                page = _parse_page_header(buf, position)
                break
            except IndexError:
                if slice_size >= chunk.end - position:
                    raise PageReaderUnsupportedError(
                        "page header parse ran past column chunk end"
                    ) from None
                slice_size *= 4
        yield page
        position = page.data_offset + page.compressed_size


# --- page data ---


class _Readable(Protocol):
    def read(self, size: int, /) -> bytes: ...


class _RangeReader:
    """File-like `read` over one byte range of a column chunk.

    Fetches ahead, twice as much each time, so that a long read on a remote
    store runs in parallel and a short one fetches little.
    """

    def __init__(self, chunk: _ChunkSource, offset: int, size: int) -> None:
        self._chunk = chunk
        self._offset = offset
        self._remaining = size
        self._pieces: deque[bytes] = deque()
        self._parallel = 1
        self._buf = b""
        self._pos = 0

    def read(self, size: int, /) -> bytes:
        if self._pos == len(self._buf):
            if not self._pieces:
                self._pieces.extend(
                    self._chunk.read_ahead(
                        self._offset, self._remaining, self._parallel
                    )
                )
                self._parallel = min(self._parallel * 2, _MAX_PARALLEL_READS)
            self._buf = self._pieces.popleft()
            self._pos = 0
            self._offset += len(self._buf)
            self._remaining -= len(self._buf)
        data = self._buf[self._pos : self._pos + size]
        self._pos += len(data)
        return data


class _Stream:
    """Exact-length reads over a page's bytes, at most one piece in memory.

    Every read is capped at STREAM_CHUNK_SIZE, so a length taken from a
    corrupt file runs into the end of the page instead of sizing a buffer.
    """

    def __init__(self, source: _Readable) -> None:
        self._source = source
        self.position = 0

    def chunks(self, size: int) -> Iterator[bytes]:
        remaining = size
        while remaining > 0:
            piece = self._source.read(min(remaining, STREAM_CHUNK_SIZE))
            if not piece:
                raise PageReaderUnsupportedError("unexpected end of page data")
            remaining -= len(piece)
            self.position += len(piece)
            yield piece

    def read(self, size: int) -> bytes:
        return b"".join(self.chunks(size))

    def skip(self, size: int) -> None:
        for _ in self.chunks(size):
            pass


def _page_stream(chunk: _ChunkSource, offset: int, size: int, zstd: bool) -> _Stream:
    source = _RangeReader(chunk, offset, size)
    if not zstd:
        return _Stream(source)
    # stream_reader only ever calls read(n) on its source, so the minimal
    # adapter is sufficient despite the stubs asking for a full IO[bytes].
    return _Stream(
        zstandard.ZstdDecompressor().stream_reader(
            cast(IO[bytes], source), read_size=FILE_READ_SIZE, read_across_frames=True
        )
    )


def _rle_values(stream: _Stream, bit_width: int) -> Iterator[int]:
    """Decode a parquet RLE/bit-packed hybrid, reading only what is consumed.

    Endless: the encoding carries no value count, so take as many as the page
    holds. Running off the page raises PageReaderUnsupportedError.
    """
    if bit_width > 32:
        raise PageReaderUnsupportedError(f"bit width {bit_width}")
    byte_width = (bit_width + 7) // 8
    mask = (1 << bit_width) - 1
    while bit_width:
        header = shift = 0
        while True:
            byte = stream.read(1)[0]
            header |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
            shift += 7
        if header & 1:  # bit-packed: (header >> 1) groups of 8 values
            for _ in range(header >> 1):
                packed = int.from_bytes(stream.read(bit_width), "little")
                for i in range(8):
                    yield (packed >> (i * bit_width)) & mask
        else:  # RLE run
            value = int.from_bytes(stream.read(byte_width), "little")
            yield from itertools.repeat(value, header >> 1)
    yield from itertools.repeat(0)


def _values_before(levels: Iterator[int], row_in_page: int) -> int | None:
    """Count the stored values ahead of a row; None when the row is NULL."""
    before = sum(itertools.islice(levels, row_in_page))
    return before if next(levels) else None


class _PageValues(NamedTuple):
    stream: _Stream
    """Positioned at the first value of the page."""
    before: int
    """Stored values between that position and the row's own."""


def _open_data_page(
    chunk: _ChunkSource, page: _PageInfo, zstd: bool, nullable: bool, row_in_page: int
) -> _PageValues | None:
    """Open a data page's values; None when the row is NULL."""
    before = row_in_page
    if page.levels_size is None:  # v1: the levels are compressed with the values
        stream = _page_stream(chunk, page.data_offset, page.compressed_size, zstd)
        if nullable:
            (levels_size,) = struct.unpack("<I", stream.read(4))
            levels_end = stream.position + levels_size
            values_before = _values_before(_rle_values(stream, 1), row_in_page)
            if values_before is None:
                return None
            before = values_before
            if stream.position > levels_end:
                raise PageReaderUnsupportedError("definition levels overrun")
            stream.skip(levels_end - stream.position)
    else:
        if nullable:
            levels = _RangeReader(chunk, page.data_offset, page.levels_size)
            values_before = _values_before(_rle_values(_Stream(levels), 1), row_in_page)
            if values_before is None:
                return None
            before = values_before
        stream = _page_stream(
            chunk,
            page.data_offset + page.levels_size,
            page.compressed_size - page.levels_size,
            zstd and page.compressed,
        )
    return _PageValues(stream, before)


def _seek_to_value(stream: _Stream, values_to_skip: int) -> Cell:
    """Advance past `values_to_skip` PLAIN values and open the next one."""
    for _ in range(values_to_skip):
        (value_len,) = struct.unpack("<I", stream.read(4))
        stream.skip(value_len)
    (value_len,) = struct.unpack("<I", stream.read(4))
    return Cell(size=value_len, chunks=stream.chunks(value_len))


class ParquetContentReader:
    """Streams one row's content cells from a transcript parquet file.

    Opens exactly the one path it is given (local or fsspec URL). A cell's
    chunks are only valid while the reader is open.
    """

    def __init__(self, path: str, row: int) -> None:
        """Open `path` on the row at position `row`, counted from 0."""
        # The directory picks the filesystem: a file name may contain "::".
        fs = filesystem(os.path.dirname(path)).fs
        # cache_type="none": fsspec readahead would turn each ~30-byte header
        # read into a multi-MB block fetch.
        self._file: IO[bytes] = fs.open(path, "rb", cache_type="none")
        # The open file's own method, not fs.cat_ranges: on S3 it makes sure
        # that every range comes from the same version of the object.
        self._fetch_range: Callable[[int, int], bytes] | None = (
            getattr(self._file, "_fetch_range", None) if fs.async_impl else None
        )
        try:
            self._metadata = pq.read_metadata(self._file)
            # Keyed by path, not name: a nested leaf can share a top-level
            # column's name, and its path cannot.
            schema = self._metadata.schema
            self._columns = {
                schema.column(i).path: i for i in range(self._metadata.num_columns)
            }
            self._row_group = 0
            self._row_in_group = row
            while True:
                if self._row_group >= self._metadata.num_row_groups:
                    raise PageReaderUnsupportedError(f"row {row} is beyond {path}")
                rows = self._metadata.row_group(self._row_group).num_rows
                if self._row_in_group < rows:
                    break
                self._row_in_group -= rows
                self._row_group += 1
        except Exception:
            self._file.close()
            raise

    def __enter__(self) -> "ParquetContentReader":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the file. Cells opened on this reader cannot be read after it."""
        self._file.close()

    def cells(self, columns: Iterable[str]) -> dict[str, Cell | None]:
        """Open the row's value in each of `columns` that the file has.

        Every cell is located before this returns, so an unsupported shape
        raises here and not in the middle of a stream.

        Returns:
            A cell per column found in the file; None for a NULL value.

        Raises:
            PageReaderUnsupportedError: If the reader cannot decode a column.
        """
        in_file = {path.split(".")[0].lower() for path in self._columns}
        return {
            column: self._open_cell(column) for column in columns if column in in_file
        }

    def _open_cell(self, column: str) -> Cell | None:
        column_i = self._columns.get(column)
        if column_i is None:
            raise PageReaderUnsupportedError(
                f"column {column} is nested or spelled in another case"
            )
        schema_column = self._metadata.schema.column(column_i)
        if schema_column.physical_type != "BYTE_ARRAY":
            raise PageReaderUnsupportedError(
                f"physical type {schema_column.physical_type}"
            )
        if schema_column.max_repetition_level:
            raise PageReaderUnsupportedError("repeated column")
        chunk_meta = self._metadata.row_group(self._row_group).column(column_i)
        if chunk_meta.compression not in ("ZSTD", "UNCOMPRESSED"):
            raise PageReaderUnsupportedError(f"codec {chunk_meta.compression}")
        zstd = chunk_meta.compression == "ZSTD"
        chunk = _ChunkSource(
            self._file,
            min(
                offset
                for offset in (
                    chunk_meta.dictionary_page_offset,
                    chunk_meta.data_page_offset,
                )
                if offset
            ),
            chunk_meta.total_compressed_size,
            self._fetch_range,
        )
        dictionary_page: _PageInfo | None = None
        rows_seen = 0
        for page in _walk_pages(chunk):
            if page.page_type == _PAGE_TYPE_DICTIONARY:
                dictionary_page = page
                continue
            if rows_seen + page.num_values <= self._row_in_group:
                rows_seen += page.num_values
                continue
            values = _open_data_page(
                chunk,
                page,
                zstd,
                schema_column.max_definition_level == 1,
                self._row_in_group - rows_seen,
            )
            if values is None:
                return None
            if page.encoding == _ENC_PLAIN:
                return _seek_to_value(values.stream, values.before)
            if page.encoding not in _DICT_DATA_ENCODINGS:
                raise PageReaderUnsupportedError(f"data page encoding {page.encoding}")
            if (
                dictionary_page is None
                or dictionary_page.encoding not in _DICT_PAGE_ENCODINGS
            ):
                raise PageReaderUnsupportedError("no usable dictionary page")
            indices = _rle_values(values.stream, values.stream.read(1)[0])
            index = next(itertools.islice(indices, values.before, None))
            return _seek_to_value(
                _page_stream(
                    chunk,
                    dictionary_page.data_offset,
                    dictionary_page.compressed_size,
                    zstd,
                ),
                index,
            )
        raise PageReaderUnsupportedError(
            f"row {self._row_in_group} beyond pages of row group {self._row_group}"
        )
