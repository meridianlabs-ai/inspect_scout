import hashlib
import io
import json
import sqlite3
import tempfile
from collections.abc import AsyncIterable, Iterator
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from logging import getLogger
from os import PathLike
from pathlib import Path
from types import TracebackType
from typing import (
    Any,
    AsyncIterator,
    Collection,
    Final,
    NamedTuple,
    Sequence,
    TypeAlias,
    cast,
)

import anyio
import pandas as pd
from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.file import FileInfo, filesystem
from inspect_ai._util.zip_common import ZipEntry
from inspect_ai.analysis._dataframe.columns import Column
from inspect_ai.analysis._dataframe.evals.columns import (
    EvalColumn,
    EvalId,
    EvalLogPath,
)
from inspect_ai.analysis._dataframe.extract import (
    list_as_str,
    remove_namespace,
    score_values,
)
from inspect_ai.analysis._dataframe.samples.columns import SampleColumn
from inspect_ai.analysis._dataframe.samples.extract import (
    sample_input_as_str,
    sample_total_tokens,
)
from inspect_ai.analysis._dataframe.samples.table import (
    _read_samples_df_serial,
)
from inspect_ai.analysis._dataframe.util import (
    verify_prerequisites as verify_df_prerequisites,
)
from inspect_ai.event import Timeline
from inspect_ai.log import EvalLog, EvalSample, EvalSampleSummary
from inspect_ai.log._file import (
    EvalLogInfo,
)
from inspect_ai.log._recorders import recorder_type_for_location
from inspect_ai.log._recorders.eval import EvalRecorder
from inspect_ai.scorer import Value, value_to_float
from inspect_ai.util import trace_action
from pydantic import JsonValue
from typing_extensions import override

from .._query import Query
from .._query.condition import Condition, ScalarValue
from .._query.condition_sql import condition_as_sql, conditions_as_filter
from .._query.sql import quote_identifier, validate_column
from .._scanspec import ScanTranscripts
from .._transcript.transcripts import Transcripts
from .._util import constants as constants_mod
from .._util.caching_async_zip import CachingAsyncZipReader
from .._util.constants import TRANSCRIPT_SOURCE_EVAL_LOG
from .caching import (
    cached_log_samples,
    samples_df_with_caching,
    samples_df_with_caching_async,
)
from .database.database import TranscriptsView
from .database.schema import reserved_columns
from .handle import (
    MaterializedTranscriptHandle,
    SpooledTranscriptHandle,
    TranscriptHandle,
)
from .json.load_filtered import load_bounded_transcript, load_filtered_transcript
from .json.stream_parse import StreamParseResult, stream_parse_to_spool
from .local_files_cache import init_task_files_cache
from .transcripts import TranscriptsReader
from .types import (
    BytesContextManager,
    Transcript,
    TranscriptContent,
    TranscriptInfo,
    TranscriptMessagesAndEvents,
    TranscriptTooLargeError,
)
from .util import LazyJSONDict, resolve_timelines_and_filter_events

logger = getLogger(__name__)

TRANSCRIPTS = "transcripts"
EVAL_LOG_SOURCE_TYPE = "eval_log"

Logs: TypeAlias = (
    PathLike[str] | str | EvalLogInfo | Sequence[PathLike[str] | str | EvalLogInfo]
)

# Cache for named in-memory sqlite databases (sentinel connections keep dbs alive)
_sqlite_cache: dict[str, sqlite3.Connection] = {}


class _OwnedZipStreamContextManager:
    """Wraps a ZIP stream context manager and takes ownership of both arguments.

    Caller transfers ownership of `fs` and `inner_cm` to this context manager.
    Both are closed/exited in __aexit__ or aclose(); caller must not use or close them.

    Supports two cleanup patterns:
    1. Context manager: `async with cm: ...` - cleanup in __aexit__
    2. Explicit cleanup: `await cm.aclose()` - for when context is never entered
    """

    def __init__(
        self,
        fs: AsyncFilesystem,
        inner_cm: AbstractAsyncContextManager[AsyncIterable[bytes]],
    ) -> None:
        self._fs = fs
        self._inner_cm = inner_cm
        self._stream: AsyncIterable[bytes] | None = None
        self._closed = False

    async def __aenter__(self) -> AsyncIterable[bytes]:
        self._stream = await self._inner_cm.__aenter__()
        return self._stream

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._closed:
            return
        self._closed = True
        await self._inner_cm.__aexit__(exc_type, exc_val, exc_tb)
        await self._fs.close()

    async def aclose(self) -> None:
        """Explicitly close resources without entering the context manager.

        Safe to call multiple times or after __aexit__.
        """
        if self._closed:
            return
        self._closed = True
        # inner_cm was never entered, so just close the filesystem
        await self._fs.close()


