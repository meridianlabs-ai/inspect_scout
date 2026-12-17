from __future__ import annotations

import json
from functools import reduce
from typing import TYPE_CHECKING, Any, Iterable, TypeVar

from inspect_ai.event._event import Event
from inspect_ai.model._chat_message import ChatMessage, ChatMessageBase
from pydantic_core import from_json, to_json

from .types import (
    EventFilter,
    MessageFilter,
    MetadataFilter,
    TimelineFilter,
    Transcript,
    TranscriptContent,
)

if TYPE_CHECKING:
    from inspect_ai.event import Timeline


class LazyJSONDict(dict[str, Any]):
    """Dictionary that lazily parses JSON strings on first access.

    Stores raw string values from the database and only attempts JSON
    deserialization when a key is accessed via __getitem__ or get().
    Parsed results are cached in-place to avoid re-parsing.

    Two modes of operation:
    1. Automatic detection (default): Parses any string starting with '{' or '['
    2. Selective parsing: When json_keys is provided, only parses specified keys

    Note: Iteration methods like .items() and .values() return raw values
    without triggering parsing. Only direct key access triggers parsing.

    Serialize with ``to_json_string()``, which splices unparsed values in
    verbatim -- correct, and cheaper than a parse/serialize round-trip.
    Warning: a *generic* serializer cannot do this. ``json.dumps`` and pydantic
    walk the mapping, so an unaccessed key comes out as its raw JSON *string*
    rather than the object it encodes -- silently, with no error. Only
    substitute one into a value that a generic serializer will re-serialize if
    every JSON key is read first; otherwise parse incrementally instead (see
    ``StreamParseResult.metadata``).

    Examples:
        Automatic JSON detection:
        >>> data = LazyJSONDict({"config": '{"key": "value"}', "name": "test"})
        >>> data["config"]  # Triggers parsing, returns dict
        {'key': 'value'}
        >>> data["name"]  # Returns string as-is
        'test'

        Selective parsing (more efficient when you know which keys are JSON):
        >>> data = LazyJSONDict(
        ...     {"config": '{"key": "value"}', "data": '[1,2,3]', "name": "test"},
        ...     json_keys=["config", "data"]
        ... )
        >>> data["config"]  # Triggers parsing, returns dict
        {'key': 'value'}
        >>> data["name"]  # Returns string as-is (not in json_keys)
        'test'
    """

    def __init__(
        self,
        data: dict[str, Any] | None = None,
        json_keys: set[str] | list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize lazy JSON dictionary.

        Args:
            data: Initial dictionary data. Can also pass dict data as first
                positional arg for compatibility with dict() constructor.
            json_keys: Optional set or list of keys that should be parsed as JSON.
                If None (default), automatically detects JSON by checking if strings
                start with '{' or '['. If provided, only parses specified keys.
            **kwargs: Additional key-value pairs to include in the dict.
        """
        if data is not None:
            super().__init__(data, **kwargs)
        else:
            super().__init__(**kwargs)

        # Track which keys have been parsed to avoid re-checking
        self._parsed: set[str] = set()

        # Store JSON keys as a set for O(1) lookup (None means use auto-detection)
        self._json_keys: set[str] | None = (
            set(json_keys) if json_keys is not None else None
        )

    def __getitem__(self, key: str) -> Any:
        """Get value, lazily parsing JSON strings on first access."""
        # If already parsed, return the (possibly modified) value
        if key in self._parsed:
            return super().__getitem__(key)

        # Mark as parsed to avoid re-checking
        self._parsed.add(key)

        # Get raw value
        value = super().__getitem__(key)

        # Determine if we should try to parse this value
        should_parse = self._should_parse_value(key, value)

        if should_parse:
            try:
                parsed = json.loads(value)
                # Update the dict with parsed value in-place
                super().__setitem__(key, parsed)
                return parsed
            except (json.JSONDecodeError, ValueError):
                # Not valid JSON, return as-is
                return value

        # Not a candidate for parsing, return as-is
        return value

    def copy(self) -> "LazyJSONDict":
        """Copy preserving lazy-parse state.

        ``dict.copy()`` returns a plain ``dict``, which strands every key nobody
        has read yet as its raw JSON string for the life of the copy.
        """
        clone = LazyJSONDict(dict(self), json_keys=self._json_keys)
        clone._parsed = set(self._parsed)
        return clone

    def mark_parsed(self, keys: Iterable[str]) -> None:
        """Record ``keys`` as final, so they are never parsed on read.

        Used when merging in values that are already real objects.
        """
        self._parsed |= set(keys)

    def unread_json(self, key: str) -> str | None:
        """Raw text of ``key`` if it holds JSON nobody has parsed yet, else None.

        Decided without parsing, so it stays cheap for huge values.
        """
        value = super().__getitem__(key)
        if key in self._parsed or not self._should_parse_value(key, value):
            return None
        return value if value[:1] in ("{", "[") else None

    def _should_parse_value(self, key: str, value: Any) -> bool:
        """Determine if a value should be parsed as JSON.

        Args:
            key: The dictionary key being accessed.
            value: The raw value to potentially parse.

        Returns:
            True if the value should be parsed as JSON, False otherwise.
        """
        if not isinstance(value, str):
            return False

        if self._json_keys is None:
            # Auto-detection mode: check if string looks like JSON
            return bool(value and value[0] in ("{", "["))
        else:
            # Selective mode: only parse specified keys
            return key in self._json_keys

    def _is_json_text(self, key: str, value: Any) -> bool:
        if not (self._should_parse_value(key, value) and value[:1] in ("{", "[")):
            return False
        try:
            from_json(value)
        except ValueError:
            return False
        return True

    def get(self, key: str, default: Any = None) -> Any:
        """Get with default value, applying lazy parsing."""
        try:
            return self[key]
        except KeyError:
            return default

    def to_json_string(self) -> str:
        """Serialize to JSON string without parsing unparsed JSON values.

        Creates a JSON string representation efficiently by:
        - For unparsed keys holding valid JSON text: inserting it directly
        - For everything else: serializing with pydantic ``to_json``, which
          falls back to ``str`` for values JSON cannot represent

        This avoids unnecessary parse→serialize round-trips for JSON strings
        that are going to end up as JSON strings in the output anyway.

        Returns:
            JSON string representation of the dictionary.
        """
        if not self:
            return "{}"

        parts = []
        for key in self.keys():
            encoded_key = json.dumps(key, ensure_ascii=False)
            raw = self.unparsed_json(key)
            encoded_value = (
                raw
                if raw is not None
                else to_json(super().__getitem__(key), fallback=str).decode("utf-8")
            )
            parts.append(f"{encoded_key}:{encoded_value}")

        return "{" + ",".join(parts) + "}"

    def unparsed_json(self, key: str) -> str | None:
        """Return unread object/array JSON text without materializing it.

        Args:
            key: Dictionary key to inspect.

        Returns:
            Original JSON text, or None when the value needs serialization.
        """
        value = super().__getitem__(key)
        if key not in self._parsed and self._is_json_text(key, value):
            return str(value)
        return None

    def to_dict(self) -> dict[str, Any]:
        """Resolve unread JSON objects and arrays for generic serializers.

        Scalar-looking strings stay strings, matching `to_json_string()`.
        Already parsed values retain any changes made by the caller.
        """
        return {
            key: self[key]
            if key not in self._parsed and self._is_json_text(key, value)
            else value
            for key, value in self.items()
        }


def merge_metadata(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Merge ``overrides`` over ``base`` without stranding unread JSON keys.

    ``base.copy() | overrides`` cannot be used: ``dict.copy()`` and
    ``dict.__or__`` both return a plain ``dict`` even for a subclass, so every
    :class:`LazyJSONDict` key nobody had read yet would stay a raw JSON string
    for the life of the result.
    """
    if not overrides:
        return base
    if isinstance(base, LazyJSONDict):
        merged = base.copy()
        merged.update(overrides)
        merged.mark_parsed(overrides.keys())
        return merged
    return base | overrides


def union_transcript_contents(
    contents: Iterable[TranscriptContent],
) -> TranscriptContent:
    """Create the narrowest TranscriptContent that satisfies all passed TranscriptContent's.

    Each scanner has its own TranscriptContent filter describing what data it needs
    from the transcript. This function combines these individual scanner requirements
    into a single filter that represents the union of all needs. The goal is to
    create the narrowest possible filter that still satisfies every scanner's
    requirements, minimizing the amount of data loaded from large transcripts.

    Args:
        contents: Iterable of TranscriptContent objects, each representing a
            scanner's data requirements.

    Returns:
        A new TranscriptContent containing the union of all scanner filters.
    """
    return reduce(
        _union_contents,
        contents,
        TranscriptContent(messages=None, events=None, timeline=None, metadata=False),
    )


def resolve_timelines_and_filter_events(
    transcript: Transcript, content: TranscriptContent
) -> Transcript:
    """Post-process a loaded transcript for timeline requests."""
    # Fallback: older eval logs don't store timelines, so build
    # from events.
    if content.timeline is not None and not transcript.timelines and transcript.events:
        from inspect_ai.event import timeline_build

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
        transcript = transcript.model_copy(
            update={"events": filter_list(transcript.events, content.events)}
        )

    return transcript


def filter_transcript(transcript: Transcript, content: TranscriptContent) -> Transcript:
    """Filter a transcript based on specified content filters.

    Args:
        transcript: The original transcript to filter.
        content: Content filters specifying which messages and events to include.

    Returns:
        A new Transcript with filtered messages and events based on the content specification.
    """
    # Use model_construct to avoid materializing LazyJSONDict metadata
    return Transcript.model_construct(
        transcript_id=transcript.transcript_id,
        source_type=transcript.source_type,
        source_id=transcript.source_id,
        source_uri=transcript.source_uri,
        date=transcript.date,
        task_set=transcript.task_set,
        task_id=transcript.task_id,
        task_repeat=transcript.task_repeat,
        agent=transcript.agent,
        agent_args=transcript.agent_args,
        model=transcript.model,
        model_options=transcript.model_options,
        score=transcript.score,
        score_explanation=transcript.score_explanation,
        success=transcript.success,
        message_count=transcript.message_count,
        total_time=transcript.total_time,
        total_tokens=transcript.total_tokens,
        error=transcript.error,
        limit=transcript.limit,
        trust_content=transcript.trust_content,
        messages_from=transcript.messages_from,
        metadata=transcript.metadata,
        messages=filter_list(transcript.messages, content.messages),
        events=filter_list(transcript.events, content.events),
        timelines=filter_timelines(transcript.timelines, content.timeline),
    )


def _union_contents(a: TranscriptContent, b: TranscriptContent) -> TranscriptContent:
    return TranscriptContent(
        messages=_union_filters(a.messages, b.messages),
        events=_union_filters(a.events, b.events),
        timeline=_union_filters(a.timeline, b.timeline),
        metadata=_union_metadata(a.metadata, b.metadata),
    )


def _union_metadata(a: MetadataFilter, b: MetadataFilter) -> MetadataFilter:
    # None (unset) means read, so it beats False. Not `_union_filters`: its
    # TypeVar excludes bool, and it reads True as "timeline all".
    return False if a is False and b is False else None


T = TypeVar("T", MessageFilter, EventFilter, TimelineFilter)


def _union_filters(a: T, b: T) -> T:
    if a == "all" or b == "all":
        return "all"
    if a is None:
        return b
    if b is None:
        return a
    # At this point, both a and b are non-None and non-"all".
    # True is normalized before reaching here, but narrow for mypy.
    if a is True or b is True:
        return True
    return list(set(a) | set(b))


TMessageOrEvent = TypeVar("TMessageOrEvent", ChatMessage, Event)


def filter_list(
    items: list[TMessageOrEvent],
    filter_value: MessageFilter | EventFilter,
) -> list[TMessageOrEvent]:
    return (
        []
        if filter_value is None
        else (
            items
            if filter_value == "all"
            else [item for item in items if _matches_filter(item, filter_value)]
        )
    )


def filter_timelines(
    timelines: list[Timeline],
    filter_value: TimelineFilter,
) -> list[Timeline]:
    """Filter timelines by pruning event types.

    Args:
        timelines: List of Timeline objects.
        filter_value: Timeline filter (None=empty, "all"=all, list=event types to keep).

    Returns:
        Filtered list of Timeline objects.
    """
    if filter_value is None:
        return []
    if filter_value is True or filter_value == "all":
        return timelines
    # filter_value is a list of event types — prune each timeline
    from inspect_scout._transcript.timeline import filter_timeline_events

    return [filter_timeline_events(t, list(filter_value)) for t in timelines]


def _matches_filter(
    obj: ChatMessage | Event, filter: MessageFilter | EventFilter
) -> bool:
    if filter is None:
        return False
    if filter == "all":
        return True

    attr = (
        getattr(obj, "role", None)
        if isinstance(obj, ChatMessageBase)
        else getattr(obj, "event", None)
    )
    assert isinstance(attr, str)
    return attr in filter
