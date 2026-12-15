import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from os import PathLike
from typing import Any, Literal, Protocol, Sequence, TypeAlias, cast

from inspect_ai._util.zip_common import ZipCompressionMethod
from inspect_ai.event import Timeline
from inspect_ai.event._event import Event
from inspect_ai.log._file import (
    EvalLogInfo,
)
from inspect_ai.model._chat_message import ChatMessage
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    field_serializer,
)

MessageType = Literal["system", "user", "assistant", "tool"]
"""Message types."""


class BytesStreamContextManager(Protocol):
    """Protocol for async context managers that yield byte streams with explicit cleanup."""

    async def __aenter__(self) -> AsyncIterator[bytes]: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None: ...

    async def aclose(self) -> None:
        """Explicitly close resources. Safe to call multiple times or after __aexit__."""
        ...


class TranscriptTooLargeError(Exception):
    """Raised when transcript content exceeds size limit."""

    def __init__(self, transcript_id: str, size: int, max_size: int):
        self.transcript_id = transcript_id
        self.size = size
        self.max_size = max_size
        super().__init__(f"Transcript {transcript_id}: {size} bytes exceeds {max_size}")


class TranscriptTooLargeToRecordError(Exception):
    """A serialized input cell is too big for a parquet cell; the row degrades to a reference."""

    def __init__(self, transcript_id: str, cell: str, size: int):
        from .._util import constants

        self.transcript_id = transcript_id
        self.cell = cell
        self.size = size
        super().__init__(
            f"Transcript {transcript_id}: serialized '{cell}' is {size} bytes, "
            f"over the {constants.RECORD_CELL_MAX_BYTES} byte parquet cell cap"
        )


EventType = Literal[
    "model",
    "tool",
    "compaction",
    "branch",
    "approval",
    "sentinel",
    "sandbox",
    "info",
    "store",
    "logger",
    "error",
    "span_begin",
    "span_end",
]
"""Event types."""

MessageFilter: TypeAlias = Literal["all"] | Sequence[MessageType] | None
EventFilter: TypeAlias = Literal["all"] | Sequence[EventType | str] | None
TimelineFilter: TypeAlias = Literal[True] | Literal["all"] | Sequence[EventType] | None
MetadataFilter: TypeAlias = bool | None

LogPaths: TypeAlias = (
    PathLike[str] | str | EvalLogInfo | Sequence[PathLike[str] | str | EvalLogInfo]
)


@dataclass
class TranscriptContent:
    """Content filters for transcript loading.

    Specifies which messages, events, and timeline data to include when loading
    transcript content for scanning, and whether to read the sample's metadata,
    target and scores from the log body.
    """

    messages: MessageFilter = field(default=None)
    """Filter for which message types to include."""

    events: EventFilter = field(default=None)
    """Filter for which event types to include."""

    timeline: TimelineFilter = field(default=None)
    """Filter for which timeline events to include."""

    metadata: MetadataFilter = field(default=None)
    """Read the sample's full metadata, target and scores from the log body.

    None and True (the default) read them. False leaves the log's summary
    values in place: metadata thinned to about 1 KB per key, target as a
    single string, and scores as ``score_*`` values only. Declining is
    honored when every scanner in the scan declines; a scanner sharing a
    read with one that wants metadata receives it anyway.
    """

    def to_json(self) -> str:
        """Filters as JSON, for the results `input_content` column."""
        return json.dumps(
            {
                "messages": self.messages,
                "events": self.events,
                "timeline": self.timeline,
                "metadata": self.metadata,
            },
            # A filter may be any Sequence; json only encodes list and tuple.
            default=list,
        )

    @classmethod
    def from_json(cls, s: str) -> "TranscriptContent":
        """Filters from the JSON that `to_json` writes.

        Args:
            s: JSON object of filters, as in the results `input_content` column.

        Returns:
            The filters. A filter the object leaves out is None.

        Raises:
            ValueError: If `s` is not a JSON object, is nested too deeply to
                decode, or has a key or a value that `to_json` does not write.
        """
        try:
            d = json.loads(s)
        except RecursionError as ex:
            raise ValueError("input_content is nested too deeply to decode") from ex
        if not isinstance(d, dict):
            raise ValueError(f"input_content is not a JSON object (got {s[:80]!r})")
        filters = {
            name: d.get(name) for name in ("messages", "events", "timeline", "metadata")
        }
        # A key or a value `to_json` does not write could read as a broader
        # filter: any `metadata` but false reads the full metadata, and so
        # does a misspelt key, which leaves it unset.
        if unknown := sorted(d.keys() - filters.keys()):
            raise ValueError(
                "input_content is not a set of content filters "
                f"(no filter is named {unknown[0]!r}; got {s[:80]!r})"
            )
        for name, value in filters.items():
            if name == "metadata":
                valid = isinstance(value, bool)
            else:
                # A string other than "all" is a filter given as a bare string,
                # which a `content=` override can hold: the scan filtered by it.
                valid = (
                    isinstance(value, str)
                    or (
                        isinstance(value, list)
                        and all(isinstance(item, str) for item in value)
                    )
                    or (name == "timeline" and value is True)
                )
            if value is not None and not valid:
                # The text, not the value: repr() of a deeply nested value
                # can exceed the recursion limit where decoding did not.
                raise ValueError(
                    f"input_content is not a set of content filters "
                    f"({name!r} is not one; got {s[:80]!r})"
                )
        return cls(**filters)