class EvalLogTranscripts(Transcripts):
    """Collection of transcripts for scanning."""

    def __init__(self, logs: Logs | pd.DataFrame | ScanTranscripts) -> None:
        super().__init__()

        if isinstance(logs, ScanTranscripts):
            self._logs: Logs | pd.DataFrame = _logs_df_from_snapshot(logs)
        else:
            self._logs = logs

    @override
    def reader(self, snapshot: ScanTranscripts | None = None) -> TranscriptsReader:
        """Read the selected transcripts.

        Args:
            snapshot: An optional snapshot which provides hints to make the
                reader more efficient (e.g. by preventing a full scan to find
                transcript_id => filename mappings). Not used by EvalLogTranscripts.
        """
        return EvalLogTranscriptsReader(self._logs, self._query)

    @staticmethod
    @override
    def from_snapshot(snapshot: ScanTranscripts) -> Transcripts:
        """Restore transcripts from a snapshot.

        Indexes the logs on the calling thread, which nests a coroutine
        runner: an async caller wants `from_snapshot_async` instead (#912).
        """
        return EvalLogTranscripts(snapshot)

    @staticmethod
    async def from_snapshot_async(snapshot: ScanTranscripts) -> Transcripts:
        """Restore transcripts from a snapshot, for a caller with a running loop.

        The synchronous form indexes the logs in `__init__`, which reaches
        `run_coroutine()`; nesting that inside a running loop can kill it
        (#912). This awaits the indexing and hands the frame to the
        constructor instead. Not on `Transcripts`: the database restore path
        never reaches `run_coroutine`, so it would be a no-op override.
        """
        return EvalLogTranscripts(await _logs_df_from_snapshot_async(snapshot))


class EvalLogTranscriptsReader(TranscriptsReader):
    def __init__(
        self,
        logs: Logs | pd.DataFrame,
        query: Query,
    ) -> None:
        self._db = EvalLogTranscriptsView(logs)
        self._query = query

    @override
    async def __aenter__(self) -> "TranscriptsReader":
        await self._db.connect()
        return self

    @override
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        await self._db.disconnect()
        return None

    @override
    def index(self) -> AsyncIterator[TranscriptInfo]:
        return self._db.select(self._query)

    @override
    async def read(
        self, transcript: TranscriptInfo, content: TranscriptContent
    ) -> Transcript:
        return await self._db.read(transcript, content)

    @override
    async def open(
        self, transcript: TranscriptInfo, content: TranscriptContent
    ) -> TranscriptHandle:
        return await self._db.open(transcript, content)

    @override
    async def snapshot(self) -> ScanTranscripts:
        transcript_ids = await self._db.transcript_ids(self._query)
        return ScanTranscripts(
            type=TRANSCRIPT_SOURCE_EVAL_LOG,
            filter=conditions_as_filter(self._query.where),
            transcript_ids=transcript_ids,
        )


def _logs_df_from_snapshot(snapshot: ScanTranscripts) -> "pd.DataFrame":
    logs, sample_ids = _snapshot_logs_and_ids(snapshot)
    return _snapshot_samples(_index_logs(logs), sample_ids)


async def _logs_df_from_snapshot_async(snapshot: ScanTranscripts) -> "pd.DataFrame":
    """`_logs_df_from_snapshot` awaiting the indexing rather than nesting it."""
    logs, sample_ids = _snapshot_logs_and_ids(snapshot)
    return _snapshot_samples(await _index_logs_async(logs), sample_ids)


class _SnapshotSelection(NamedTuple):
    """What a snapshot selects: logs to re-index, and sample ids to keep."""

    logs: list[str]
    sample_ids: Collection[Any]
    """Left at their source dtype: a legacy CSV can carry integer sample ids,
    and `isin` matches by value, so coercing these to `str` would silently
    select nothing against an integer `sample_id` column."""


def _snapshot_logs_and_ids(snapshot: ScanTranscripts) -> _SnapshotSelection:
    # legacy format carried the full dataset, so the logs come from its rows
    if snapshot.fields and snapshot.data:
        snapshot_df = pd.read_csv(io.StringIO(snapshot.data))
        return _SnapshotSelection(
            snapshot_df["log"].unique().tolist(), snapshot_df["sample_id"]
        )

    logs = {v for v in snapshot.transcript_ids.values() if v is not None}
    return _SnapshotSelection(list(logs), snapshot.transcript_ids.keys())


def _snapshot_samples(df: pd.DataFrame, sample_ids: Collection[Any]) -> pd.DataFrame:
    """The indexed samples the snapshot selected."""
    if df.columns.empty:
        return df
    return df[df["sample_id"].isin(sample_ids)]


class _LogFilesystem(AsyncFilesystem):
    """AsyncFilesystem reads local ZIP ranges on workers, but stats inline."""

    @override
    async def info(self, filename: str) -> FileInfo:
        if "://" not in filename or filename.startswith(("file://", "local://")):
            return await anyio.to_thread.run_sync(
                lambda: filesystem(filename).info(filename)
            )
        return await super().info(filename)


