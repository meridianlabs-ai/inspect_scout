"""DuckDB/Parquet-backed transcript database implementation."""

import contextlib
import json
import os
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from logging import getLogger
from pathlib import Path
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Iterable,
    Iterator,
    cast,
)

import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.file import filesystem
from inspect_ai._util.path import pretty_path
from inspect_ai.log import condense_events
from inspect_ai.util import trace_action, trace_message
from pydantic_core import to_json
from typing_extensions import override
from upath import UPath

from inspect_scout._display._display import display
from inspect_scout._scanspec import ScanTranscripts
from inspect_scout._transcript.database.factory import transcripts_from_db_snapshot
from inspect_scout._transcript.util import LazyJSONDict
from inspect_scout._util._json import to_json_str_compact
from inspect_scout._util.filesystem import ensure_filesystem_dependencies

from ...._query import Query
from ...._query.condition import Condition, ScalarValue
from ...._query.condition_sql import condition_as_sql
from ...._query.sql import quote_identifier, validate_column
from ...._util.duckdb import (
    create_parquet_view,
    drop_view,
    escape_duckdb_glob,
    generated_identifier,
    parquet_view,
    relation_columns,
    restrict_external_access,
)
from ...json.load_filtered import load_filtered_transcript
from ...transcripts import (
    Transcripts,
    TranscriptsReader,
)
from ...types import (
    BytesContextManager,
    Transcript,
    TranscriptContent,
    TranscriptInfo,
    TranscriptMessagesAndEvents,
    TranscriptTooLargeError,
)
from ..database import TranscriptsDB
from ..reader import TranscriptsViewReader
from ..schema import CONTENT_COLUMNS, TRANSCRIPT_SCHEMA_FIELDS, reserved_columns
from .index import (
    _discover_index_files,
    append_index,
    compact_index,
    create_index,
    init_index_table,
)
from .migration import migrate_view
from .page_reader import ParquetContentReader
from .types import INDEX_EXTENSION, IndexStorage

logger = getLogger(__name__)


PARQUET_TRANSCRIPTS_GLOB = "*.parquet"
CHUNK_SIZE = 64 * 1024  # 64KB chunks for streaming


_page_reader_fallback_warned = False


def _log_page_reader_fallback(path: str, ex: Exception) -> None:
    """Record a page-reader fallback: once as a warning, then at trace level.

    A silent permanent fallback would look exactly like a working reader,
    only slower, so the first one is visible without logging every read.
    """
    global _page_reader_fallback_warned
    if not _page_reader_fallback_warned:
        _page_reader_fallback_warned = True
        logger.warning(
            f"Parquet page reader falling back to DuckDB (first occurrence, "
            f"further fallbacks logged at trace level): {path}: {ex}"
        )
    trace_message(
        logger, "Scout Parquet Page Reader", f"Falling back to DuckDB for {path}: {ex}"
    )


def _close_reader_quietly(reader: ParquetContentReader) -> None:
    """Close a reader we are abandoning; a close failure is never the story."""
    with contextlib.suppress(Exception):
        reader.close()


def _cell_or_default(cell: Iterator[bytes] | None, default: bytes) -> Iterator[bytes]:
    """Yield a cell's bytes, or the default for NULL/absent/empty cells.

    Matches the DuckDB path's truthiness check: an empty-string cell renders
    as the default, exactly like `if messages_json:` does on the fallback.
    """
    if cell is None:
        yield default
        return
    first = next(cell, None)
    if not first:
        yield default
        return
    yield first
    yield from cell


@dataclass
class _PageReaderContent:
    """Resolved page-reader cell streams for one read() call."""

    reader: ParquetContentReader
    messages: Iterator[bytes] | None
    events: Iterator[bytes] | None
    events_data: Iterator[bytes] | None
    timelines: Iterator[bytes] | None

    async def stream_content_bytes(self) -> AsyncIterator[bytes]:
        yield b'{"messages": '
        for piece in _cell_or_default(self.messages, b"[]"):
            yield piece
        yield b', "events": '
        for piece in _cell_or_default(self.events, b"[]"):
            yield piece
        # events_data precedes timelines: pools must resolve before stored
        # timelines bind to the events.
        for key, cell in (
            (b', "events_data": ', self.events_data),
            (b', "timelines": ', self.timelines),
        ):
            first = next(cell, None) if cell is not None else None
            if first:
                yield key
                yield first
                assert cell is not None
                for piece in cell:
                    yield piece
        yield b"}"

    def close(self) -> None:
        _close_reader_quietly(self.reader)