class BytesContextManager:
    """Wraps raw bytes as AsyncContextManager[AsyncIterable[bytes]].

    This adapter satisfies TranscriptMessagesAndEvents.data's type signature.
    For raw bytes, the context manager is a no-op - nothing to clean up.
    """

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aenter__(self) -> "BytesContextManager":
        return self

    async def __aexit__(self, *_: object) -> None:
        pass

    async def aclose(self) -> None:
        """Explicit cleanup. No-op for raw bytes."""
        pass

    def __aiter__(self) -> "BytesContextManager":
        return self

    async def __anext__(self) -> bytes:
        if self._data:
            data = self._data
            self._data = b""
            return data
        raise StopAsyncIteration


@dataclass
class TranscriptMessagesAndEvents:
    """Raw UTF-8 JSON bytes for transcript messages/events.

    The JSON contains at least 'messages' and 'events' fields but may
    include additional data depending on the source.
    """

    data: BytesStreamContextManager
    """Raw UTF-8 JSON bytes, possibly compressed.

    This is a "cold" iterable - the underlying stream is not opened until
    iteration begins. Caller should use as async context manager for cleanup,
    or call aclose() directly if the context manager is never entered.
    """

    compression_method: ZipCompressionMethod | None
    """ZIP compression method per PKWARE APPNOTE spec, or None if uncompressed.

    See: https://pkware.cachefly.net/webdocs/APPNOTE/APPNOTE-6.3.9.TXT (section 4.4.5)
    """

    uncompressed_size: int | None
    """Uncompressed size in bytes, or None if unknown."""


class TranscriptInfo(BaseModel):
    """Transcript identifier, location, and metadata."""

    transcript_id: str
    """Globally unique id for transcript (e.g. sample uuid)."""

    source_type: str | None = Field(default=None)
    """Type of source for transcript (e.g. "eval_log")."""

    source_id: str | None = Field(default=None)
    """Globally unique ID for transcript source (e.g. eval_id)."""

    source_uri: str | None = Field(default=None)
    """Optional. URI for source data (e.g. log file path)."""

    date: str | None = Field(default=None)
    """Date/time when the transcript was created."""

    task_set: str | None = Field(default=None)
    """Set from which transcript task was drawn (e.g. benchmark name)."""

    task_id: str | None = Field(default=None)
    """Identifier for task (e.g. dataset sample id)."""

    task_repeat: int | None = Field(default=None)
    """Repeat for a given task id within a task set (e.g. epoch)."""

    agent: str | None = Field(default=None)
    """Agent used to to execute task.."""

    agent_args: dict[str, Any] | None = Field(default=None)
    """Arguments passed to create agent."""

    model: str | None = Field(default=None)
    """Main model used by agent."""

    model_options: dict[str, Any] | None = Field(default=None)
    """Generation options for main model."""

    score: JsonValue | None = Field(default=None)
    """Value indicating score on task."""

    score_explanation: str | None = Field(default=None)
    """Scorer's account of how it reached `score`, where it gave one.

    The value alone says what the verdict was; this says why. For a scorer that
    runs a test suite it is the suite's own output — which tests were required,
    which passed, which are missing — and that is frequently the only evidence
    that distinguishes a task the agent genuinely failed from one where the
    grading itself misfired. A scanner asked to judge whether a score can be
    trusted cannot answer from the number.
    """

    success: bool | None = Field(default=None)
    """Boolean reduction of score to succeeded/failed."""

    message_count: int | None = Field(default=None)
    """Total messages in conversation."""

    total_time: float | None = Field(default=None)
    """Time required to execute task (seconds)."""

    total_tokens: int | None = Field(default=None)
    """Tokens spent in execution of task."""

    error: str | None = Field(default=None)
    """"Error message that terminated the task."""

    limit: str | None = Field(default=None)
    """Limit that caused the task to exit (e.g. "tokens", "messages, etc.)."""

    trust_content: bool | None = Field(default=None)
    """Whether the viewer may render this transcript's model output richly (markdown, syntax highlighting, ANSI colors, media, links).

    `False` shows it as plain text. `None` (the default) and `True` are trusted, subject to the viewer-wide `trust_content` setting. For eval logs this is the task's `ViewerConfig(trust_content=...)`.
    """

    messages_from: list[str] | None = Field(default=None)
    """`uuid`s of the `ModelEvent`s whose conversation `messages` is.

    `messages` is taken from these calls' input and output, in order (a trimming compaction keeps only part of an earlier call's), possibly followed by messages added after the last call. Usually one call; more than one when the conversation is spliced together across compactions or sessions. `None` when the source doesn't say (e.g. eval logs, where `messages` is the sample's own conversation).
    """

    metadata: dict[str, Any] = Field(default_factory=dict)
    """Transcript source specific metadata."""

    model_config = ConfigDict(protected_namespaces=())


class Transcript(TranscriptInfo):
    """Transcript info and transcript content (messages and events)."""

    messages: list[ChatMessage] = Field(default_factory=list)
    """Main message thread."""

    events: list[Event] = Field(default_factory=list)
    """Events from transcript."""

    timelines: list[Timeline] = Field(default_factory=list)
    """Timeline views over the transcript."""

    @field_serializer("metadata", mode="wrap")
    def _serialize_metadata(
        self, metadata: dict[str, Any], handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        from .util import LazyJSONDict

        return cast(
            dict[str, Any],
            handler(
                metadata.to_dict() if isinstance(metadata, LazyJSONDict) else metadata
            ),
        )