class EvalLogTranscriptsView(TranscriptsView):
    """Read-only view of eval log transcripts backed by SQLite.

    All queries operate on an in-memory SQLite database. The input (Logs or
    DataFrame) is converted to SQLite on first connect(). This conversion is
    cached using named in-memory databases with shared cache, so subsequent
    connections to the same logs reuse the existing database.
    """

    @staticmethod
    def clear_cache() -> None:
        _sqlite_cache.clear()

    def __init__(
        self,
        logs: Logs | pd.DataFrame,
    ):
        # pandas required
        verify_df_prerequisites()

        # store input for deferred processing in connect()
        if isinstance(logs, pd.DataFrame):
            self._cache_key: str | None = None
            self._logs_input: Logs | pd.DataFrame = logs
        else:
            self._cache_key = _compute_cache_key_from_logs(logs)
            self._logs_input = logs

        # sqlite connection (starts out none)
        self._conn: sqlite3.Connection | None = None
        self._columns: set[str] = set()

        # True when the input has no samples (zero-column DataFrame).
        # Query methods return empty results without touching SQLite.
        self._is_empty: bool = False

        # AsyncFilesystem (starts out none)
        self._fs: AsyncFilesystem | None = None

    async def connect(self) -> None:
        # Skip if already connected
        if self._conn is not None:
            return

        self._files_cache = init_task_files_cache()
        if self._cache_key and self._cache_key in _sqlite_cache:
            # L2 cache hit - connect to existing named in-memory db
            self._conn = sqlite3.connect(
                f"file:{self._cache_key}?mode=memory&cache=shared", uri=True
            )
        else:
            # Cache miss - build DataFrame and populate SQLite
            if isinstance(self._logs_input, pd.DataFrame):
                df = self._logs_input
            else:
                df = await _index_logs_async(self._logs_input)

            # Guard: zero-column DataFrames produce invalid SQL
            # (e.g. eval logs with no samples). Set the empty flag and
            # open a no-op connection so connect() is idempotent.
            if df.columns.empty:
                self._is_empty = True
                self._conn = sqlite3.connect(":memory:")
                return

            if self._cache_key:
                self._conn = sqlite3.connect(
                    f"file:{self._cache_key}?mode=memory&cache=shared", uri=True
                )
                # Keep sentinel connection to prevent db from being destroyed
                _sqlite_cache[self._cache_key] = sqlite3.connect(
                    f"file:{self._cache_key}?mode=memory&cache=shared", uri=True
                )
            else:
                # No cache key (DataFrame input) - use anonymous memory db
                self._conn = sqlite3.connect(":memory:")

            df.to_sql(TRANSCRIPTS, self._conn, index=False, if_exists="replace")

        self._read_columns()

    def _read_columns(self) -> None:
        assert self._conn is not None
        self._columns = {
            str(row[0])
            for row in self._conn.execute(
                "SELECT name FROM pragma_table_info(?)", [TRANSCRIPTS]
            ).fetchall()
        }

    @override
    async def select(self, query: Query | None = None) -> AsyncIterator[TranscriptInfo]:
        for info in self._select(query):
            yield info

    def _select(self, query: Query | None) -> Iterator[TranscriptInfo]:
        assert self._conn is not None
        if self._is_empty:
            return
        query = query or Query()

        # Build SQL suffix using Query
        suffix, params, register_shuffle = query.to_sql_suffix(
            "sqlite",
            shuffle_column="sample_id",
            available_columns=self._columns,
        )
        if register_shuffle:
            register_shuffle(self._conn)

        sql = f"SELECT * FROM {quote_identifier(TRANSCRIPTS)}{suffix}"
        cursor = self._conn.execute(sql, params)

        # get column names
        column_names = [desc[0] for desc in cursor.description]

        # process and yield results
        for row in cursor:
            # create a dict of column name to value
            row_dict = dict(zip(column_names, row, strict=True))

            # extract required fields (prefer new columns, fall back to old for compatibility)
            transcript_id = row_dict.get("transcript_id") or row_dict.get("sample_id")
            transcript_source_id = row_dict.get("source_id") or row_dict.get("eval_id")
            transcript_source_uri = row_dict.get("source_uri") or row_dict.get("log")
            transcript_date = row_dict.get("date", None)
            transcript_task_set = row_dict.get("task_set", None)
            transcript_task_id = row_dict.get("task_id", None)
            transcript_task_repeat = row_dict.get("task_repeat", None)
            transcript_agent = row_dict.get("agent", None)
            transcript_agent_args = row_dict.get("agent_args", None)
            transcript_model = row_dict.get("model", None)
            transcript_model_options = row_dict.get("generate_config", None)
            transcript_score = row_dict.get("score", None)
            # absent from an index written before this column existed, which
            # reads as a transcript whose scorer gave no explanation -- the
            # same thing every caller already handles
            transcript_score_explanation = row_dict.get("score_explanation", None)
            transcript_success = row_dict.get("success", None)
            transcript_message_count = row_dict.get("message_count", None)
            transcript_total_time = row_dict.get("total_time", None)
            transcript_total_tokens = row_dict.get("total_tokens", None)
            transcript_error = row_dict.get("error", None)
            transcript_limit = row_dict.get("limit", None)
            transcript_trust_content = row_dict.get("trust_content", None)

            # resolve json
            if transcript_agent_args is not None:
                transcript_agent_args = json.loads(transcript_agent_args)
            if transcript_model_options is not None:
                transcript_model_options = json.loads(transcript_model_options)
            if isinstance(transcript_score, str) and (
                transcript_score.startswith("{") or transcript_score.startswith("[")
            ):
                transcript_score = json.loads(transcript_score)

            # ensure we have required fields
            if (
                transcript_id is None
                or transcript_source_id is None
                or transcript_source_uri is None
            ):
                raise ValueError(
                    f"Missing required fields: sample_id={transcript_id}, log={transcript_source_uri}"
                )

            # everything else goes into metadata (excluding reserved columns)
            # Use LazyJSONDict with JSON_COLUMNS to defer JSON parsing until accessed
            metadata_dict = {
                k: v
                for k, v in row_dict.items()
                if v is not None and k not in reserved_columns()
            }
            lazy_metadata = LazyJSONDict(metadata_dict, json_keys=JSON_COLUMNS)

            # Use normal constructor for type validation/coercion, then inject LazyJSONDict
            # for metadata for lazy parsing behavior
            info = TranscriptInfo(
                transcript_id=transcript_id,
                source_type=EVAL_LOG_SOURCE_TYPE,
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
                metadata={},
            )
            object.__setattr__(info, "metadata", lazy_metadata)
            yield info

    @override
    async def count(self, query: Query | None = None) -> int:
        assert self._conn is not None
        if self._is_empty:
            return 0
        query = query or Query()
        # For count, only WHERE matters (ignore limit/shuffle/order_by)
        count_query = Query(where=query.where)
        suffix, params, _ = count_query.to_sql_suffix("sqlite")
        sql = f"SELECT COUNT(*) FROM {quote_identifier(TRANSCRIPTS)}{suffix}"
        result = self._conn.execute(sql, params).fetchone()
        assert result is not None
        return int(result[0])

    @override
    async def distinct(
        self, column: str, condition: Condition | None
    ) -> list[ScalarValue]:
        assert self._conn is not None
        if self._is_empty:
            return []
        col_name = validate_column(column, self._columns)
        quoted_column = quote_identifier(col_name)
        quoted_table = quote_identifier(TRANSCRIPTS)
        if condition is not None:
            where_sql, params = condition_as_sql(condition, "sqlite")
            sql = (
                f"SELECT DISTINCT {quoted_column} FROM {quoted_table} "
                f"WHERE {where_sql} ORDER BY {quoted_column} ASC"
            )
        else:
            params = []
            sql = (
                f"SELECT DISTINCT {quoted_column} FROM {quoted_table} "
                f"ORDER BY {quoted_column} ASC"
            )
        result = self._conn.execute(sql, params).fetchall()
        return [row[0] for row in result]

    @override
    async def transcript_ids(self, query: Query | None = None) -> dict[str, str | None]:
        assert self._conn is not None
        if self._is_empty:
            return {}
        query = query or Query()

        suffix, params, register_shuffle = query.to_sql_suffix(
            "sqlite",
            shuffle_column="sample_id",
            available_columns=self._columns,
        )
        if register_shuffle:
            register_shuffle(self._conn)

        sql = f"SELECT * FROM {quote_identifier(TRANSCRIPTS)}{suffix}"
        cursor = self._conn.execute(sql, params)
        column_names = [desc[0] for desc in cursor.description]

        result: dict[str, str | None] = {}
        for row in cursor:
            row_dict = dict(zip(column_names, row, strict=True))
            tid = row_dict.get("transcript_id") or row_dict.get("sample_id")
            uri = row_dict.get("source_uri") or row_dict.get("log")
            if tid:
                result[tid] = uri
        return result

    @override
    async def read_one(
        self, transcript_id: str, content: TranscriptContent, max_bytes: int | None
    ) -> Transcript | None:
        path = self._logs_input
        if max_bytes is None or not isinstance(path, str) or not path.endswith(".eval"):
            return await super().read_one(transcript_id, content, max_bytes)

        fs = _LogFilesystem()
        try:
            info = await fs.info(path)
            if info.type != "file":
                return None
            sample = await anyio.to_thread.run_sync(
                self._find_sample, info, transcript_id
            )
            if sample is None:
                return None
            t, member = sample
            # A URI can be overwritten between requests. Keep its ZIP offsets
            # local to this lookup and fetch only the selected member.
            reader = AsyncZipReader(fs, path)
            entry = await reader.get_member_entry(member)
            return await _read_eval_member(reader, entry, t, content, max_bytes)
        finally:
            await fs.close()

    def _find_sample(
        self, info: FileInfo, transcript_id: str
    ) -> tuple[TranscriptInfo, str] | None:
        df = cached_log_samples(lambda path: _read_samples([path]), info)
        if df.empty:
            return None
        # sample_id includes the synthesized IDs used for older logs. Only
        # normalize the selected row, without touching the shared SQLite cache.
        selected = df.loc[df["sample_id"] == transcript_id].head(1)
        if selected.empty:
            return None
        self._conn = sqlite3.connect(":memory:")
        try:
            selected.to_sql(TRANSCRIPTS, self._conn, index=False)
            self._read_columns()
            t = next(self._select(None))
            return t, self._sample_filename(t)
        finally:
            self._conn.close()
            self._conn = None

    @override
    async def read(
        self,
        t: TranscriptInfo,
        content: TranscriptContent,
        max_bytes: int | None = None,
    ) -> Transcript:
        if not t.source_uri:
            raise ValueError("source_uri must be set")
        if self._is_empty:
            raise ValueError("cannot read from an empty transcript view")

        recorder_type = recorder_type_for_location(t.source_uri)
        if recorder_type is EvalRecorder:
            zip_reader, entry = await self._get_zip_reader_and_entry(t)
            return await _read_eval_member(zip_reader, entry, t, content, max_bytes)
        else:
            events_filter = "all" if content.timeline is not None else content.events
            # JSON format - read sample via inspect_ai and serialize
            with trace_action(
                logger,
                "Scout Eval Log Read",
                f"Reading from {t.source_uri}",
            ):
                id_, epoch = self._get_sample_id_and_epoch(t)
                sample = await recorder_type.read_log_sample(t.source_uri, id_, epoch)
                sample_bytes = sample.model_dump_json().encode("utf-8")
                # max_bytes guards the parse only: the full sample has
                # already been fetched into memory above.
                if max_bytes is not None and len(sample_bytes) > max_bytes:
                    raise TranscriptTooLargeError(
                        t.transcript_id, len(sample_bytes), max_bytes
                    )
                transcript = await load_filtered_transcript(
                    io.BytesIO(sample_bytes),
                    t,
                    content.messages,
                    events_filter,
                    metadata=content.metadata is not False,
                )

        return resolve_timelines_and_filter_events(transcript, content)

    @override
    async def open(
        self,
        t: TranscriptInfo,
        content: TranscriptContent,
    ) -> TranscriptHandle:
        """Open a streaming handle to transcript content.

        The returned handle references ``self`` (filesystem, ``read``), so use
        it within the view's `connect()`/`disconnect()` lifetime.

        A spooled parse that hits malformed JSON (NaN/Inf) falls back to
        `read()`, which re-reads the ZIP member -- and `read()` itself retries
        ijson before its own json5 fallback, so such a sample is streamed
        three times. Accepted rather than adding dedicated member spooling.
        """
        if not t.source_uri:
            raise ValueError("source_uri must be set")

        async def load() -> Transcript:
            # `read()` returns stored timelines whenever it loads all events,
            # requested or not. The handle contract
            # is "content is whatever the handle was opened for", and the
            # spooled path never carries timelines, so an unrequested stored
            # timeline is dropped here -- otherwise the same scan records
            # different `input` on either side of the spool threshold.
            transcript = await self.read(t, content)
            if content.timeline is None and transcript.timelines:
                transcript = transcript.model_copy(update={"timelines": []})
            return transcript

        if recorder_type_for_location(t.source_uri) is not EvalRecorder:
            # JSON format not yet supported for streaming reads.
            return MaterializedTranscriptHandle(load, t)

        zip_reader, entry = await self._get_zip_reader_and_entry(t)

        if entry.uncompressed_size > constants_mod.RECORD_CELL_MAX_BYTES:
            logger.warning(
                "Transcript %s: raw sample is %d bytes and its recorded input "
                "may exceed the parquet cell cap (%d); if it does, the result "
                "row will reference the source instead of copying it.",
                t.transcript_id,
                entry.uncompressed_size,
                constants_mod.RECORD_CELL_MAX_BYTES,
            )

        # Small files, or timeline requests (which need the full in-memory
        # event set to resolve stored timeline UUID references), use the
        # existing materialized read path unchanged.
        if (
            entry.uncompressed_size <= constants_mod.SPOOL_THRESHOLD_BYTES
            or content.timeline is not None
        ):
            return MaterializedTranscriptHandle(load, t)

        # Inside the files cache, so its cleanup removes the spools too.
        spool_dir = (
            self._files_cache.cache_dir / "spool"
            if self._files_cache
            else Path(tempfile.gettempdir())
        )
        spool_dir.mkdir(parents=True, exist_ok=True)

        async def parse() -> StreamParseResult:
            async with await zip_reader.open_member(entry) as json_iterable:
                return await stream_parse_to_spool(
                    json_iterable,
                    content.messages,
                    content.events,
                    spool_dir,
                    metadata=content.metadata is not False,
                )

        return SpooledTranscriptHandle(t, parse, load)

    @override
    async def read_messages_events(
        self, t: TranscriptInfo
    ) -> TranscriptMessagesAndEvents:
        if not t.source_uri:
            raise ValueError("source_uri must be set")
        if self._is_empty:
            raise ValueError("cannot read from an empty transcript view")

        id_, epoch = self._get_sample_id_and_epoch(t)
        sample_filename = f"samples/{id_}_epoch_{epoch}.json"

        recorder_type = recorder_type_for_location(t.source_uri)
        if recorder_type is EvalRecorder:
            # Create filesystem - ownership transfers to the returned CM only on
            # success; close it here if anything fails before then so we don't
            # leak its S3 client/session ("Unclosed client session").
            fs = AsyncFilesystem()
            try:
                source_uri = (
                    await self._files_cache.resolve_remote_uri_to_local(
                        fs, t.source_uri
                    )
                    if self._files_cache
                    else t.source_uri
                )
                zip_reader = CachingAsyncZipReader(fs, source_uri)
                entry = await zip_reader.get_member_entry(sample_filename)
                inner_cm = await zip_reader.open_member_raw(entry)
            except BaseException:
                await fs.close()
                raise
            return TranscriptMessagesAndEvents(
                data=_OwnedZipStreamContextManager(fs, inner_cm),
                compression_method=entry.compression_method,
                uncompressed_size=entry.uncompressed_size,
            )
        else:
            # JSON format - read sample via inspect_ai and serialize
            sample = await recorder_type.read_log_sample(t.source_uri, id_, epoch)
            sample_bytes = sample.model_dump_json().encode("utf-8")
            return TranscriptMessagesAndEvents(
                data=BytesContextManager(sample_bytes),
                compression_method=None,
                uncompressed_size=len(sample_bytes),
            )

    async def disconnect(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            self._columns = set()

        if self._fs is not None:
            await self._fs.close()
            self._fs = None

    def _get_sample_id_and_epoch(self, t: TranscriptInfo) -> tuple[str, int]:
        """Get sample id and epoch from database."""
        assert self._conn is not None
        cursor = self._conn.execute(
            f"SELECT id, epoch FROM {quote_identifier(TRANSCRIPTS)} "
            "WHERE sample_id = ?",
            (t.transcript_id,),
        )
        row = cursor.fetchone()
        assert row is not None
        return row[0], row[1]

    def _sample_filename(self, t: TranscriptInfo) -> str:
        id_, epoch = self._get_sample_id_and_epoch(t)
        return f"samples/{id_}_epoch_{epoch}.json"

    async def _get_zip_reader_and_entry(
        self, t: TranscriptInfo
    ) -> tuple[CachingAsyncZipReader, ZipEntry]:
        """Get ZIP reader and entry for transcript's sample file."""
        sample_file_name = self._sample_filename(t)

        if not self._fs:
            self._fs = AsyncFilesystem()

        assert t.source_uri  # validated by callers
        source_uri = (
            await self._files_cache.resolve_remote_uri_to_local(
                self._fs,
                t.source_uri,
            )
            if self._files_cache
            else t.source_uri
        )
        zip_reader = CachingAsyncZipReader(self._fs, source_uri)
        entry = await zip_reader.get_member_entry(sample_file_name)
        return zip_reader, entry


async def _read_eval_member(
    reader: AsyncZipReader,
    entry: ZipEntry,
    t: TranscriptInfo,
    content: TranscriptContent,
    max_bytes: int | None,
) -> Transcript:
    _check_sample_size(t, entry.uncompressed_size, max_bytes)
    with trace_action(
        logger, "Scout Eval Log Read", f"Reading from {t.source_uri} ({entry.filename})"
    ):
        async with await reader.open_member(entry) as chunks:
            if max_bytes is None:
                # Stored timelines can reference events outside the requested subset.
                events = "all" if content.timeline is not None else content.events
                transcript = await load_filtered_transcript(
                    chunks,
                    t,
                    content.messages,
                    events,
                    metadata=content.metadata is not False,
                )
                return resolve_timelines_and_filter_events(transcript, content)

            payload = io.BytesIO()
            async for chunk in chunks:
                _check_sample_size(t, payload.tell() + len(chunk), max_bytes)
                payload.write(chunk)

        return await anyio.to_thread.run_sync(
            load_bounded_transcript, payload.getvalue(), t, content
        )


def _check_sample_size(t: TranscriptInfo, size: int, max_bytes: int | None) -> None:
    if max_bytes is not None and size > max_bytes:
        raise TranscriptTooLargeError(t.transcript_id, size, max_bytes)


def transcripts_from_logs(logs: Logs) -> Transcripts:
    """Read sample transcripts from eval logs.

    Args:
        logs: Log paths as file(s) or directories.

    Returns:
        Transcripts: Collection of transcripts for scanning.
    """
    return EvalLogTranscripts(logs)


def _index_logs(logs: Logs) -> pd.DataFrame:
    """Index eval logs into a DataFrame with two-level caching.

    Caching: Per-file DataFrames are cached via samples_df_with_caching (L1 cache).
    SQLite database caching is handled at the connection level in EvalLogTranscriptsView.

    Args:
        logs: Paths to eval log files or directories

    Returns:
        DataFrame with one row per sample from all logs
    """
    from inspect_scout._display._display import display

    with display().text_progress("Indexing", True) as progress:

        def read_samples(path: str) -> pd.DataFrame:
            with trace_action(logger, "Scout Eval Log Index", f"Indexing {path}"):
                df = _read_samples([path])
            progress.update(path)
            return df

        return samples_df_with_caching(read_samples, logs)


async def _index_logs_async(logs: Logs) -> pd.DataFrame:
    """`_index_logs` awaiting the log expansion rather than nesting it."""
    from inspect_scout._display._display import display

    with display().text_progress("Indexing", True) as progress:

        def read_samples(path: str) -> pd.DataFrame:
            with trace_action(logger, "Scout Eval Log Index", f"Indexing {path}"):
                df = _read_samples([path])
            progress.update(path)
            return df

        return await samples_df_with_caching_async(read_samples, logs)


def _read_samples(paths: list[str]) -> pd.DataFrame:
    """Read a combined samples DataFrame for the given eval logs.

    Args:
        paths: Paths to eval log files

    Returns:
        DataFrame with one row per sample from all logs
    """
    # This cast is wonky, but the public function, samples_df, uses overloads
    # to make the return type be a DataFrame when strict=True. Since we're
    # calling the helper method, we'll just have to cast it.
    df = cast(
        pd.DataFrame,
        _read_samples_df_serial(
            paths,
            TranscriptColumns,
            full=False,
            strict=True,
            progress=False,
        ),
    )

    # The transcript_id uses the computed sample_id
    # value, which will properly handle old eval log
    # that are missing uuids for samples (so we use the value
    # from the synthesized sample_id column rather than the `id`
    # prop from the sample itself.
    if not df.empty:
        df["transcript_id"] = df["sample_id"]
    return df


def _compute_cache_key_from_logs(logs: Logs) -> str:
    """Compute cache key from logs path (not etags, for speed).

    Args:
        logs: Log paths to compute key from

    Returns:
        SHA256 hash of normalized logs path as cache key
    """
    from pathlib import Path

    # Normalize logs to a canonical string representation
    if isinstance(logs, (str, PathLike)):
        key_data = str(Path(logs).resolve())
    elif isinstance(logs, EvalLogInfo):
        key_data = logs.name
    else:
        # Sequence of logs
        paths = sorted(
            str(Path(log).resolve()) if isinstance(log, (str, PathLike)) else log.name
            for log in logs
        )
        key_data = json.dumps(paths)

    return hashlib.sha256(key_data.encode()).hexdigest()


def sample_score(sample: EvalSample | EvalSampleSummary) -> Value | None:
    if not sample.scores:
        return None

    score = next(iter(sample.scores.values()), None)
    if score is None:
        return None

    if isinstance(score.value, dict) and "value" in score.value:
        return score.value.get("value", None)
    else:
        return score.value


def sample_score_explanation(sample: EvalSample | EvalSampleSummary) -> str | None:
    """The headline scorer's explanation, where it recorded one.

    Reads the same score `sample_score` reads — the first — so the value and
    the account of it can never come from different scorers.
    """
    if not sample.scores:
        return None

    score = next(iter(sample.scores.values()), None)
    if score is None:
        return None

    return score.explanation


def sample_success(sample: EvalSample | EvalSampleSummary) -> bool | None:
    if not sample.scores:
        return None

    score = next(iter(sample.scores.values()), None)
    if not score:
        return None

    # scores can explicitly mark themselves as successful/unsuccesful
    if score.metadata and "success" in score.metadata:
        success = score.metadata.get("success", None)
        if isinstance(success, bool | None):
            return success

    # otherwise use standard value_to_float on scalers
    if isinstance(score.value, str | int | float | bool):
        return value_to_float()(score.value) > 0
    # lists/dicts get None
    else:
        return None


def transcript_info_from_eval_sample(
    eval_sample: EvalSample,
    *,
    eval_id: str,
    log_location: str | None,
    model: str | None,
    trust_content: bool | None = None,
) -> TranscriptInfo:
    """Build a `TranscriptInfo` from a completed `EvalSample`.

    Companion to the offline parquet reader's `TranscriptInfo` construction.
    Used by inspect_ai's per-sample scan dispatch (where the EvalSample is
    available in-memory immediately after the sample completes) so that
    transcripts originating from a live eval expose the same column set
    to downstream filters as transcripts read back from an eval log.

    `log_location` is the absolute or relative path the parent eval log
    will be written to; `eval_id` is the parent eval's id; `model` is
    the *eval* model (scanners run with their own model via
    `init_scan_model_context`); `trust_content` is the parent eval's
    `ViewerConfig.trust_content`, recorded with the scan results.
    """
    from inspect_ai.analysis._dataframe.samples.extract import auto_sample_id

    return TranscriptInfo(
        transcript_id=eval_sample.uuid or auto_sample_id(eval_id, eval_sample),
        source_type=EVAL_LOG_SOURCE_TYPE,
        source_id=eval_id,
        source_uri=log_location,
        date=eval_sample.completed_at or eval_sample.started_at,
        task_id=str(eval_sample.id),
        task_repeat=eval_sample.epoch,
        model=model,
        score=cast(JsonValue, sample_score(eval_sample)),
        score_explanation=sample_score_explanation(eval_sample),
        success=sample_success(eval_sample),
        message_count=len(eval_sample.messages),
        total_time=eval_sample.total_time,
        error=eval_sample.error.message if eval_sample.error is not None else None,
        trust_content=trust_content,
        metadata=dict(eval_sample.metadata),
    )


def transcript_from_eval_sample(
    eval_sample: EvalSample,
    *,
    eval_id: str,
    log_location: str | None,
    model: str | None,
    trust_content: bool | None = None,
) -> Transcript:
    """Build a `Transcript` from a completed `EvalSample`.

    Wraps `transcript_info_from_eval_sample` and attaches `messages` +
    `events` + `timelines` (synthesizing a timeline from events when
    none is stored).
    """
    from inspect_ai.event import timeline_build

    info = transcript_info_from_eval_sample(
        eval_sample,
        eval_id=eval_id,
        log_location=log_location,
        model=model,
        trust_content=trust_content,
    )

    timelines: list[Timeline] = list(eval_sample.timelines or [])
    if not timelines and eval_sample.events:
        timelines = [timeline_build(eval_sample.events)]

    return Transcript.model_construct(
        **info.model_dump(),
        messages=list(eval_sample.messages),
        events=list(eval_sample.events),
        timelines=timelines,
    )


# Standard transcript column extractors
def _source_type(log: EvalLog) -> str:
    """Return constant source type for eval logs."""
    return EVAL_LOG_SOURCE_TYPE


def _source_id(log: EvalLog) -> str | None:
    """Return eval_id as source_id."""
    return log.eval.eval_id


def _source_uri(log: EvalLog) -> str | None:
    """Return log location as source_uri (plain path without file:// prefix)."""
    location = log.location
    if location and location.startswith("file://"):
        # Strip file:// prefix to get plain path
        return location[7:]
    return location


def _agent(log: EvalLog) -> str | None:
    if log.eval.solver is not None:
        return log.eval.solver
    elif len(log.plan.steps) > 0:
        return log.plan.steps[-1].solver
    else:
        return None


def _agent_args(log: EvalLog) -> dict[str, Any] | None:
    if log.eval.solver is not None:
        return log.eval.solver_args
    elif len(log.plan.steps) > 0:
        return log.plan.steps[-1].params
    else:
        return None


TranscriptColumns: list[Column] = (
    EvalId
    + EvalLogPath
    + [
        # Standard transcript columns (aliases for filtering)
        EvalColumn("source_type", path=_source_type, required=True),
        EvalColumn("source_id", path=_source_id, required=True),
        EvalColumn("source_uri", path=_source_uri, required=True),
        # Eval info columns
        EvalColumn("date", path="eval.created", type=datetime, required=True),
        EvalColumn("eval_status", path="status", required=True),
        EvalColumn("eval_tags", path="eval.tags", default="", value=list_as_str),
        EvalColumn("eval_metadata", path="eval.metadata", default={}),
        EvalColumn("task_set", path="eval.task", required=True, value=remove_namespace),
        EvalColumn("task_args", path="eval.task_args", default={}),
        EvalColumn("agent", path=_agent),
        EvalColumn("agent_args", path=_agent_args, default={}),
        EvalColumn("model", path="eval.model", required=True),
        EvalColumn("model_options", path="eval.model_generate_config", default={}),
        EvalColumn("generate_config", path="eval.model_generate_config", default={}),
        EvalColumn("model_roles", path="eval.model_roles", default={}),
        # Sample columns
        SampleColumn("task_id", path="id", required=True, type=str),
        SampleColumn("id", path="id", required=True, type=str),
        SampleColumn("task_repeat", path="epoch", required=True),
        SampleColumn("epoch", path="epoch", required=True),
        SampleColumn("input", path=sample_input_as_str, required=True),
        SampleColumn("target", path="target", required=True, value=list_as_str),
        SampleColumn("sample_metadata", path="metadata", default={}),
        SampleColumn("score", path=sample_score),
        SampleColumn("score_explanation", path=sample_score_explanation),
        SampleColumn("success", path=sample_success),
        SampleColumn("score_*", path="scores", value=score_values),
        SampleColumn("total_tokens", path=sample_total_tokens),
        SampleColumn("message_count", path="message_count", default=None),
        SampleColumn("total_time", path="total_time"),
        SampleColumn("working_time", path="working_time"),
        SampleColumn("error", path="error", default=""),
        SampleColumn("limit", path="limit", default=""),
        EvalColumn("trust_content", path="eval.viewer.trust_content"),
    ]
)


JSON_COLUMNS: Final[list[str]] = [
    "eval_metadata",
    "task_args",
    "solver_args",
    "generate_config",
    "model_roles",
    "input",
    "sample_metadata",
]