class _ParquetStreamContextManager:
    """Streams messages/events JSON from one parquet file.

    Reads through the page reader, or through a DuckDB connection of its own
    when the reader cannot handle the file. Neither uses the parent view, so
    the view can close before data is consumed.
    """

    def __init__(
        self,
        parquet_path: str,
        transcript_id: str,
    ) -> None:
        self._parquet_path = parquet_path
        self._transcript_id = transcript_id
        self._conn: duckdb.DuckDBPyConnection | None = None

    async def __aenter__(self) -> "_ParquetStreamContextManager":
        return self

    def _duckdb_conn(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            self._conn = duckdb.connect(":memory:")
            if not self._parquet_path.startswith(("s3://", "hf://")):
                restrict_external_access(self._conn, allowed_paths=[self._parquet_path])
        return self._conn

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Explicitly close resources. Safe to call multiple times or after __aexit__."""
        if hasattr(self, "_generator"):
            await self._generator.aclose()
        if self._conn:
            self._conn.close()
            self._conn = None

    def __aiter__(self) -> "_ParquetStreamContextManager":
        return self

    async def __anext__(self) -> bytes:
        # This is called repeatedly - we need to yield chunks
        # Use a generator approach via internal state
        if not hasattr(self, "_generator"):
            self._generator = self._stream_chunks()
        try:
            return await self._generator.__anext__()
        except StopAsyncIteration:
            raise

    async def _stream_chunks_duckdb(self) -> AsyncIterator[bytes]:
        """Stream JSON chunks from DuckDB (fallback path)."""
        conn = self._duckdb_conn()

        try:
            sql = (
                "SELECT messages, events, events_data, timelines"
                " FROM read_parquet(?, union_by_name=true)"
                " WHERE transcript_id = ?"
            )
            result = conn.execute(
                sql,
                [escape_duckdb_glob(self._parquet_path), self._transcript_id],
            ).fetchone()
        except duckdb.BinderException:
            # Old file missing events_data/timelines columns — retry without
            try:
                sql = (
                    "SELECT messages, events, events_data"
                    " FROM read_parquet(?, union_by_name=true)"
                    " WHERE transcript_id = ?"
                )
                result = conn.execute(
                    sql,
                    [escape_duckdb_glob(self._parquet_path), self._transcript_id],
                ).fetchone()
            except duckdb.BinderException:
                try:
                    sql = (
                        "SELECT messages, events"
                        " FROM read_parquet(?, union_by_name=true)"
                        " WHERE transcript_id = ?"
                    )
                    result = conn.execute(
                        sql,
                        [
                            escape_duckdb_glob(self._parquet_path),
                            self._transcript_id,
                        ],
                    ).fetchone()
                except duckdb.BinderException:
                    result = None

        messages_json: str | None = None
        events_json: str | None = None
        events_data_json: str | None = None
        timelines_json: str | None = None

        if result:
            messages_json = result[0]
            events_json = result[1]
            if len(result) > 2:
                events_data_json = result[2]
            if len(result) > 3:
                timelines_json = result[3]

        yield b'{"messages": '
        if messages_json:
            messages_bytes = messages_json.encode("utf-8")
            for i in range(0, len(messages_bytes), CHUNK_SIZE):
                yield messages_bytes[i : i + CHUNK_SIZE]
        else:
            yield b"[]"

        yield b', "events": '
        if events_json:
            events_bytes = events_json.encode("utf-8")
            for i in range(0, len(events_bytes), CHUNK_SIZE):
                yield events_bytes[i : i + CHUNK_SIZE]
        else:
            yield b"[]"

        yield b', "events_data": '
        if events_data_json:
            ed_bytes = events_data_json.encode("utf-8")
            for i in range(0, len(ed_bytes), CHUNK_SIZE):
                yield ed_bytes[i : i + CHUNK_SIZE]
        else:
            yield b"null"

        if timelines_json:
            yield b', "timelines": '
            timelines_bytes = timelines_json.encode("utf-8")
            for i in range(0, len(timelines_bytes), CHUNK_SIZE):
                yield timelines_bytes[i : i + CHUNK_SIZE]
        else:
            yield b', "timelines": []'

        yield b"}"

    async def _stream_chunks(self) -> AsyncGenerator[bytes, None]:
        """Stream the content envelope, preferring the page reader.

        Falls back to DuckDB only if no bytes have been emitted yet, so a
        consumer can never observe a partial envelope followed by a restart.
        """
        emitted = False
        try:
            for chunk in self._page_reader_chunks():
                emitted = True
                yield chunk
            return
        except Exception as ex:
            if emitted:
                raise
            _log_page_reader_fallback(self._parquet_path, ex)
        async for chunk in self._stream_chunks_duckdb():
            yield chunk

    def _page_reader_chunks(self) -> Iterator[bytes]:
        reader = ParquetContentReader(self._parquet_path)
        try:
            location = reader.locate(self._transcript_id)
            names = reader.column_names()

            def cell(column: str) -> Iterator[bytes] | None:
                if location is None or column not in names:
                    return None
                return reader.stream_cell(location, column)

            # Resolve every cell before the first byte is emitted so any
            # unsupported shape falls back with no partial output.
            messages = cell("messages")
            events = cell("events")
            events_data = cell("events_data")
            timelines = cell("timelines")

            yield b'{"messages": '
            yield from _cell_or_default(messages, b"[]")
            yield b', "events": '
            yield from _cell_or_default(events, b"[]")
            yield b', "events_data": '
            yield from _cell_or_default(events_data, b"null")
            first = next(timelines, None) if timelines is not None else None
            if first:
                yield b', "timelines": '
                yield first
                assert timelines is not None
                yield from timelines
            else:
                yield b', "timelines": []'
            yield b"}"
        finally:
            # A close failure after the final byte must not raise with
            # emitted=True.
            _close_reader_quietly(reader)


class ParquetTranscriptInfo(TranscriptInfo):
    """TranscriptInfo with parquet filename for efficient content lookup."""

    filename: str


class ParquetTranscriptsDB(TranscriptsDB):
    """DuckDB-based transcript database using Parquet file storage.

    Stores transcript metadata in Parquet files for efficient querying,
    with content stored as JSON strings and loaded on-demand. Supports
    S3 storage with hybrid caching strategy.
    """

    def __init__(
        self,
        location: str,
        target_file_size_mb: float = 100,
        row_group_size: int = 25,
        query: Query | None = None,
        snapshot: ScanTranscripts | None = None,
        pool_dedup: bool = True,
        read_only: bool = False,
    ) -> None:
        """Initialize Parquet transcript database.

        Args:
            location: Directory path (local or S3) containing Parquet files.
            target_file_size_mb: Target size in MB for each Parquet file. Individual
                transcripts may cause files to exceed this limit. Can be fractional.
            row_group_size: Target row group size as a row count for Parquet files.
                Each transcript row can be 10-50 MB of JSON, so a small count
                (default 25) keeps row groups safely under Parquet's 2GB limit.
            query: Optional query to apply during table creation for optimization.
                If provided, WHERE conditions are pushed down to Parquet scan,
                and SHUFFLE/LIMIT are applied during table creation.
                Query-time filters are additive (AND combination).
            snapshot: Snapshot info. This is a mapping of transcript_id => filename
                which we can use to avoid crawling.
            pool_dedup: Condense repeated messages/calls into pools on write.
                Exposed for testing; production callers should leave as True.
            read_only: Restrict DuckDB external access after intended sources
                are registered.
        """
        self._location = location
        self._target_file_size_mb = target_file_size_mb
        self._row_group_size = row_group_size
        self._query = query
        self._snapshot = snapshot
        self._pool_dedup = pool_dedup
        self._read_only = read_only

        # could be called in a spawed worker where there are no fs deps yet
        ensure_filesystem_dependencies(location)

        # Note: Bloom filter support for transcript_id would be beneficial for point
        # lookups, but PyArrow doesn't yet support writing bloom filters (as of v21.0.0).
        # PR #37400 is in progress: https://github.com/apache/arrow/pull/37400
        # When available, add: bloom_filter_columns=['transcript_id'] to write_table calls.

        # State (initialized in connect)
        self._conn: duckdb.DuckDBPyConnection | None = None
        self._fs: AsyncFilesystem | None = None
        self._index_storage: IndexStorage | None = None
        self._transcript_ids: set[str] = set()
        self._file_columns_cache: dict[str, set[str]] = {}
        self._parquet_source_view: str | None = None
        self._migration_source_view: str | None = None
        self._exclude_clause: str = ""
        self._parquet_columns: set[str] = set()
        self._transcript_columns: set[str] = set()
        self._index_columns: set[str] = set()
        self._allowed_parquet_paths: set[str] = set()

    @override
    async def connect(self) -> None:
        """Initialize DuckDB connection and discover Parquet files."""
        if self._conn is not None:
            return

        with trace_action(
            logger,
            "Scout DuckDB Init",
            f"Initializing DuckDB connection for {self._location}.",
        ):
            # Create DuckDB connection
            self._conn = duckdb.connect(":memory:")

            # Disable progress bar (shows up during S3/HTTP operations)
            self._conn.execute("SET enable_progress_bar=false")

            # Enable Parquet metadata caching for better performance when querying same files
            # multiple times (e.g., SELECT for metadata, then read() for content)
            self._conn.execute("SET parquet_metadata_cache=true")

            # Initialize filesystem and cache
            assert self._location is not None
            if self._is_s3() or self._is_hf():
                # will use to enumerate files
                self._fs = AsyncFilesystem()

                # Install httpfs extension for S3 support
                self._conn.execute("INSTALL httpfs")
                self._conn.execute("LOAD httpfs")

                # Enable DuckDB's HTTP/S3 caching features for better performance
                self._conn.execute("SET enable_http_metadata_cache=true")
                self._conn.execute("SET http_keep_alive=true")
                self._conn.execute("SET http_timeout=30000")  # 30 seconds

                # auth
                if self._is_s3():
                    self._init_s3_auth()
                if self._is_hf():
                    self._init_hf_auth()

        # Initialize index storage for index operations
        self._index_storage = IndexStorage.create(
            location=self._location,
            fs=self._fs,
        )

        # Discover and register Parquet files
        await self._create_transcripts_table()

        if self._read_only:
            self._allowed_parquet_paths = set(await self._discover_parquet_files())
            restrict_external_access(
                self._conn,
                allowed_paths=sorted(self._allowed_parquet_paths),
            )

    @override
    async def disconnect(self) -> None:
        """Close DuckDB connection and cleanup resources."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

        if self._fs is not None:
            await self._fs.close()
            self._fs = None

    @override
    async def insert(
        self,
        transcripts: Iterable[Transcript]
        | AsyncIterable[Transcript]
        | Transcripts
        | pa.RecordBatchReader,
        session_id: str | None = None,
        commit: bool = True,
    ) -> None:
        """Insert transcripts, writing one Parquet file per batch.

        Transcript ids that are already in the database are not inserted.
        Each batch write also creates a corresponding index file. After all
        inserts complete, index files are compacted (if commit=True).

        Args:
            transcripts: Transcripts to insert (iterable, async iterable, source,
                or PyArrow RecordBatchReader for efficient Arrow-native insertion).
            session_id: Optional session ID to include in parquet filenames.
                Used for session-scoped compaction at commit time.
            commit: If True (default), commit after insert (compact + refresh view).
                If False, defer commit for batch operations. Call commit()
                explicitly when ready to finalize.
        """
        assert self._conn is not None
        assert self._index_storage is not None

        # if we don't yet have a list of transcript ids then query for one
        if len(self._transcript_ids) == 0:
            cursor = self._conn.execute("SELECT transcript_id FROM transcript_index")
            column_names = [desc[0] for desc in cursor.description]
            for cursor_row in cursor.fetchall():
                row_dict = dict(zip(column_names, cursor_row, strict=True))
                self._transcript_ids.add(row_dict["transcript_id"])

        # Check if index exists - if not but data exists, build index first
        idx_files = await _discover_index_files(self._index_storage)
        if not idx_files and len(self._transcript_ids) > 0:
            # Existing data but no index - build index from existing parquet files
            await create_index(self._conn, self._index_storage)

        # two insert codepaths, one for arrow batch, one for transcripts
        if isinstance(transcripts, pa.RecordBatchReader):
            await self._insert_from_record_batch_reader(transcripts, session_id)
        else:
            await self._insert_from_transcripts(transcripts, session_id)

        # Commit if requested (default behavior)
        if commit:
            await self.commit(session_id)

    @override
    async def commit(self, session_id: str | None = None) -> None:
        """Commit pending changes by compacting index files and refreshing view.

        This is called automatically when insert() is called with commit=True
        (the default). Only call this manually when using commit=False with
        insert() for batch operations.

        For parquet: refreshes the DuckDB view and compacts index files.

        Args:
            session_id: Optional session ID for session-scoped compaction.
                When provided, parquet files created during this session are
                compacted into fewer larger files before index compaction.
        """
        assert self._conn is not None
        assert self._index_storage is not None

        # Compact session files FIRST if session_id provided
        # This creates new compacted files and deletes old session files
        if session_id:
            try:
                await self._compact_session(session_id)
            except Exception as e:
                logger.warning(f"Session compaction failed (data is consistent): {e}")

        # Best-effort index compaction - merge index files
        try:
            await compact_index(self._conn, self._index_storage)
        except Exception as e:
            logger.warning(f"Index compaction failed (data is consistent): {e}")

        # Refresh the view AFTER compaction to reflect the final state.
        # Skip coverage check — transient staleness from parallel writers is expected.
        await self._create_transcripts_table(check_coverage=False)

    @override
    async def select(self, query: Query | None = None) -> AsyncIterator[TranscriptInfo]:
        """Query transcripts matching query.

        Args:
            query: Query with where/limit/shuffle/order_by criteria.

        Yields:
            TranscriptInfo instances (metadata only, no content).
        """
        assert self._conn is not None
        query = query or Query()

        # Merge order_by from init query if not in runtime query
        effective_query = query
        if not query.order_by and self._query and self._query.order_by:
            effective_query = Query(
                where=query.where,
                limit=query.limit,
                shuffle=query.shuffle,
                order_by=self._query.order_by,
            )

        # Build SQL suffix using Query
        suffix, params, register_shuffle = effective_query.to_sql_suffix(
            "duckdb",
            shuffle_column="transcript_id",
            available_columns=self._transcript_columns,
        )
        if register_shuffle:
            register_shuffle(self._conn)

        # Note: transcripts table already excludes messages/events, so just SELECT *
        sql = f"SELECT * FROM transcripts{suffix}"

        # Execute query and fetch all results immediately.
        # IMPORTANT: We must fetchall() before yielding because DuckDB cursors are
        # invalidated when other queries are executed on the same connection. Since
        # callers may execute read() queries between yields, we need to materialize
        # results upfront. This is safe because we're only fetching metadata (not
        # messages/events content), which has a small memory footprint per row.
        cursor = self._conn.execute(sql, params)
        column_names = [desc[0] for desc in cursor.description]
        rows = cursor.fetchall()
        for row in rows:
            row_dict = dict(zip(column_names, row, strict=True))

            # Extract reserved fields (optional fields use .get() for missing columns)
            transcript_id = row_dict["transcript_id"]
            transcript_source_type = row_dict.get("source_type")
            transcript_source_id = row_dict.get("source_id")
            transcript_source_uri = row_dict.get("source_uri")
            transcript_filename = row_dict["filename"]
            transcript_date = row_dict.get("date")
            transcript_task_set = row_dict.get("task_set")
            transcript_task_id = row_dict.get("task_id")
            transcript_task_repeat = row_dict.get("task_repeat")
            transcript_agent = row_dict.get("agent")
            transcript_agent_args = row_dict.get("agent_args")
            transcript_model = row_dict.get("model")
            transcript_model_options = row_dict.get("model_options")
            transcript_score = row_dict.get("score")
            transcript_score_explanation = row_dict.get("score_explanation")
            transcript_success = row_dict.get("success")
            transcript_message_count = row_dict.get("message_count")
            transcript_total_time = row_dict.get("total_time")
            transcript_total_tokens = row_dict.get("total_tokens")
            transcript_error = row_dict.get("error")
            transcript_limit = row_dict.get("limit")
            transcript_trust_content = row_dict.get("trust_content")
            transcript_messages_from = row_dict.get("messages_from")

            # resolve json
            if transcript_agent_args is not None:
                transcript_agent_args = json.loads(transcript_agent_args)
            if transcript_model_options is not None:
                transcript_model_options = json.loads(transcript_model_options)
            if transcript_messages_from is not None:
                transcript_messages_from = json.loads(transcript_messages_from)
            if isinstance(transcript_score, str) and (
                transcript_score.startswith("{") or transcript_score.startswith("[")
            ):
                transcript_score = json.loads(transcript_score)

            # Reconstruct metadata from all non-reserved columns
            # Use LazyJSONDict to defer JSON parsing until values are accessed
            metadata_dict = {
                col: value
                for col, value in row_dict.items()
                if col not in reserved_columns() and value is not None
            }
            lazy_metadata = LazyJSONDict(metadata_dict)

            # Use normal constructor for type validation/coercion, then inject
            # LazyJSONDict for metadata for lazy parsing behavior
            info = ParquetTranscriptInfo(
                transcript_id=transcript_id,
                source_type=transcript_source_type,
                source_id=transcript_source_id,
                source_uri=transcript_source_uri,
                date=transcript_date,
                task_set=transcript_task_set,
                task_id=transcript_task_id,
                task_repeat=transcript_task_repeat,
                agent=transcript_agent,
                agent_args=transcript_agent_args,
                model=transcript_model,
                model_options=transcript_model_options,
                score=transcript_score,
                score_explanation=transcript_score_explanation,
                success=transcript_success,
                message_count=transcript_message_count,
                total_time=transcript_total_time,
                total_tokens=transcript_total_tokens,
                error=transcript_error,
                limit=transcript_limit,
                trust_content=transcript_trust_content,
                messages_from=transcript_messages_from,
                metadata={},
                filename=transcript_filename,
            )
            object.__setattr__(info, "metadata", lazy_metadata)
            yield info

    @override
    async def count(self, query: Query | None = None) -> int:
        assert self._conn is not None
        query = query or Query()
        # For count, only WHERE matters (ignore limit/shuffle/order_by)
        count_query = Query(where=query.where)
        suffix, params, _ = count_query.to_sql_suffix("duckdb")
        sql = f"SELECT COUNT(*) FROM transcripts{suffix}"
        result = self._conn.execute(sql, params).fetchone()
        assert result is not None
        return int(result[0])

    @override
    async def distinct(
        self, column: str, condition: Condition | None
    ) -> list[ScalarValue]:
        assert self._conn is not None
        col_name = validate_column(column, self._transcript_columns)
        quoted_column = quote_identifier(col_name)
        if condition is not None:
            where_sql, params = condition_as_sql(condition, "duckdb")
            sql = (
                f"SELECT DISTINCT {quoted_column} FROM transcripts "
                f"WHERE {where_sql} ORDER BY {quoted_column} ASC"
            )
        else:
            params = []
            sql = (
                f"SELECT DISTINCT {quoted_column} FROM transcripts "
                f"ORDER BY {quoted_column} ASC"
            )
        result = self._conn.execute(sql, params).fetchall()
        return [row[0] for row in result]

    @override
    async def transcript_ids(self, query: Query | None = None) -> dict[str, str | None]:
        """Get transcript IDs matching query.

        Optimized implementation that queries directly from the index table
        when no WHERE conditions are specified, avoiding Parquet file access.

        Args:
            query: Query with where/limit/shuffle/order_by criteria.

        Returns:
            Dict of transcript IDs and parquet filenames
        """
        assert self._conn is not None
        query = query or Query()

        if not query.where:
            # No conditions - query index table directly (faster, in-memory)
            # Build a query for the index table (only shuffle/limit/order_by matter)
            index_query = Query(
                limit=query.limit,
                shuffle=query.shuffle,
                order_by=query.order_by,
            )
            suffix, params, register_shuffle = index_query.to_sql_suffix(
                "duckdb",
                shuffle_column="transcript_id",
                available_columns=self._index_columns,
            )
            if register_shuffle:
                register_shuffle(self._conn)

            sql = f"SELECT transcript_id, filename FROM transcript_index{suffix}"
            result = self._conn.execute(sql, params).fetchall()
            return {row[0]: row[1] for row in result}
        else:
            # Has conditions - need to query VIEW for metadata filtering
            transcript_ids: dict[str, str | None] = {}
            async for info in self.select(query):
                parquet_info = cast(ParquetTranscriptInfo, info)
                transcript_ids[parquet_info.transcript_id] = parquet_info.filename

            return transcript_ids

    def _reader_content_size(
        self, reader: ParquetContentReader, transcript_id: str
    ) -> int:
        """UTF-8 byte size of messages+events+events_data on an open reader."""
        location = reader.locate(transcript_id)
        if location is None:
            return 0
        names = reader.column_names()
        return sum(
            reader.cell_size(location, column)
            for column in ("messages", "events", "events_data")
            if column in names
        )

    def _get_content_size(self, full_path: str, transcript_id: str) -> int:
        """UTF-8 byte size of messages+events+events_data for a transcript."""
        try:
            with ParquetContentReader(full_path) as reader:
                return self._reader_content_size(reader, transcript_id)
        except Exception as ex:
            _log_page_reader_fallback(full_path, ex)
        assert self._conn is not None
        try:
            result = self._conn.execute(
                """
                SELECT COALESCE(strlen(messages), 0) + COALESCE(strlen(events), 0)
                     + COALESCE(strlen(events_data), 0)
                FROM read_parquet(?) WHERE transcript_id = ?
                """,
                [escape_duckdb_glob(full_path), transcript_id],
            ).fetchone()
        except duckdb.BinderException:
            result = self._conn.execute(
                """
                SELECT COALESCE(strlen(messages), 0) + COALESCE(strlen(events), 0)
                FROM read_parquet(?) WHERE transcript_id = ?
                """,
                [escape_duckdb_glob(full_path), transcript_id],
            ).fetchone()
        return result[0] if result else 0

    def _open_content_reader(self, full_path: str) -> ParquetContentReader | None:
        """Open a page reader, or None (logged) if it cannot be opened."""
        try:
            return ParquetContentReader(full_path)
        except Exception as ex:
            _log_page_reader_fallback(full_path, ex)
            return None

    def _page_reader_content(
        self, reader: ParquetContentReader, transcript_id: str, columns: list[str]
    ) -> _PageReaderContent | None:
        """Open content cell streams on an already-open page reader.

        Returns None when anything at all goes wrong (closing the reader);
        the caller then uses the DuckDB path.
        """
        full_path = reader.path
        try:
            location = reader.locate(transcript_id)
            if location is None:
                # stale index: let the DuckDB branch report not-found
                _close_reader_quietly(reader)
                return None
            names = reader.column_names()

            def cell(column: str) -> Iterator[bytes] | None:
                if column not in columns or column not in names:
                    return None
                return reader.stream_cell(location, column)

            return _PageReaderContent(
                reader=reader,
                messages=cell("messages"),
                events=cell("events"),
                events_data=cell("events_data"),
                timelines=cell("timelines"),
            )
        except Exception as ex:
            _close_reader_quietly(reader)
            _log_page_reader_fallback(full_path, ex)
            return None

    @override
    async def read(
        self,
        t: TranscriptInfo,
        content: TranscriptContent,
        max_bytes: int | None = None,
    ) -> Transcript:
        """Load full transcript content.

        Args:
            t: TranscriptInfo identifying the transcript.
            content: Filter for which messages/events to load.
            max_bytes: Max content size in bytes. Raises TranscriptTooLargeError if exceeded.

        Returns:
            Full Transcript with filtered content.
        """
        assert self._conn is not None

        def transcript_no_content() -> Transcript:
            return Transcript.model_construct(
                transcript_id=t.transcript_id,
                source_type=t.source_type,
                source_id=t.source_id,
                source_uri=t.source_uri,
                date=t.date,
                task_set=t.task_set,
                task_id=t.task_id,
                task_repeat=t.task_repeat,
                agent=t.agent,
                agent_args=t.agent_args,
                model=t.model,
                model_options=t.model_options,
                score=t.score,
                score_explanation=t.score_explanation,
                success=t.success,
                message_count=t.message_count,
                total_time=t.total_time,
                total_tokens=t.total_tokens,
                error=t.error,
                limit=t.limit,
                trust_content=t.trust_content,
                messages_from=t.messages_from,
                metadata=t.metadata,
            )

        with trace_action(
            logger, "Scout Parquet Read", f"Reading from {t.transcript_id}"
        ):
            # Determine which columns we need to read
            need_messages = content.messages is not None
            need_timelines = content.timeline is not None
            # Stored timelines reference events by UUID, so resolving them
            # needs the events even when none were requested.
            need_events = content.events is not None or need_timelines

            if not need_messages and not need_events and not need_timelines:
                # No content needed - use model_construct to preserve LazyJSONDict
                return transcript_no_content()

            # Build column list for SELECT
            columns = []
            if need_messages:
                columns.append("messages")
            if need_events:
                columns.append("events")
            if need_timelines:
                columns.append("timelines")
            # events_data piggybacks on events — needed for pool resolution
            if need_events:
                columns.append("events_data")

            # First, get the filename from the index table (fast indexed lookup)
            filename_result = self._conn.execute(
                "SELECT filename FROM transcript_index WHERE transcript_id = ?",
                [t.transcript_id],
            ).fetchone()

            if not filename_result:
                # Transcript not found in metadata table - use model_construct to preserve LazyJSONDict
                return transcript_no_content()

            # Now read content from just that specific file (targeted I/O)
            # This avoids scanning all files - only reads from the one file containing this transcript
            # The index stores relative filenames, so we need to construct the full path
            relative_filename = filename_result[0]
            full_path = self._full_parquet_path(relative_filename)

            # One reader serves both the max_bytes gate and the content, so a
            # gated read does not open (and re-locate) the file twice.
            reader = self._open_content_reader(full_path)

            # Check size limit before loading content
            if max_bytes is not None:
                content_size: int | None = None
                if reader is not None:
                    try:
                        content_size = self._reader_content_size(
                            reader, t.transcript_id
                        )
                    except Exception as ex:
                        _close_reader_quietly(reader)
                        reader = None
                        _log_page_reader_fallback(full_path, ex)
                if content_size is None:
                    content_size = self._get_content_size(full_path, t.transcript_id)
                if content_size > max_bytes:
                    if reader is not None:
                        _close_reader_quietly(reader)
                    raise TranscriptTooLargeError(
                        t.transcript_id, content_size, max_bytes
                    )

            page_content = (
                None
                if reader is None
                else self._page_reader_content(reader, t.transcript_id, columns)
            )
            try:
                if page_content is not None:
                    content_stream: AsyncIterator[bytes] = (
                        page_content.stream_content_bytes()
                    )
                else:
                    # Try optimistic read first (fast path for files with all columns)
                    try:
                        sql = (
                            "SELECT "
                            + ", ".join(quote_identifier(column) for column in columns)
                            + " FROM read_parquet(?, union_by_name=true) "
                            "WHERE transcript_id = ?"
                        )
                        result = self._conn.execute(
                            sql, [escape_duckdb_glob(full_path), t.transcript_id]
                        ).fetchone()
                        columns_read = columns  # All requested columns were available
                    except duckdb.BinderException:
                        # Column doesn't exist - check which ones are available (cached)
                        available = self._get_available_content_columns(full_path)
                        columns_read = [c for c in columns if c in available]

                        if not columns_read:
                            # No content columns available - return empty content
                            return transcript_no_content()

                        # Retry with only available columns
                        sql = (
                            "SELECT "
                            + ", ".join(
                                quote_identifier(column) for column in columns_read
                            )
                            + " FROM read_parquet(?, union_by_name=true) "
                            "WHERE transcript_id = ?"
                        )
                        result = self._conn.execute(
                            sql, [escape_duckdb_glob(full_path), t.transcript_id]
                        ).fetchone()

                    if not result:
                        # Transcript not found - use model_construct to preserve LazyJSONDict
                        return transcript_no_content()

                    # Extract column values based on which columns were actually read
                    messages_json: str | None = None
                    events_json: str | None = None
                    timelines_json: str | None = None
                    events_data_json: str | None = None

                    col_idx = 0
                    if "messages" in columns_read:
                        messages_json = result[col_idx]
                        col_idx += 1
                    if "events" in columns_read:
                        events_json = result[col_idx]
                        col_idx += 1
                    if "timelines" in columns_read:
                        timelines_json = result[col_idx]
                        col_idx += 1
                    if "events_data" in columns_read:
                        events_data_json = result[col_idx]
                        col_idx += 1

                    # Stream combined JSON construction
                    async def stream_content_bytes() -> AsyncIterator[bytes]:
                        """Stream construction of combined JSON object."""
                        chunk_size = 64 * 1024

                        yield b'{"messages": '
                        if messages_json:
                            messages_bytes = messages_json.encode("utf-8")
                            for i in range(0, len(messages_bytes), chunk_size):
                                yield messages_bytes[i : i + chunk_size]
                        else:
                            yield b"[]"

                        yield b', "events": '
                        if events_json:
                            events_bytes = events_json.encode("utf-8")
                            for i in range(0, len(events_bytes), chunk_size):
                                yield events_bytes[i : i + chunk_size]
                        else:
                            yield b"[]"

                        # Streamed rather than expanded afterwards: pools must resolve
                        # before stored timelines bind to the events.
                        if events_data_json:
                            yield b', "events_data": '
                            events_data_bytes = events_data_json.encode("utf-8")
                            for i in range(0, len(events_data_bytes), chunk_size):
                                yield events_data_bytes[i : i + chunk_size]

                        if timelines_json:
                            yield b', "timelines": '
                            timelines_bytes = timelines_json.encode("utf-8")
                            for i in range(0, len(timelines_bytes), chunk_size):
                                yield timelines_bytes[i : i + chunk_size]

                        yield b"}"

                    content_stream = stream_content_bytes()

                # When timelines are requested, load all events so that
                # stored timeline UUID references can be resolved (stored
                # timelines may reference any event type, not just the
                # filtered subset).
                events_filter = (
                    "all" if content.timeline is not None else content.events
                )
                transcript = await load_filtered_transcript(
                    content_stream,
                    t,
                    content.messages,
                    events_filter,
                    metadata=content.metadata is not False,
                )

                # Fallback: if timelines were requested but not stored, build from events
                if (
                    content.timeline is not None
                    and not transcript.timelines
                    and transcript.events
                ):
                    from inspect_ai.event import timeline_build

                    from ...util import filter_timelines

                    raw_timeline = timeline_build(transcript.events)
                    timelines = filter_timelines([raw_timeline], content.timeline)
                    transcript = transcript.model_copy(update={"timelines": timelines})

                # Filter events back down to what the scanner requested
                # (we loaded "all" above only for timeline resolution).
                if (
                    content.timeline is not None
                    and content.events is not None
                    and content.events != "all"
                ):
                    from ...util import filter_list

                    transcript = transcript.model_copy(
                        update={
                            "events": filter_list(transcript.events, content.events)
                        }
                    )

                return transcript
            finally:
                if page_content is not None:
                    page_content.close()

    @override
    async def read_messages_events(
        self, t: TranscriptInfo
    ) -> TranscriptMessagesAndEvents:
        assert self._conn is not None

        # Get filename from index (must happen now while connection is open)
        filename_result = self._conn.execute(
            "SELECT filename FROM transcript_index WHERE transcript_id = ?",
            [t.transcript_id],
        ).fetchone()

        if not filename_result:
            empty_json = b'{"messages": [], "events": []}'
            return TranscriptMessagesAndEvents(
                data=BytesContextManager(empty_json),
                compression_method=None,
                uncompressed_size=len(empty_json),
            )

        relative_filename = filename_result[0]
        full_path = self._full_parquet_path(relative_filename)

        # Get size upfront for API limit checks (must happen now)
        content_size = self._get_content_size(full_path, t.transcript_id)

        return TranscriptMessagesAndEvents(
            data=_ParquetStreamContextManager(full_path, t.transcript_id),
            compression_method=None,
            uncompressed_size=content_size,
        )

    async def _insert_from_transcripts(
        self,
        transcripts: Iterable[Transcript] | AsyncIterable[Transcript] | Transcripts,
        session_id: str | None = None,
    ) -> None:
        batch: list[dict[str, Any]] = []
        current_batch_size = 0
        target_size_bytes = self._target_file_size_mb * 1024 * 1024

        with display().text_progress("Transcript", True) as progress:
            async for transcript in self._as_async_iterator(transcripts):
                progress.update(text=transcript.transcript_id)

                # Serialize once for both size calculation and writing
                row = self._transcript_to_row(transcript, pool_dedup=self._pool_dedup)
                row_size = self._estimate_row_size(row)

                # Add transcript ID for duplicate tracking
                self._transcript_ids.add(transcript.transcript_id)

                # Write batch if adding this row would exceed target size
                if (
                    current_batch_size > 0
                    and current_batch_size + row_size >= target_size_bytes
                ):
                    await self._write_parquet_batch(batch, session_id)
                    batch = []
                    current_batch_size = 0

                # Add row to batch
                batch.append(row)
                current_batch_size += row_size

            # write any leftover elements
            if batch:
                await self._write_parquet_batch(batch, session_id)

    async def _insert_from_record_batch_reader(
        self, reader: pa.RecordBatchReader, session_id: str | None = None
    ) -> None:
        """Insert transcripts from Arrow RecordBatchReader.

        Filters duplicates, respects file size limits, validates schema.

        Args:
            reader: PyArrow RecordBatchReader containing transcript data.
            session_id: Optional session ID to include in parquet filenames.
        """
        # Validate schema once
        self._validate_record_batch_schema(reader.schema)

        # Build exclude array for duplicate filtering (explicit type for empty set)
        assert self._transcript_ids is not None
        exclude_array = pa.array(self._transcript_ids, type=pa.string())

        # Batch accumulation state
        accumulated_batches: list[pa.RecordBatch] = []
        accumulated_size = 0
        target_size_bytes = self._target_file_size_mb * 1024 * 1024
        total_rows = 0

        with display().text_progress("Rows", True) as progress:
            for batch in reader:
                # Filter out duplicates
                is_duplicate = pc.is_in(
                    batch.column("transcript_id"), value_set=exclude_array
                )
                mask = pc.invert(is_duplicate)
                filtered_batch = batch.filter(mask)

                # Skip if all rows were duplicates
                if filtered_batch.num_rows == 0:
                    continue

                # Track new IDs for subsequent batches (cast is safe - schema validated)
                new_ids = cast(
                    list[str], filtered_batch.column("transcript_id").to_pylist()
                )
                self._transcript_ids.update(new_ids)
                exclude_array = pa.array(self._transcript_ids, type=pa.string())

                # Update progress
                total_rows += filtered_batch.num_rows
                progress.update(text=str(total_rows))

                # Estimate batch size
                batch_size = self._estimate_batch_size(filtered_batch)

                # Write if adding this batch would exceed target size
                if (
                    accumulated_size > 0
                    and accumulated_size + batch_size >= target_size_bytes
                ):
                    await self._write_arrow_batch(accumulated_batches, session_id)
                    accumulated_batches = []
                    accumulated_size = 0

                # Accumulate batch
                accumulated_batches.append(filtered_batch)
                accumulated_size += batch_size

            # Write remainder
            if accumulated_batches:
                await self._write_arrow_batch(accumulated_batches, session_id)

    def _transcript_to_row(
        self, transcript: Transcript, *, pool_dedup: bool = True
    ) -> dict[str, Any]:
        """Convert Transcript to Parquet row dict with flattened metadata.

        Args:
            transcript: Transcript to convert.
            pool_dedup: Condense repeated messages/calls into pools.

        Returns:
            Dict with Parquet column values.
        """
        from inspect_ai.event import timeline_dump

        # Validate metadata keys don't conflict with reserved names
        _validate_metadata_keys(transcript.metadata)

        # Serialize messages as JSON array
        messages_array = [msg.model_dump() for msg in transcript.messages]

        if pool_dedup:
            condensed_events, events_data = condense_events(transcript.events)
            # Compact JSON to reduce storage: pretty-printing significantly
            # increases the size of structures like range-encoded input_refs.
            events_json = to_json_str_compact(condensed_events)
            events_data_json = to_json_str_compact(events_data)
        else:
            events_json = json.dumps(
                [event.model_dump() for event in transcript.events]
            )
            events_data_json = None

        # Start with reserved fields
        row: dict[str, Any] = {
            "transcript_id": transcript.transcript_id,
            "source_type": transcript.source_type,
            "source_id": transcript.source_id,
            "source_uri": transcript.source_uri,
            "date": transcript.date,
            "task_set": transcript.task_set,
            "task_id": transcript.task_id,
            "task_repeat": transcript.task_repeat,
            "agent": transcript.agent,
            "agent_args": json.dumps(transcript.agent_args)
            if transcript.agent_args is not None
            else None,
            "model": transcript.model,
            "model_options": json.dumps(transcript.model_options)
            if transcript.model_options is not None
            else None,
            "score": (
                json.dumps(transcript.score)
                if isinstance(transcript.score, (dict, list))
                else (str(transcript.score) if transcript.score is not None else None)
            ),
            "score_explanation": transcript.score_explanation,
            "success": transcript.success,
            "message_count": transcript.message_count,
            "total_time": transcript.total_time,
            "total_tokens": transcript.total_tokens,
            "error": transcript.error,
            "limit": transcript.limit,
            "trust_content": transcript.trust_content,
            "messages_from": json.dumps(transcript.messages_from)
            if transcript.messages_from is not None
            else None,
            "messages": json.dumps(messages_array),
            "events": events_json,
            "timelines": (
                json.dumps([timeline_dump(tl) for tl in transcript.timelines])
                if transcript.timelines
                else None
            ),
            "events_data": events_data_json,
        }

        # Flatten metadata: add each key as a column
        for key, value in transcript.metadata.items():
            if value is None:
                row[key] = None
            elif isinstance(value, (dict, list)):
                # Complex types: serialize to JSON string
                row[key] = to_json(value, fallback=str).decode("utf-8")
            elif isinstance(value, (str, int, float, bool)):
                # Scalar types: store directly
                row[key] = value
            else:
                # Unknown types: convert to string
                row[key] = str(value)

        return row

    def _estimate_row_size(self, row: dict[str, Any]) -> int:
        """Estimate size of serialized row in bytes.

        Note: Row values are already serialized by _transcript_to_row(),
        so complex types (dict/list) are JSON strings.

        Args:
            row: Row dict from _transcript_to_row().

        Returns:
            Estimated size in bytes (accounting for compression).
        """
        json_array_size = 0  # messages, events - compress very well
        other_size = 0  # metadata fields - compress modestly

        for key, value in row.items():
            if value is None:
                continue  # NULL values have minimal overhead
            elif isinstance(value, str):
                if key in CONTENT_COLUMNS:
                    json_array_size += len(value)
                else:
                    other_size += len(value)
            elif isinstance(value, bool):
                other_size += 1  # Boolean stored as 1 byte
            elif isinstance(value, (int, float)):
                other_size += 8  # 64-bit numeric types

        # JSON arrays (messages/events) compress extremely well (~25x with zstd)
        # Metadata fields compress more modestly (~5x)
        return int(json_array_size * 0.04 + other_size * 0.2)

    def _estimate_batch_size(self, batch: pa.RecordBatch) -> int:
        """Estimate size of Arrow batch in bytes.

        Estimates compressed size by applying different compression factors
        to JSON array columns (messages/events) vs other columns.

        Args:
            batch: PyArrow RecordBatch to estimate size for.

        Returns:
            Estimated size in bytes (accounting for compression).
        """
        json_array_size = 0
        other_size = 0

        for i, name in enumerate(batch.schema.names):
            col_size = batch.column(i).nbytes
            if name in CONTENT_COLUMNS:
                json_array_size += col_size
            else:
                other_size += col_size

        # JSON arrays (messages/events) compress extremely well (~25x with zstd)
        # Metadata fields compress more modestly (~5x)
        return int(json_array_size * 0.04 + other_size * 0.2)

    def _validate_record_batch_schema(self, schema: pa.Schema) -> None:
        """Validate that RecordBatch schema meets requirements.

        Requirements:
        - transcript_id column must exist and be string type
        - Optional columns must match their expected types if present

        Args:
            schema: PyArrow schema to validate.

        Raises:
            ValueError: If schema doesn't meet requirements.
        """
        # Check required columns exist
        for field in TRANSCRIPT_SCHEMA_FIELDS:
            if field.required and field.name not in schema.names:
                raise ValueError(
                    f"RecordBatch schema must contain '{field.name}' column"
                )

        # Validate types for columns that are present
        for field in TRANSCRIPT_SCHEMA_FIELDS:
            if field.name not in schema.names:
                continue

            col_type = schema.field(field.name).type
            expected_type = field.pyarrow_type

            # String columns: allow both string and large_string (backward compat)
            if pa.types.is_string(expected_type) or pa.types.is_large_string(
                expected_type
            ):
                if col_type not in (pa.string(), pa.large_string()):
                    raise ValueError(
                        f"'{field.name}' column must be string type, got {col_type}"
                    )
            # Boolean columns
            elif expected_type == pa.bool_():
                if col_type != pa.bool_():
                    raise ValueError(
                        f"'{field.name}' column must be bool type, got {col_type}"
                    )
            # Float columns: allow any floating type
            elif expected_type == pa.float64():
                if not pa.types.is_floating(col_type):
                    raise ValueError(
                        f"'{field.name}' column must be float type, got {col_type}"
                    )
            # Integer columns: allow any integer type
            elif expected_type == pa.int64():
                if not pa.types.is_integer(col_type):
                    raise ValueError(
                        f"'{field.name}' column must be integer type, got {col_type}"
                    )

    def _ensure_required_columns(self, table: pa.Table) -> pa.Table:
        """Add missing optional columns as null-filled columns.

        Ensures all optional reserved columns exist in the table for
        schema consistency when writing Parquet files.

        Args:
            table: PyArrow table to normalize.

        Returns:
            Table with all optional columns present (null-filled if missing).
        """
        # Add missing columns using types from central schema definition
        for field in TRANSCRIPT_SCHEMA_FIELDS:
            if field.name not in table.column_names:
                # ignore needed because mypy stubs are overly strict about nulls()
                null_array = pa.nulls(len(table), type=field.pyarrow_type)  # type: ignore[call-overload]
                table = table.append_column(field.name, null_array)

        return table

    def _get_available_content_columns(self, filename: str) -> set[str]:
        """Get available content columns for a file, with caching.

        Args:
            filename: Path to the Parquet file.

        Returns:
            Set of column names available in the file.
        """
        if filename not in self._file_columns_cache:
            assert self._conn is not None
            schema_result = self._conn.execute(
                "SELECT column_name FROM (DESCRIBE SELECT * FROM read_parquet(?))",
                [escape_duckdb_glob(filename)],
            ).fetchall()
            self._file_columns_cache[filename] = {row[0] for row in schema_result}
        return self._file_columns_cache[filename]

    def _write_parquet_file(self, table: pa.Table, path: str) -> None:
        """Write PyArrow table to Parquet file with standard settings.

        Args:
            table: PyArrow table to write.
            path: Destination file path.
        """
        pq.write_table(
            table,
            path,
            compression="zstd",
            # Content cells must be page-addressable for the page reader:
            # with use_dictionary=True every content cell of a row group
            # lands in ONE dictionary page, and parquet-cpp checks
            # data_page_size only once per write batch (default 1024 values),
            # so write_batch_size=1 makes the check per-value. Layout
            # contract: a cell crossing data_page_size is always LAST in its
            # page, may share it with up to ~data_page_size of preceding
            # small cells, and two crossing cells never share a page. The
            # reader does not rely on this layout for correctness (it walks
            # whatever it finds), only for efficiency. write_batch_size is a
            # global writer property — keep these kwargs local to this
            # writer.
            use_dictionary=[  # type: ignore[arg-type]  # pyarrow-stubs says bool; pyarrow also takes a column list
                column for column in table.column_names if column not in CONTENT_COLUMNS
            ],
            write_batch_size=1,
            row_group_size=self._row_group_size,
            write_statistics=True,
        )

    def _generate_parquet_filename(self, session_id: str | None = None) -> str:
        """Generate parquet filename with optional session_id prefix.

        Args:
            session_id: Optional session ID to include in filename for grouping.

        Returns:
            Filename like 'transcripts_{session_id}_{timestamp}_{uuid}.parquet'
            or 'transcripts_{timestamp}_{uuid}.parquet' if no session_id.
        """
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        file_uuid = uuid.uuid4().hex[:8]
        if session_id:
            return f"transcripts_{session_id}_{timestamp}_{file_uuid}.parquet"
        else:
            return f"transcripts_{timestamp}_{file_uuid}.parquet"

    async def _write_table_to_storage(self, table: pa.Table, filename: str) -> str:
        """Write PyArrow table to storage (S3 or local).

        Args:
            table: PyArrow table to write.
            filename: Parquet filename (without path).

        Returns:
            Full path to the written parquet file.
        """
        assert self._location is not None

        if self._location.startswith("s3://"):
            parquet_path = f"{self._location.rstrip('/')}/{filename}"

            # For S3, write to temp file then upload
            with tempfile.NamedTemporaryFile(
                suffix=".parquet", delete=False
            ) as tmp_file:
                tmp_path = tmp_file.name

            try:
                self._write_parquet_file(table, tmp_path)
                assert self._fs is not None
                await self._fs.write_file(parquet_path, Path(tmp_path).read_bytes())
            finally:
                Path(tmp_path).unlink(missing_ok=True)
        else:
            # Local file system
            output_path = Path(self._location) / filename
            output_path.parent.mkdir(parents=True, exist_ok=True)
            parquet_path = output_path.as_posix()
            # Keep incomplete fragments outside the reader's *.parquet glob.
            local_tmp_path = output_path.parent / f".tmp_{uuid.uuid4().hex}"
            try:
                self._write_parquet_file(table, str(local_tmp_path))
                os.rename(local_tmp_path, output_path)
            finally:
                local_tmp_path.unlink(missing_ok=True)

        return parquet_path

    async def _write_arrow_batch(
        self, batches: list[pa.RecordBatch], session_id: str | None = None
    ) -> None:
        """Write accumulated Arrow batches to a new Parquet file and index.

        Concatenates batches into a single table and writes with same
        compression settings as _write_parquet_batch. Also writes corresponding
        index file. If index write fails, the parquet file is deleted.

        Args:
            batches: List of PyArrow RecordBatches to write.
            session_id: Optional session ID to include in filename.
        """
        if not batches:
            return

        with trace_action(logger, "Scout Parquet Write", "Writing Arrow batch"):
            # Concatenate batches into a single table
            table = pa.Table.from_batches(batches)

            # Ensure all required columns exist
            table = self._ensure_required_columns(table)

            # Generate filename and write to storage
            filename = self._generate_parquet_filename(session_id)
            parquet_path = await self._write_table_to_storage(table, filename)

            # Write index file for this batch
            await self._write_index_for_batch(table, parquet_path, filename)

    def _infer_schema(self, rows: list[dict[str, Any]]) -> pa.Schema:
        """Infer PyArrow schema from transcript rows.

        Reserved columns always come first with fixed types.
        Metadata columns are inferred from actual values.

        Args:
            rows: List of row dicts from _transcript_to_row().

        Returns:
            PyArrow schema for the Parquet file.
        """
        # Reserved columns with fixed types (from central schema definition)
        reserved_cols = reserved_columns()
        fields: list[tuple[str, pa.DataType]] = [
            (f.name, f.pyarrow_type) for f in TRANSCRIPT_SCHEMA_FIELDS
        ]

        # Discover all metadata keys across all rows
        metadata_keys: set[str] = set()
        for row in rows:
            metadata_keys.update(k for k in row.keys() if k not in reserved_cols)

        # Infer type for each metadata key (sorted for determinism)
        for key in sorted(metadata_keys):
            inferred_type = self._infer_column_type(key, rows)
            fields.append((key, inferred_type))

        return pa.schema(fields)

    def _infer_column_type(self, key: str, rows: list[dict[str, Any]]) -> pa.DataType:
        """Infer PyArrow type for a metadata column.

        Args:
            key: Column name to infer type for.
            rows: All rows to examine for type inference.

        Returns:
            PyArrow data type for the column.
        """
        # Collect non-null values for this key
        values = [row.get(key) for row in rows if row.get(key) is not None]

        if not values:
            return pa.large_string()  # All NULL → default to large string

        # Determine types present
        types = {type(v) for v in values}

        # Infer appropriate PyArrow type
        if types == {str}:
            return pa.large_string()
        elif types == {bool}:
            return pa.bool_()
        elif types == {int}:
            return pa.int64()
        elif types == {float}:
            return pa.float64()
        elif types == {int, bool}:
            # bool is subclass of int
            return pa.int64()
        elif types <= {int, float, bool}:
            # Mix of numeric types → use float
            return pa.float64()
        else:
            # Mixed incompatible types → use large string
            return pa.large_string()

    async def _write_parquet_batch(
        self, batch: list[dict[str, Any]], session_id: str | None = None
    ) -> None:
        """Write a batch of pre-serialized rows to a new Parquet file and index.

        Writes parquet data file first, then writes corresponding index file.
        If index write fails, the parquet file is deleted and the error is raised.

        Args:
            batch: List of row dicts (already serialized by _transcript_to_row).
            session_id: Optional session ID to include in filename.
        """
        if not batch:
            return

        with trace_action(logger, "Scout Parquet Write", "Writing transcripts batch"):
            # Infer schema from actual data
            schema = self._infer_schema(batch)

            # Use inferred schema (which promotes strings to large_string)
            # so Arrow uses 64-bit string offsets.
            df = pd.DataFrame(batch)
            table = pa.Table.from_pandas(df, schema=schema, preserve_index=False)

            # Generate filename and write to storage
            filename = self._generate_parquet_filename(session_id)
            parquet_path = await self._write_table_to_storage(table, filename)

            # Write index file for this batch
            await self._write_index_for_batch(table, parquet_path, filename)

    async def _create_transcripts_table(self, check_coverage: bool = True) -> None:
        """Create DuckDB structures for querying transcripts.

        Creates:
        - transcript_index TABLE: For filename lookups in read()
        - transcripts TABLE or VIEW: For metadata queries in select()/count()

        The implementation depends on whether index files exist:
        - With index: Creates TABLEs from index files (fast, in-memory)
        - Without index: Creates VIEW over parquet files (lazy, memory-efficient)

        Query methods always use `transcripts` and don't need to know the difference.
        """
        assert self._conn is not None

        with trace_action(logger, "Scout Parquet Index", f"Indexing {self._location}"):
            # Drop existing structures
            # DuckDB is type-strict: DROP TABLE IF EXISTS fails on VIEW and vice versa
            # Use try/except to handle both cases
            try:
                self._conn.execute("DROP TABLE IF EXISTS transcripts")
            except duckdb.CatalogException:
                pass
            try:
                self._conn.execute("DROP VIEW IF EXISTS transcripts")
            except duckdb.CatalogException:
                pass
            if self._migration_source_view is not None:
                drop_view(self._conn, self._migration_source_view)
                self._migration_source_view = None
            if self._parquet_source_view is not None:
                drop_view(self._conn, self._parquet_source_view)
                self._parquet_source_view = None
            self._conn.execute("DROP TABLE IF EXISTS transcript_index")
            self._allowed_parquet_paths = set()

            # Decision point: use index files if available, otherwise scan parquet
            idx_files: list[str] = []
            if self._index_storage is not None:
                idx_files = await _discover_index_files(self._index_storage)

            # Skip index warnings when snapshot is provided - workers already have
            # efficient access via the transcript_id->filename mapping from parent.
            # Also skip during commit (check_coverage=False) since transient
            # staleness from parallel writers is expected.
            has_snapshot = bool(self._snapshot and self._snapshot.transcript_ids)
            should_check = check_coverage and not has_snapshot

            if idx_files:
                await self._init_from_index(check_coverage=should_check)
            else:
                # Initialize from parquet files (warning is issued inside if files exist)
                await self._init_from_parquet(warn_missing_index=should_check)

            self._index_columns = relation_columns(self._conn, "transcript_index")
            self._transcript_columns = relation_columns(self._conn, "transcripts")

    async def _init_from_index(self, check_coverage: bool = False) -> None:
        """Initialize from index files (fast path).

        Creates:
        - transcript_index TABLE with all metadata from index files
        - transcripts TABLE (copy of transcript_index for uniform query interface)

        This is the fast path used when index files exist. All metadata is loaded
        into memory for fast queries.

        Args:
            check_coverage: Whether to check for unindexed parquet files.
        """
        assert self._conn is not None
        assert self._index_storage is not None

        # Load index files into transcript_index table
        row_count = await init_index_table(self._conn, self._index_storage)

        if row_count == 0:
            self._create_empty_structures()
            return

        self._allowed_parquet_paths = {
            self._full_parquet_path(str(row[0]))
            for row in self._conn.execute(
                "SELECT DISTINCT filename FROM transcript_index "
                "WHERE filename IS NOT NULL"
            ).fetchall()
        }

        # Synthesize missing schema columns as NULL
        self._ensure_index_schema()

        # Create index for fast lookups
        self._conn.execute(
            "CREATE INDEX idx_transcript_id ON transcript_index(transcript_id)"
        )

        # Create transcripts TABLE as copy of transcript_index
        # This provides uniform query interface (both paths create 'transcripts')
        self._conn.execute("""
            CREATE TABLE transcripts AS SELECT * FROM transcript_index
        """)

        # Check for unindexed parquet files BEFORE applying query filter
        # (must compare against full index, not filtered subset)
        if check_coverage:
            await self._check_index_coverage()

        # Apply pre-filter query if provided (rare case)
        if self._query and (
            self._query.where or self._query.shuffle or self._query.limit
        ):
            self._apply_query_filter_to_tables()

    def _ensure_index_schema(self) -> None:
        """Add missing schema columns to transcript_index table."""
        assert self._conn is not None
        _ensure_index_schema(self._conn)

    async def _init_from_parquet(self, warn_missing_index: bool = True) -> None:
        """Initialize from parquet files (legacy/slow path).

        Creates:
        - transcript_index TABLE with (transcript_id, filename) for read() lookups
        - transcripts VIEW over parquet for memory-efficient metadata queries

        This is the legacy path used when no index files exist. It's memory-efficient
        because the VIEW queries parquet on-demand rather than loading into memory.

        Args:
            warn_missing_index: Whether to warn about missing index (default True).
        """
        assert self._conn is not None

        # Get file paths - either from snapshot or by discovering parquet files
        if self._snapshot and self._snapshot.transcript_ids:
            # Fast path: extract filenames from snapshot (no crawl needed)
            file_paths = sorted(
                {
                    self._full_parquet_path(f)
                    for f in self._snapshot.transcript_ids.values()
                    if f is not None
                }
            )
        else:
            # Standard path: discover parquet files
            file_paths = await self._discover_parquet_files()

        # Handle empty case - no warning needed for empty databases
        if not file_paths:
            self._create_empty_structures()
            return

        # Warn about missing index only if there are parquet files
        # (empty databases don't need an index yet)
        if warn_missing_index:
            logger.warning(
                f"No index found for {pretty_path(self._location)}. "
                f"Queries will be slower. Run `scout db index {pretty_path(self._location)}` to build an index."
            )

        self._allowed_parquet_paths = set(file_paths)
        self._parquet_source_view = create_parquet_view(
            self._conn,
            file_paths,
            union_by_name=True,
            filename=True,
        )

        # Infer exclude clause from first file
        self._exclude_clause, self._parquet_columns = self._infer_exclude_clause(
            file_paths[0]
        )

        # Create transcript_index table (id + filename only)
        if self._snapshot and self._snapshot.transcript_ids:
            # Fast path: create directly from snapshot data
            self._create_index_from_snapshot()
        else:
            # Standard path: query parquet files
            self._create_index_from_parquet(self._parquet_source_view)

        # Create index on transcript_id for fast lookups
        self._conn.execute(
            "CREATE INDEX idx_transcript_id ON transcript_index(transcript_id)"
        )

        # Create transcripts VIEW for memory-efficient metadata queries
        self._create_transcripts_view(self._parquet_source_view)

    def _apply_query_filter_to_tables(self) -> None:
        """Apply pre-filter query to in-memory tables (indexed path only).

        When a pre-filter query is provided at connect time, filters the
        transcript_index and transcripts tables to match. This is a rare case
        used when the caller wants to work with a subset of transcripts.
        """
        assert self._conn is not None
        assert self._query is not None

        # Build SQL suffix using Query
        suffix, params, register_shuffle = self._query.to_sql_suffix(
            "duckdb",
            shuffle_column="transcript_id",
            available_columns=relation_columns(self._conn, "transcript_index"),
        )
        if register_shuffle:
            register_shuffle(self._conn)

        filter_sql = f"SELECT * FROM transcript_index{suffix}"

        # Create filtered version in temp table first, then swap
        self._conn.execute("DROP TABLE IF EXISTS transcript_index_filtered")
        self._conn.execute(
            f"CREATE TABLE transcript_index_filtered AS {filter_sql}", params
        )

        # Replace transcript_index with filtered version
        self._conn.execute("DROP TABLE transcript_index")
        self._conn.execute(
            "ALTER TABLE transcript_index_filtered RENAME TO transcript_index"
        )
        self._conn.execute(
            "CREATE INDEX idx_transcript_id ON transcript_index(transcript_id)"
        )

        # Replace transcripts with filtered version
        self._conn.execute("DROP TABLE transcripts")
        self._conn.execute("""
            CREATE TABLE transcripts AS SELECT * FROM transcript_index
        """)

    def _create_empty_structures(self) -> None:
        """Create empty transcript_index table and transcripts VIEW."""
        assert self._conn is not None
        self._conn.execute("""
            CREATE TABLE transcript_index AS
            SELECT ''::VARCHAR AS transcript_id, ''::VARCHAR AS filename
            WHERE FALSE
        """)

        # Generate column list from central schema definition
        column_defs = []
        for field in TRANSCRIPT_SCHEMA_FIELDS:
            duckdb_type = _pyarrow_to_duckdb_type(field.pyarrow_type)
            default_value = _duckdb_default_value(field.pyarrow_type)
            column_defs.append(
                f"{default_value}::{duckdb_type} AS {quote_identifier(field.name)}"
            )
        # Add filename column (internal)
        column_defs.append("''::VARCHAR AS filename")

        columns_sql = ",\n                ".join(column_defs)
        self._conn.execute(f"""
            CREATE VIEW transcripts AS
            SELECT
                {columns_sql}
            WHERE FALSE
        """)

    def _create_index_from_snapshot(self) -> None:
        """Create transcript_index table directly from snapshot data."""
        assert self._conn is not None
        assert self._snapshot is not None

        ids = list(self._snapshot.transcript_ids.keys())
        filenames = [self._snapshot.transcript_ids[tid] for tid in ids]
        arrow_table = pa.table({"transcript_id": ids, "filename": filenames})
        snapshot_data = generated_identifier("snapshot")
        self._conn.register(snapshot_data, arrow_table)
        try:
            self._conn.execute(
                "CREATE TABLE transcript_index AS "
                f"SELECT * FROM {quote_identifier(snapshot_data)}"
            )
        finally:
            self._conn.unregister(snapshot_data)

    def _create_index_from_parquet(self, source_view: str) -> None:
        """Create transcript_index table by querying parquet files."""
        assert self._conn is not None

        base_sql = f"""
            SELECT transcript_id, filename
            FROM {quote_identifier(source_view)}
        """

        # Apply pre-filter query if provided
        params: list[Any] = []
        if self._query:
            suffix, params, register_shuffle = self._query.to_sql_suffix(
                "duckdb",
                shuffle_column="transcript_id",
                available_columns=relation_columns(self._conn, source_view),
            )
            if register_shuffle:
                register_shuffle(self._conn)
            base_sql += suffix

        index_sql = f"CREATE TABLE transcript_index AS {base_sql}"
        self._conn.execute(index_sql, params)

    def _infer_exclude_clause(self, file_path: str) -> tuple[str, set[str]]:
        """Infer EXCLUDE clause from a single file's schema.

        Reads schema from one file (fast - only reads Parquet footer metadata)
        to determine which content columns to exclude.

        Args:
            file_path: Path to a Parquet file to sample.

        Returns:
            Tuple of (EXCLUDE clause string, set of existing column names).
        """
        assert self._conn is not None

        schema_result = self._conn.execute(
            "SELECT column_name FROM (DESCRIBE SELECT * FROM read_parquet(?))",
            [escape_duckdb_glob(file_path)],
        ).fetchall()
        existing_columns = {row[0] for row in schema_result}
        exclude_columns = [col for col in CONTENT_COLUMNS if col in existing_columns]

        clause = (
            " EXCLUDE ("
            + ", ".join(quote_identifier(column) for column in exclude_columns)
            + ")"
            if exclude_columns
            else ""
        )
        return clause, existing_columns

    def _infer_exclude_clause_full(self, source_view: str) -> tuple[str, set[str]]:
        """Infer EXCLUDE clause by scanning all files' schemas.

        Slower fallback that unions schemas from all files to handle
        cases where schema differs across files.

        Args:
            source_view: Generated view over the intended Parquet files.

        Returns:
            Tuple of (EXCLUDE clause string, set of existing column names).
        """
        assert self._conn is not None

        existing_columns = relation_columns(self._conn, source_view)
        exclude_columns = [col for col in CONTENT_COLUMNS if col in existing_columns]

        clause = (
            " EXCLUDE ("
            + ", ".join(quote_identifier(column) for column in exclude_columns)
            + ")"
            if exclude_columns
            else ""
        )
        return clause, existing_columns

    def _missing_columns_clause(self) -> str:
        """Generate SQL for schema columns missing from parquet files.

        Produces NULL-typed expressions for optional schema fields not present
        in the parquet data, ensuring the VIEW always has a complete schema.
        """
        missing_exprs: list[str] = []
        for field in TRANSCRIPT_SCHEMA_FIELDS:
            if (
                field.name not in self._parquet_columns
                and field.name not in CONTENT_COLUMNS
            ):
                duckdb_type = _pyarrow_to_duckdb_type(field.pyarrow_type)
                missing_exprs.append(
                    f"NULL::{duckdb_type} AS {quote_identifier(field.name)}"
                )
        if missing_exprs:
            return ", " + ", ".join(missing_exprs)
        return ""

    def _create_transcripts_view(self, source_view: str) -> None:
        """Create the transcripts VIEW with appropriate EXCLUDE clause.

        Tries with exclude clause inferred from first file. If that fails
        (schema differs across files), falls back to full schema scan.

        Args:
            source_view: Generated view over the intended Parquet files.
        """
        assert self._conn is not None

        # Build VIEW SQL based on whether pre-filter was applied
        def build_view_sql(exclude_clause: str, missing_clause: str) -> str:
            if self._snapshot or (
                self._query
                and (self._query.where or self._query.shuffle or self._query.limit)
            ):
                # VIEW joins with pre-filtered index table
                return f"""
                    CREATE VIEW transcripts AS
                    SELECT p.*{exclude_clause}{missing_clause}
                    FROM {quote_identifier(source_view)} p
                    INNER JOIN transcript_index i ON p.transcript_id = i.transcript_id
                """
            else:
                # No pre-filter - VIEW directly queries Parquet
                return f"""
                    CREATE VIEW transcripts AS
                    SELECT *{exclude_clause}{missing_clause}
                    FROM {quote_identifier(source_view)}
                """

        missing_clause = self._missing_columns_clause()

        # Try with exclude clause from first file (fast path)
        try:
            self._conn.execute(build_view_sql(self._exclude_clause, missing_clause))
        except duckdb.BinderException:
            # Schema differs across files - fall back to full scan
            self._conn.execute("DROP VIEW IF EXISTS transcripts")
            self._exclude_clause, self._parquet_columns = (
                self._infer_exclude_clause_full(source_view)
            )
            missing_clause = self._missing_columns_clause()
            self._conn.execute(build_view_sql(self._exclude_clause, missing_clause))

        # migrate view for databases imported from eval_log
        self._migration_source_view = migrate_view(self._conn, "transcripts")

    async def _discover_parquet_files(self) -> list[str]:
        """Discover all Parquet files in location.

        Returns:
            List of file paths (local or S3 URIs).
        """
        assert self._location is not None

        # For local backends, if the location doesn't yet exist, create
        # it (so subsequent writes succeed) and short-circuit to an empty
        # result. Remote backends (S3/HF) don't get this treatment: we
        # don't pre-create remote dirs, and listing errors propagate.
        if not (self._is_s3() or self._is_hf()):
            location_path = UPath(self._location)
            if not location_path.exists():
                location_path.mkdir(parents=True, exist_ok=True)
                return []

        async with AsyncFilesystem() as fs:
            return [
                uri
                async for uri in fs.iter_files(
                    self._location, PARQUET_TRANSCRIPTS_GLOB, recursive=True
                )
            ]

    def _have_transcript(self, transcript_id: str) -> bool:
        return transcript_id in (self._transcript_ids or set())

    def _index_filename_for_parquet(self, parquet_filename: str) -> str:
        """Generate index filename matching parquet file's timestamp/uuid.

        Drops everything before the first ``_``-separated part that starts
        with a digit and contains ``T``, which is normally the timestamp, so
        the index filename follows ``index_{timestamp}_{uuid}.idx``. If a part
        of the session ID has that shape, the name keeps the session ID from
        that part on. The session ID is only needed in parquet filenames (for
        ``_list_session_files``). Which entry deduplication keeps for a
        compacted session does not depend on this name: a compacted
        (session-free) data file replaces the session files it was built from.

        Args:
            parquet_filename: Name of the parquet file.
                With session: ``transcripts_{session_id}_{timestamp}_{uuid}.parquet``
                Without session: ``transcripts_{timestamp}_{uuid}.parquet``

        Returns:
            Index filename (e.g., ``index_20250101T120000_abc123.idx``)
        """
        base = Path(parquet_filename).stem
        # Remove "transcripts_" prefix
        remainder = base.replace("transcripts_", "", 1)
        # Strip optional session_id prefix: if remainder doesn't start with a
        # digit (timestamp format YYYYMMDDThhmmss), it has a session_id to remove
        parts = remainder.split("_")
        for i, part in enumerate(parts):
            if part[0:1].isdigit() and "T" in part:
                remainder = "_".join(parts[i:])
                break
        return f"index_{remainder}{INDEX_EXTENSION}"

    def _build_index_table(self, table: pa.Table, parquet_filename: str) -> pa.Table:
        """Build index table from data table (excludes large content columns, adds filename).

        Args:
            table: PyArrow table with full transcript data.
            parquet_filename: Filename of the parquet file (relative to database location).

        Returns:
            Index table with metadata columns and filename.
        """
        # Get columns to keep (exclude large content columns)
        columns_to_keep = [
            name for name in table.column_names if name not in CONTENT_COLUMNS
        ]

        # Select only metadata columns
        index_table = table.select(columns_to_keep)

        # Add filename column (just the filename, not full path)
        filename_array = pa.array([parquet_filename] * len(table), type=pa.string())
        index_table = index_table.append_column("filename", filename_array)

        return index_table

    async def _write_index_for_batch(
        self, table: pa.Table, parquet_path: str, parquet_filename: str
    ) -> None:
        """Write index file for a batch, deleting parquet on failure.

        Args:
            table: PyArrow table with full transcript data.
            parquet_path: Full path to the parquet file (for cleanup on failure).
            parquet_filename: Parquet filename (for index and deriving index filename).

        Raises:
            RuntimeError: If index write fails (parquet file is deleted first).
        """
        assert self._index_storage is not None
        try:
            index_table = self._build_index_table(table, parquet_filename)
            index_filename = self._index_filename_for_parquet(parquet_filename)
            await append_index(index_table, self._index_storage, index_filename)
        except Exception as e:
            # Index write failed - delete parquet file and re-raise
            self._delete_file(parquet_path)
            raise RuntimeError(
                f"Failed to write index for {parquet_filename}: {e}"
            ) from e

    def _delete_file(self, path: str) -> None:
        """Delete a file (local or remote).

        Args:
            path: Path to the file to delete.
        """
        if self._is_s3() or self._is_hf():
            assert self._location is not None
            fs = filesystem(self._location)
            fs.rm(path)
        else:
            Path(path).unlink(missing_ok=True)

    async def _compact_session(self, session_id: str) -> None:
        """Compact all parquet files from a session.

        Uses existing write logic which respects target_file_size_mb and
        row_group_size, potentially creating multiple output files for
        large sessions.

        Safe at every step - if interrupted, data remains queryable.

        Steps:
        1. Find all session's parquet files
        2. Read all session data into Arrow table via DuckDB
        3. Write to new file(s) using existing logic (which creates index entries)
        4. Index compaction (in commit()) deduplicates, keeping the new files' entries
        5. Delete old session parquet files (now orphaned from index)

        Args:
            session_id: Session ID to compact files for.
        """
        assert self._conn is not None
        assert self._index_storage is not None

        # 1. Find all session's parquet files
        session_files = await self._list_session_files(session_id)

        if len(session_files) == 0:
            trace_message(
                logger,
                "Scout Session Compact",
                f"No files found for session {session_id}, skipping compaction",
            )
            return
        if len(session_files) == 1:
            trace_message(
                logger,
                "Scout Session Compact",
                f"Single file for session {session_id}, no compaction needed",
            )
            return

        with trace_action(
            logger,
            "Scout Session Compact",
            f"Compacting {len(session_files)} files for session {session_id}",
        ):
            # 2. Read all session data via DuckDB
            with parquet_view(
                self._conn, session_files, union_by_name=True
            ) as source_view:
                table = self._conn.execute(
                    f"SELECT * FROM {quote_identifier(source_view)}"
                ).fetch_arrow_table()

            # 3. Write to new file(s) WITHOUT session_id using existing logic
            # Fetch batches manually since we need to write in batches
            accumulated_batches: list[pa.RecordBatch] = []
            accumulated_size = 0
            target_size_bytes = self._target_file_size_mb * 1024 * 1024

            # Fetch as Arrow table and convert to batches
            for batch in table.to_batches():
                batch_size = self._estimate_batch_size(batch)

                if (
                    accumulated_size > 0
                    and accumulated_size + batch_size >= target_size_bytes
                ):
                    await self._write_arrow_batch(accumulated_batches, session_id=None)
                    accumulated_batches = []
                    accumulated_size = 0

                accumulated_batches.append(batch)
                accumulated_size += batch_size

            # Write remainder
            if accumulated_batches:
                await self._write_arrow_batch(accumulated_batches, session_id=None)

            # 4. Index compaction will happen in commit() after this method returns
            # Deduplication prefers session-free files → new files win

            # 5. Delete old session parquet files (now orphaned)
            for f in session_files:
                try:
                    self._delete_file(f)
                except Exception as e:
                    logger.warning(f"Failed to delete orphaned session file {f}: {e}")

    async def _list_session_files(self, session_id: str) -> list[str]:
        """List all parquet files belonging to a session.

        Args:
            session_id: Session ID to find files for.

        Returns:
            List of full paths to session parquet files.
        """
        assert self._location is not None

        # Pattern to match: transcripts_{session_id}_*.parquet
        pattern = f"transcripts_{session_id}_*.parquet"

        # For local backends, short-circuit when the location doesn't
        # exist (matches origin/main's behavior — no mkdir here, just
        # an empty result). Remote backends just list; listing errors
        # propagate.
        if not (self._is_s3() or self._is_hf()):
            if not UPath(self._location).exists():
                return []

        async with AsyncFilesystem() as fs:
            return [
                uri
                async for uri in fs.iter_files(self._location, pattern, recursive=True)
            ]

    def _as_async_iterator(
        self,
        transcripts: Iterable[Transcript] | AsyncIterable[Transcript] | Transcripts,
    ) -> AsyncIterator[Transcript]:
        """Convert various transcript sources to async iterator.

        Args:
            transcripts: Transcripts from various sources (iterable, async iterable,
                Transcripts object).

        Returns:
            AsyncIterator over transcripts, filtered to exclude already-present transcripts.
        """
        # Transcripts - read them fully using reader
        if isinstance(transcripts, Transcripts):

            async def _iter() -> AsyncIterator[Transcript]:
                async with transcripts.reader() as tr:
                    async for t in tr.index():
                        if not self._have_transcript(t.transcript_id):
                            yield await tr.read(
                                t,
                                content=TranscriptContent(messages="all", events="all"),
                            )

            return _iter()

        # AsyncIterable - iterate with async for
        elif isinstance(transcripts, AsyncIterable):

            async def _iter() -> AsyncIterator[Transcript]:
                async for transcript in transcripts:
                    if not self._have_transcript(transcript.transcript_id):
                        yield transcript

            return _iter()

        # Regular iterable (not callable) - wrap in async generator
        elif not callable(transcripts):

            async def _iter() -> AsyncIterator[Transcript]:
                for transcript in transcripts:
                    if not self._have_transcript(transcript.transcript_id):
                        yield transcript

            return _iter()

        # Unexpected type
        else:
            raise NotImplementedError(
                f"Unable to insert transcripts from type {type(transcripts)}"
            )

    def _is_s3(self) -> bool:
        return self._location is not None and self._location.startswith("s3://")

    def _init_s3_auth(self) -> None:
        assert self._conn is not None
        self._conn.execute("""
            CREATE SECRET (
                TYPE S3,
                PROVIDER credential_chain
            )
        """)

    def _is_hf(self) -> bool:
        return self._location is not None and self._location.startswith("hf://")

    def _full_parquet_path(self, filename: str) -> str:
        """Convert a filename from the index to a full path.

        The index stores filenames relative to the database location.
        This method constructs the full path by joining the location
        with the relative filename.

        For backwards compatibility with older indexes that stored absolute
        paths or paths that already include the location prefix (due to a
        previous bug), this returns such paths unchanged.

        Args:
            filename: Path from index (relative like 'data/file.parquet' or
                     absolute like '/path/to/file.parquet' or 's3://...')

        Returns:
            Full path suitable for read_parquet.
        """
        # Check if already absolute (Unix path, Windows path, or URI)
        if filename.startswith("/") or "://" in filename:
            return filename

        # Relative path - prepend location
        assert self._location is not None
        location = self._location.rstrip("/")

        # Backward compat: check if filename already starts with location prefix
        # (handles databases created before the fix where full path was stored)
        location_prefix = location + "/"
        full_path = (
            filename
            if filename.startswith(location_prefix)
            else f"{location}/{filename}"
        )
        if "://" in full_path:
            return full_path
        # Normalize as discovery does (~, file:, relative paths) so the path
        # matches the read-only allowlist; this keeps "..", unlike abspath.
        # The location picks the filesystem: a file name may contain "::".
        return str(filesystem(location).fs._strip_protocol(full_path))

    def _to_relative_filename(self, absolute_path: str) -> str:
        """Convert absolute path to filename relative to database location.

        Inverse of _full_parquet_path(). Used for comparing discovered parquet
        files against filenames stored in the index.

        Args:
            absolute_path: Full path (e.g., '/path/to/db/file.parquet' or
                          's3://bucket/db/file.parquet')

        Returns:
            Relative filename (e.g., 'file.parquet')
        """
        if self._location is None:
            return absolute_path

        # For local paths, resolve to absolute so a relative `self._location`
        # (e.g. passed via `-T transcripts`) still matches the absolute paths
        # that fsspec returns from `iter_files`. The view server also sends
        # `file://` URIs as the location, so strip that scheme first. S3/HF
        # locations are URIs and must not be touched by Path().
        if self._is_s3() or self._is_hf():
            location_str = str(UPath(self._location))
        else:
            loc = self._location
            if loc.startswith("file://"):
                loc = loc[len("file://") :]
            location_str = str(Path(loc).absolute())
        location_prefix = location_str + "/"
        if absolute_path.startswith(location_prefix):
            return absolute_path[len(location_prefix) :]

        # Already relative or different prefix - return as-is
        return absolute_path

    async def _check_index_coverage(self) -> None:
        """Warn if parquet files exist that aren't in the index.

        Compares filenames stored in the index against actual parquet files
        on disk. If any files are missing from the index, logs a warning.
        """
        assert self._conn is not None

        # Get filenames from loaded index (already in memory)
        result = self._conn.execute(
            "SELECT DISTINCT filename FROM transcript_index"
        ).fetchall()
        indexed_filenames = {row[0] for row in result}

        # Discover actual parquet files and normalize to relative paths
        actual_files = await self._discover_parquet_files()
        actual_filenames = {self._to_relative_filename(f) for f in actual_files}

        # Check for unindexed files
        unindexed = actual_filenames - indexed_filenames
        if unindexed:
            logger.warning(
                f"Index is stale: {len(unindexed)} parquet file(s) not indexed. "
                f"Run `scout db index {pretty_path(self._location)}` to rebuild."
            )

    def _init_hf_auth(self) -> None:
        assert self._conn is not None
        hf_token = os.environ.get("HF_TOKEN", None)
        if hf_token:
            self._conn.execute(
                """
                CREATE SECRET hf_token (
                    TYPE huggingface,
                    TOKEN ?
                )
                """,
                [hf_token],
            )
        else:
            self._conn.execute("""
                CREATE SECRET hf_token (
                    TYPE huggingface,
                    PROVIDER credential_chain
                )
            """)


class ParquetTranscripts(Transcripts):
    """Collection of transcripts stored in Parquet files.

    Provides efficient querying of transcript metadata using DuckDB,
    with content loaded on-demand from JSON strings stored in Parquet.
    """

    def __init__(
        self,
        location: str,
    ) -> None:
        """Initialize Parquet transcript collection.

        Args:
            location: Directory path (local or S3) containing Parquet files.
            memory_limit: DuckDB memory limit (e.g., '4GB', '8GB').
        """
        super().__init__()
        self._location = location
        self._db: ParquetTranscriptsDB | None = None

        # ensure any filesystem depenencies
        ensure_filesystem_dependencies(location)

    @override
    def reader(self, snapshot: ScanTranscripts | None = None) -> TranscriptsReader:
        """Read the selected transcripts.

        Args:
            snapshot: An optional snapshot which provides hints to make the
                reader more efficient (e.g. by preventing a full scan to find
                transcript_id => filename mappings)
        """
        db = ParquetTranscriptsDB(
            self._location,
            query=self._query,
            snapshot=snapshot,
            read_only=True,
        )
        return TranscriptsViewReader(db, self._location, self._query.where)

    @staticmethod
    @override
    def from_snapshot(snapshot: ScanTranscripts) -> Transcripts:
        """Restore transcripts from a snapshot."""
        return transcripts_from_db_snapshot(snapshot)


def _validate_metadata_keys(metadata: dict[str, Any]) -> None:
    """Ensure metadata doesn't use reserved column names.

    Args:
        metadata: Metadata dict to validate.

    Raises:
        ValueError: If metadata contains reserved column names.
    """
    conflicts = reserved_columns() & metadata.keys()
    if conflicts:
        raise ValueError(
            f"Metadata keys conflict with reserved column names: {sorted(conflicts)}"
        )


def _ensure_index_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Add missing schema columns to a transcript_index table.

    Ensures the table has all non-content schema columns, even when loaded
    from older index files that predate newer columns.

    Args:
        conn: DuckDB connection with a transcript_index table.
    """
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM (DESCRIBE transcript_index)"
        ).fetchall()
    }
    for field in TRANSCRIPT_SCHEMA_FIELDS:
        if field.name not in existing and field.name not in CONTENT_COLUMNS:
            duckdb_type = _pyarrow_to_duckdb_type(field.pyarrow_type)
            conn.execute(
                f"ALTER TABLE transcript_index ADD COLUMN "
                f"{quote_identifier(field.name)} {duckdb_type}"
            )


def _pyarrow_to_duckdb_type(pa_type: pa.DataType) -> str:
    """Convert PyArrow type to DuckDB SQL type string."""
    if pa_type in (pa.string(), pa.large_string()):
        return "VARCHAR"
    elif pa_type == pa.int64():
        return "BIGINT"
    elif pa_type == pa.int32():
        return "INTEGER"
    elif pa_type == pa.float64():
        return "DOUBLE"
    elif pa_type == pa.float32():
        return "REAL"
    elif pa_type == pa.bool_():
        return "BOOLEAN"
    else:
        return "VARCHAR"


def _duckdb_default_value(pa_type: pa.DataType) -> str:
    """Get default value literal for a PyArrow type in DuckDB."""
    if pa_type in (pa.string(), pa.large_string()):
        return "''"
    elif pa_type in (pa.int64(), pa.int32()):
        return "0"
    elif pa_type in (pa.float64(), pa.float32()):
        return "0.0"
    elif pa_type == pa.bool_():
        return "FALSE"
    else:
        return "''"
