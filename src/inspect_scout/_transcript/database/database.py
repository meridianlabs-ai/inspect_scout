import abc
from types import TracebackType
from typing import AsyncIterable, AsyncIterator, Iterable, Type

import pyarrow as pa
from typing_extensions import Self

from inspect_scout._transcript.transcripts import Transcripts

from ..._query import Column, Query
from ..._query.condition import Condition, ScalarValue
from ..handle import MaterializedTranscriptHandle, TranscriptHandle
from ..types import (
    Transcript,
    TranscriptContent,
    TranscriptInfo,
    TranscriptMessagesAndEvents,
)


class TranscriptsView(abc.ABC):
    """Read-only view of transcripts database."""

    @abc.abstractmethod
    async def connect(self) -> None:
        """Connect to transcripts database."""
        ...

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Disconnect from transcripts database."""
        ...

    async def __aenter__(self) -> Self:
        """Connect to transcripts database."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: Type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        """Disconnect from transcripts database."""
        await self.disconnect()
        return None

    @abc.abstractmethod
    async def transcript_ids(self, query: Query | None = None) -> dict[str, str | None]:
        """Get transcript IDs matching query.

        Optimized method that returns only transcript IDs without loading
        full metadata.

        Args:
            query: Query with where/limit/shuffle/order_by criteria.

        Returns:
            Dict of transcript IDs => location | None
        """
        ...

    @abc.abstractmethod
    def select(self, query: Query | None = None) -> AsyncIterator[TranscriptInfo]:
        """Select transcripts matching query.

        Args:
            query: Query with where/limit/shuffle/order_by criteria.
        """
        ...

    @abc.abstractmethod
    async def count(self, query: Query | None = None) -> int:
        """Count transcripts matching query.

        Args:
            query: Query with where criteria (limit/shuffle/order_by ignored).

        Returns:
            Number of matching transcripts.
        """
        ...

    async def read_one(
        self, transcript_id: str, content: TranscriptContent, max_bytes: int | None
    ) -> Transcript | None:
        """Open a fresh view for one lookup and close it before returning.

        Bounded readers can keep the entire connection on a worker. General
        sources such as log directories use the streaming view interface.
        """
        query = Query(where=[Column("transcript_id") == transcript_id])
        async with self:
            # Exhaust the index so it closes here, in the task that opened it.
            infos = [info async for info in self.select(query)]
            return await self.read(infos[0], content, max_bytes) if infos else None

    @abc.abstractmethod
    async def read(
        self,
        t: TranscriptInfo,
        content: TranscriptContent,
        max_bytes: int | None = None,
    ) -> Transcript:
        """Read transcript content.

        Args:
            t: Transcript to read.
            content: Content to read (messages, events, etc.)
            max_bytes: Max content size in bytes. Raises TranscriptTooLargeError if exceeded.
        """
        ...

    async def open(
        self,
        t: TranscriptInfo,
        content: TranscriptContent,
    ) -> TranscriptHandle:
        """Open a streaming handle to transcript content.

        The default materializes eagerly via `read()`; backends supporting
        true streaming reads should override. Use the handle within the view's
        connected lifetime.

        Args:
            t: Transcript to open.
            content: Content to read.
        """

        async def load_fn() -> Transcript:
            return await self.read(t, content)

        return MaterializedTranscriptHandle(load_fn, t)

    @abc.abstractmethod
    async def read_messages_events(
        self, t: TranscriptInfo
    ) -> TranscriptMessagesAndEvents:
        """Get messages/events stream handle.

        Returns TranscriptMessagesAndEvents with a lazy `data` context manager.
        The stream is not opened until `data` is entered. Caller can safely
        hold the result after view context exits.

        Note: The JSON may contain an 'attachments' dict at the top level.
        Strings within 'messages' and 'events' may contain references like
        'attachment://<32-char-hex-id>' that must be resolved by looking up
        the ID in the 'attachments' dict.

        Args:
            t: Transcript to read messages/events for.

        Returns:
            TranscriptMessagesAndEvents with lazy data stream.
        """
        ...

    @abc.abstractmethod
    async def distinct(
        self, column: str, condition: Condition | None
    ) -> list[ScalarValue]:
        """Get distinct values of a column, sorted ascending.

        Args:
            column: Column to get distinct values for.
            condition: Filter condition, or None for no filter.

        Returns:
            Distinct values, sorted by column ascending.
        """
        ...


class TranscriptsDB(TranscriptsView):
    """Database of transcripts with write capability."""

    @abc.abstractmethod
    async def insert(
        self,
        transcripts: Iterable[Transcript]
        | AsyncIterable[Transcript]
        | Transcripts
        | pa.RecordBatchReader,
        session_id: str | None = None,
        commit: bool = True,
    ) -> None:
        """Insert transcripts into database.

        Args:
            transcripts: Transcripts to insert (iterable, async iterable, or source).
            session_id: Optional session ID to include in parquet filenames.
                Used for session-scoped compaction at commit time.
            commit: If True (default), commit after insert (compact + index).
                If False, defer commit for batch operations. Call commit()
                explicitly when ready to finalize.
        """
        ...

    @abc.abstractmethod
    async def commit(self, session_id: str | None = None) -> None:
        """Commit pending changes.

        For parquet: compacts data files + rebuilds index.
        For relational DBs: may be a no-op or transaction commit.

        This is called automatically when insert() is called with commit=True
        (the default). Only call this manually when using commit=False with
        insert() for batch operations.

        Args:
            session_id: Optional session ID for session-scoped compaction.
                When provided, parquet files created during this session are
                compacted into fewer larger files before index compaction.
        """
        ...
