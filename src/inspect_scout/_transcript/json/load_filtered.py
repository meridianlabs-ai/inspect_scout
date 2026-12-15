import io
import json
from collections.abc import AsyncIterable
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import IO, Any, Callable, NamedTuple

import ijson
from inspect_ai._util.async_bytes_reader import AsyncBytesReader, adapt_to_reader
from inspect_ai.event import timeline_load
from inspect_ai.event._validate import validate_chat_messages
from inspect_ai.log import EventsData, expand_events
from pydantic import JsonValue

from ..types import (
    EventFilter,
    MessageFilter,
    Transcript,
    TranscriptContent,
    TranscriptInfo,
)
from ..util import filter_transcript, merge_metadata
from .hydrate import hydrate_nested_tool_events
from .pool import prune_pools
from .reducer import (
    ATTACHMENT_PREFIX,
    ATTACHMENT_PREFIX_LEN,
    ATTACHMENT_REF_LEN,
    ATTACHMENTS_PREFIX,
    CALL_POOL_ITEM_PREFIX,
    EVENTS_DATA_CALLS_ITEM_PREFIX,
    EVENTS_DATA_MESSAGES_ITEM_PREFIX,
    EVENTS_ITEM_PREFIX,
    MESSAGE_POOL_ITEM_PREFIX,
    MESSAGES_ITEM_PREFIX,
    METADATA_PREFIX,
    SCORES_PREFIX,
    TARGET_PREFIX,
    TIMELINES_ITEM_PREFIX,
    CoroutineGen,
    ListProcessingConfig,
    ParseState,
    attachments_coroutine,
    call_pool_item_coroutine,
    event_has_pool_refs,
    event_item_coroutine,
    json_event_batches,
    message_item_coroutine,
    message_pool_item_coroutine,
    metadata_coroutine,
    scores_coroutine,
    target_coroutine,
    timeline_item_coroutine,
)

# Section constants for prefix classification. Mirrored (minus timelines,
# which streaming skips) by the `_SECTION_*` block in json/stream_parse.py --
# keep both constant blocks and both classify/dispatch loops (the HOT PATH
# comment below, and the one in stream_parse.py's `stream_parse_to_spool`)
# in sync when either changes.
_SECTION_OTHER = 0
_SECTION_MESSAGES = 1
_SECTION_EVENTS = 2
_SECTION_ATTACHMENTS = 3
_SECTION_METADATA = 4
_SECTION_TIMELINES = 5
_SECTION_TARGET = 6
_SECTION_SCORES = 7
_SECTION_MESSAGE_POOL = 8
_SECTION_CALL_POOL = 9

_MESSAGES_ITEM_PREFIX_LEN = len(MESSAGES_ITEM_PREFIX)
_EVENTS_ITEM_PREFIX_LEN = len(EVENTS_ITEM_PREFIX)
_ATTACHMENTS_PREFIX_LEN = len(ATTACHMENTS_PREFIX)
_METADATA_PREFIX_LEN = len(METADATA_PREFIX)
_TIMELINES_ITEM_PREFIX_LEN = len(TIMELINES_ITEM_PREFIX)
_SCORES_PREFIX_LEN = len(SCORES_PREFIX)
_TARGET_PREFIX_LEN = len(TARGET_PREFIX)
_MESSAGE_POOL_ITEM_PREFIX_LEN = len(MESSAGE_POOL_ITEM_PREFIX)
_CALL_POOL_ITEM_PREFIX_LEN = len(CALL_POOL_ITEM_PREFIX)
_EVENTS_DATA_MESSAGES_ITEM_PREFIX_LEN = len(EVENTS_DATA_MESSAGES_ITEM_PREFIX)
_EVENTS_DATA_CALLS_ITEM_PREFIX_LEN = len(EVENTS_DATA_CALLS_ITEM_PREFIX)
# "target" vs "timelines" — discriminate on 2nd char (derived from constant)
_TARGET_CHAR1 = TARGET_PREFIX[1]
_MIN_SECTION_PREFIX_LEN = min(
    _MESSAGES_ITEM_PREFIX_LEN,
    _EVENTS_ITEM_PREFIX_LEN,
    _ATTACHMENTS_PREFIX_LEN,
    _METADATA_PREFIX_LEN,
    _TIMELINES_ITEM_PREFIX_LEN,
    _SCORES_PREFIX_LEN,
    _TARGET_PREFIX_LEN,
    _MESSAGE_POOL_ITEM_PREFIX_LEN,
    _CALL_POOL_ITEM_PREFIX_LEN,
    _EVENTS_DATA_MESSAGES_ITEM_PREFIX_LEN,
    _EVENTS_DATA_CALLS_ITEM_PREFIX_LEN,
)


@dataclass(slots=True)
class RawTranscript:
    """Temporary structure for transcript data before validation."""

    id: str
    source_type: str | None
    source_id: str | None
    source_uri: str | None
    date: str | None
    task_set: str | None
    task_id: str | None
    task_repeat: int | None
    agent: str | None
    agent_args: dict[str, Any] | None
    model: str | None
    model_options: dict[str, Any] | None
    score: JsonValue
    score_explanation: str | None
    success: bool | None
    message_count: int | None
    total_time: float | None
    total_tokens: int | None
    error: str | None
    limit: str | None
    trust_content: bool | None
    messages_from: list[str] | None
    metadata: dict[str, Any]
    messages: list[dict[str, Any]]
    events: list[dict[str, Any]]
    timelines: list[dict[str, Any]] | None = None
    message_pool: list[dict[str, Any]] = field(default_factory=list)
    call_pool: list[Any] = field(default_factory=list)


class SampleIdentity(NamedTuple):
    """A sample body's own `uuid`, `id` and `epoch` (each None if absent)."""

    uuid: Any
    id: Any
    epoch: Any


async def load_filtered_transcript(
    sample_bytes: IO[bytes] | AsyncIterable[bytes],
    t: TranscriptInfo,
    messages: MessageFilter,
    events: EventFilter,
    *,
    metadata: bool = True,
    on_identity: Callable[[SampleIdentity], None] | None = None,
    on_attachments: Callable[[dict[str, str]], None] | None = None,
    on_pools: Callable[[EventsData], None] | None = None,
    on_early_exit: Callable[[], None] | None = None,
) -> Transcript:
    """Transform and filter JSON sample data into a Transcript.

    Stream-parses and filters messages/events while collecting attachment
    refs, then resolves those refs. Falls back to a non-streaming json5
    parser if streaming fails (e.g. NaN/Inf values).

    Args:
        sample_bytes: Byte stream of JSON sample data
        t: TranscriptInfo representing the transcript to load
        messages: Filter for message roles (None=exclude all, "all"=include all,
            list=include matching)
        events: Filter for event types (None=exclude all, "all"=include all,
            list=include matching)
        metadata: Whether to read the sample's metadata, target and scores from
            the body; when False the summary values already on ``t`` are kept.
        on_identity: Called with the sample body's own ``uuid``, ``id`` and
            ``epoch``, e.g. to check the sample is the one expected.
            Requesting it reads at least as far as the ``uuid`` field.
        on_attachments: When given, attachment references are left in place
            and the attachments read are passed here instead: those the
            references name, or the sample's whole table where it is kept
            (a log with message or call pools, for example, and the json5
            fallback).
        on_pools: When given, model inputs and calls that the sample stores
            as ranges of its message and call pools (``input_refs``,
            ``call_refs``) stay ranges, and the pools are passed here instead
            of being expanded into each event: expanded, they grow with the
            square of the sample. The pools hold only the entries the loaded
            events reference (see ``prune_pools``), and are not passed when
            that is none. The json5 fallback filters events afterwards, so
            there every event of the sample counts as loaded.
        on_early_exit: Test-only callback invoked immediately before the
            early-exit break

    Returns:
        Transcript with filtered messages/events and resolved attachments.
        Unless ``metadata=False``, metadata includes sample_metadata, target,
        and scores from the body. Stored timelines are returned only when
        ``events`` is ``"all"``: they resolve against the loaded events and may
        reference any of them, so a partial event list yields no timelines.
        ``input`` is not unthinned: resolving its refs requires the attachments
        section, which follows events and would defeat the early-exit
        optimization.
    """
    try:
        async with adapt_to_reader(sample_bytes) as reader:
            transcript, attachment_refs = await _parse_and_filter(
                reader,
                t,
                messages,
                events,
                metadata=metadata,
                on_identity=on_identity,
                on_early_exit=on_early_exit,
            )
        if on_attachments is not None:
            on_attachments(attachment_refs)
            return _resolve_attachments(transcript, {}, on_pools)
        return _resolve_attachments(transcript, attachment_refs, on_pools)
    except ijson.JSONError:
        return await _load_with_json5_fallback(
            sample_bytes,
            t,
            messages,
            events,
            metadata=metadata,
            on_identity=on_identity,
            on_attachments=on_attachments,
            on_pools=on_pools,
        )


async def _load_with_json5_fallback(
    sample_bytes: IO[bytes] | AsyncIterable[bytes],
    t: TranscriptInfo,
    messages: MessageFilter,
    events: EventFilter,
    *,
    metadata: bool = True,
    on_identity: Callable[[SampleIdentity], None] | None = None,
    on_attachments: Callable[[dict[str, str]], None] | None = None,
    on_pools: Callable[[EventsData], None] | None = None,
) -> Transcript:
    """Fallback parser using json5 for JSON5 features (NaN, Inf, etc.)."""
    if hasattr(sample_bytes, "__aiter__"):
        io_source: IO[bytes] = io.BytesIO()
        async for chunk in sample_bytes:
            io_source.write(chunk)
    else:
        io_source = sample_bytes
    io_source.seek(0)
    data = json.load(io.TextIOWrapper(io_source, encoding="utf-8"))
    if on_identity is not None:
        on_identity(SampleIdentity(data.get("uuid"), data.get("id"), data.get("epoch")))
    attachments = data.get("attachments", {})
    if on_attachments is not None:
        on_attachments(attachments)
        attachments = {}
    message_pool, call_pool = _pools_from_dict(data)
    keep_timelines = events == "all"

    return filter_transcript(
        _resolve_attachments(
            RawTranscript(
                id=t.transcript_id,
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
                metadata=_merge_unthinned_from_dict(t.metadata, data)
                if metadata
                else t.metadata,
                messages=data.get("messages", []),
                events=data.get("events", []),
                timelines=data.get("timelines") if keep_timelines else None,
                message_pool=message_pool,
                call_pool=call_pool,
            ),
            attachments,
            on_pools,
        ),
        TranscriptContent(messages, events, timeline="all" if keep_timelines else None),
    )


def _merge_unthinned(base: dict[str, Any], state: ParseState) -> dict[str, Any]:
    """Merge unthinned fields from stream parse into transcript metadata."""
    overrides: dict[str, Any] = {}
    if state.metadata:
        overrides["sample_metadata"] = state.metadata
    if state.target is not None:
        overrides["target"] = state.target
    if state.scores:
        overrides["scores"] = state.scores
    return merge_metadata(base, overrides)


def _pools_from_dict(data: dict[str, Any]) -> tuple[list[Any], list[Any]]:
    """Message and call pools from a fully-parsed sample dict.

    Accepts either pool shape (see reducer.py); empty if neither present.
    """
    events_data = data.get("events_data")
    if isinstance(events_data, dict):
        message_pool = events_data.get("messages") or []
        call_pool = events_data.get("calls") or []
    else:
        message_pool = data.get("message_pool") or []
        call_pool = data.get("call_pool") or []
    return message_pool, call_pool


def _merge_unthinned_from_dict(
    base: dict[str, Any], data: dict[str, Any]
) -> dict[str, Any]:
    """Merge unthinned fields from fully-parsed dict into transcript metadata."""
    overrides: dict[str, Any] = {}
    if data.get("metadata"):
        overrides["sample_metadata"] = data["metadata"]
    if "target" in data:
        overrides["target"] = data["target"]
    if data.get("scores"):
        overrides["scores"] = data["scores"]
    return merge_metadata(base, overrides)


async def _parse_and_filter(
    sample_json: AsyncBytesReader,
    t: TranscriptInfo,
    messages_filter: MessageFilter,
    events_filter: EventFilter,
    *,
    metadata: bool = True,
    on_identity: Callable[[SampleIdentity], None] | None = None,
    on_early_exit: Callable[[], None] | None = None,
) -> tuple[RawTranscript, dict[str, str]]:
    """Single-pass stream parse, filter, and collect attachment references.

    Returns:
        Tuple of (partial transcript, attachment references dict)
    """
    messages_config = (
        ListProcessingConfig(
            array_item_prefix="messages.item",
            filter_field="role",
            filter_list=messages_filter,
        )
        if messages_filter is not None
        else None
    )

    events_config = (
        ListProcessingConfig(
            array_item_prefix="events.item",
            filter_field="event",
            filter_list=events_filter,
        )
        if events_filter is not None
        else None
    )

    state = ParseState()

    messages_coro = (
        message_item_coroutine(state, messages_config) if messages_config else None
    )
    events_coro = event_item_coroutine(state, events_config) if events_config else None
    timelines_coro = timeline_item_coroutine(state) if events_filter == "all" else None
    attachments_coro = attachments_coroutine(state, events_coro is not None)
    # With `metadata=False` nothing is overlaid, so `_merge_unthinned` hands
    # back `t.metadata` itself -- the index's LazyJSONDict, uncopied.
    metadata_coro = metadata_coroutine(state) if metadata else None
    target_coro: CoroutineGen | None = target_coroutine(state) if metadata else None
    scores_coro: CoroutineGen | None = scores_coroutine(state) if metadata else None
    # One coroutine per pool prefix (see reducer.py for the two shapes);
    # both target the same state field, so only the matching one activates.
    message_pool_coros = (
        [
            message_pool_item_coroutine(state, MESSAGE_POOL_ITEM_PREFIX),
            message_pool_item_coroutine(state, EVENTS_DATA_MESSAGES_ITEM_PREFIX),
        ]
        if events_coro
        else []
    )
    call_pool_coros = (
        [
            call_pool_item_coroutine(state, CALL_POOL_ITEM_PREFIX),
            call_pool_item_coroutine(state, EVENTS_DATA_CALLS_ITEM_PREFIX),
        ]
        if events_coro
        else []
    )

    pending_fields = {"target", "scores", "metadata"}
    if messages_filter is not None:
        pending_fields.add("messages")
    if on_identity is not None:
        # `uuid` follows events (and a body may order `id` and `epoch` that
        # way too), so wanting them rules out the early exit.
        pending_fields.update(("uuid", "id", "epoch"))

    last_prefix = ""
    current_section = _SECTION_OTHER

    early_exit = False
    async with aclosing(json_event_batches(sample_json, ijson)) as batches:
        async for batch in batches:
            for prefix, event, value in batch:
                if prefix == "" and event == "map_key":
                    pending_fields.discard(value)

                # Earlier top-level fields are complete when the events array starts.
                if (
                    events_coro is None
                    and prefix == "events"
                    and event == "start_array"
                    and not state.attachment_refs
                    and not pending_fields
                ):
                    if on_early_exit is not None:
                        on_early_exit()
                    early_exit = True
                    break

                # HOT PATH: this classification runs 56M+ times per large parse. Avoid
                # string slicing, startswith, or any allocation in common paths.
                # Profile before changing. Mirrored in json/stream_parse.py's
                # `stream_parse_to_spool` (minus the _SECTION_TIMELINES branch, which
                # streaming skips -- see its own comment). A change to this decision
                # tree needs the same change there.
                if prefix != last_prefix:
                    last_prefix = prefix
                    p_len = len(prefix)
                    if p_len == 0 or prefix[0] not in ("m", "e", "a", "t", "s", "c"):
                        current_section = _SECTION_OTHER
                        # Top-level scalars: each one's only value event is the one
                        # that changes the prefix to it.
                        if p_len == 4 and prefix == "uuid":
                            state.uuid = value
                        elif p_len == 2 and prefix == "id":
                            state.sample_id = value
                    elif p_len < _MIN_SECTION_PREFIX_LEN:
                        # Short prefixes: "events" (6), "scores" (6), "target" (6)
                        if prefix == "scores":
                            current_section = _SECTION_SCORES
                        elif prefix == "target":
                            current_section = _SECTION_TARGET
                        elif prefix == "events":
                            # The section's own start_array, which fires even for an
                            # empty array -- unlike "events.item".
                            state.events_seen = True
                            current_section = _SECTION_OTHER
                        else:
                            if prefix == "epoch":
                                state.epoch = value
                            current_section = _SECTION_OTHER
                    elif prefix[0] == "m":
                        # "messages" vs "metadata": both start "me", discriminate on 3rd char.
                        if (
                            p_len >= _MESSAGES_ITEM_PREFIX_LEN
                            and prefix[2] == "s"
                            and prefix[:_MESSAGES_ITEM_PREFIX_LEN]
                            == MESSAGES_ITEM_PREFIX
                        ):
                            current_section = _SECTION_MESSAGES
                        elif prefix[2] == "t" and (
                            prefix == "metadata" or prefix.startswith(METADATA_PREFIX)
                        ):
                            current_section = _SECTION_METADATA
                        elif (
                            p_len >= _MESSAGE_POOL_ITEM_PREFIX_LEN
                            and prefix[:_MESSAGE_POOL_ITEM_PREFIX_LEN]
                            == MESSAGE_POOL_ITEM_PREFIX
                        ):
                            current_section = _SECTION_MESSAGE_POOL
                        else:
                            current_section = _SECTION_OTHER
                    elif prefix[0] == "e":
                        # events array, or an events_data.* pool sub-array.
                        if (
                            p_len >= _EVENTS_ITEM_PREFIX_LEN
                            and prefix[:_EVENTS_ITEM_PREFIX_LEN] == EVENTS_ITEM_PREFIX
                        ):
                            current_section = _SECTION_EVENTS
                        elif (
                            p_len >= _EVENTS_DATA_MESSAGES_ITEM_PREFIX_LEN
                            and prefix[:_EVENTS_DATA_MESSAGES_ITEM_PREFIX_LEN]
                            == EVENTS_DATA_MESSAGES_ITEM_PREFIX
                        ):
                            current_section = _SECTION_MESSAGE_POOL
                        elif (
                            p_len >= _EVENTS_DATA_CALLS_ITEM_PREFIX_LEN
                            and prefix[:_EVENTS_DATA_CALLS_ITEM_PREFIX_LEN]
                            == EVENTS_DATA_CALLS_ITEM_PREFIX
                        ):
                            current_section = _SECTION_CALL_POOL
                        else:
                            current_section = _SECTION_OTHER
                    elif (
                        prefix[0] == "a"
                        and p_len >= _ATTACHMENTS_PREFIX_LEN
                        and prefix[:_ATTACHMENTS_PREFIX_LEN] == ATTACHMENTS_PREFIX
                    ):
                        current_section = _SECTION_ATTACHMENTS
                    elif (
                        prefix[0] == "c"
                        and p_len >= _CALL_POOL_ITEM_PREFIX_LEN
                        and prefix[:_CALL_POOL_ITEM_PREFIX_LEN] == CALL_POOL_ITEM_PREFIX
                    ):
                        current_section = _SECTION_CALL_POOL
                    elif prefix[0] == "t":
                        if prefix[1] == _TARGET_CHAR1:
                            current_section = _SECTION_TARGET
                        elif (
                            p_len >= _TIMELINES_ITEM_PREFIX_LEN
                            and prefix[:_TIMELINES_ITEM_PREFIX_LEN]
                            == TIMELINES_ITEM_PREFIX
                        ):
                            current_section = _SECTION_TIMELINES
                        else:
                            current_section = _SECTION_OTHER
                    elif (
                        prefix[0] == "s"
                        and prefix[:_SCORES_PREFIX_LEN] == SCORES_PREFIX
                    ):
                        current_section = _SECTION_SCORES
                    else:
                        current_section = _SECTION_OTHER

                if current_section == _SECTION_MESSAGES and messages_coro:
                    messages_coro.send((prefix, event, value))
                elif current_section == _SECTION_EVENTS and events_coro:
                    events_coro.send((prefix, event, value))
                elif current_section == _SECTION_ATTACHMENTS:
                    attachments_coro.send((prefix, event, value))
                elif current_section == _SECTION_METADATA and metadata_coro:
                    metadata_coro.send((prefix, event, value))
                elif current_section == _SECTION_TARGET and target_coro is not None:
                    try:
                        target_coro.send((prefix, event, value))
                    except StopIteration:
                        target_coro = None
                elif current_section == _SECTION_TIMELINES and timelines_coro:
                    timelines_coro.send((prefix, event, value))
                elif current_section == _SECTION_SCORES and scores_coro:
                    scores_coro.send((prefix, event, value))
                elif current_section == _SECTION_MESSAGE_POOL and message_pool_coros:
                    for coro in message_pool_coros:
                        coro.send((prefix, event, value))
                elif current_section == _SECTION_CALL_POOL and call_pool_coros:
                    for coro in call_pool_coros:
                        coro.send((prefix, event, value))
            if early_exit:
                break

    if on_identity is not None:
        on_identity(SampleIdentity(state.uuid, state.sample_id, state.epoch))
    return (
        RawTranscript(
            id=t.transcript_id,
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
            metadata=_merge_unthinned(t.metadata, state),
            messages=state.messages,
            events=state.events,
            timelines=state.timelines if state.timelines else None,
            message_pool=state.message_pool,
            call_pool=state.call_pool,
        ),
        state.attachments,
    )


def _resolve_attachments(
    transcript: RawTranscript,
    attachments: dict[str, str],
    on_pools: Callable[[EventsData], None] | None = None,
) -> Transcript:
    """
    Phase 2: Replace attachment references with actual values.

    Args:
        transcript: Transcript with attachment references
        attachments: Dict mapping attachment IDs to their values
        on_pools: Passed the message and call pools in place of expanding
            the events' refs into them (see `load_filtered_transcript`)

    Returns:
        Transcript with resolved attachment references
    """

    def resolve_string(text: str) -> str:
        """Resolve a string that is itself an attachment reference.

        A ref is never a substring: `create_attachment` replaces the whole
        field, and inspect_ai reads refs back with `startswith`. Substituting
        one found mid-string would rewrite author-written text.
        """
        if len(text) != ATTACHMENT_REF_LEN or not text.startswith(ATTACHMENT_PREFIX):
            return text
        return attachments.get(text[ATTACHMENT_PREFIX_LEN:], text)

    # Resolve references in messages (already raw dicts, no need to model_dump)
    resolved_messages = []
    for message_dict in transcript.messages:
        resolved_dict = _resolve_dict_attachments(message_dict, resolve_string)
        resolved_messages.append(resolved_dict)

    # Resolve references in events (already raw dicts, no need to model_dump).
    # `_resolve_dict_attachments` walks nested dicts too, so by the time a
    # nested event is hydrated its refs are already resolved: identity resolve.
    resolved_events = []
    for event_dict in transcript.events:
        resolved_dict = _resolve_dict_attachments(event_dict, resolve_string)
        hydrate_nested_tool_events(resolved_dict, lambda d: d)
        resolved_events.append(resolved_dict)

    # Create new transcript with resolved data
    # Use model_validate to validate messages/events into proper types,
    # but pass metadata separately via __pydantic_private__ to preserve LazyJSONDict
    transcript_data: dict[str, Any] = {
        "transcript_id": transcript.id,
        "source_type": transcript.source_type,
        "source_id": transcript.source_id,
        "source_uri": transcript.source_uri,
        "date": transcript.date,
        "task_set": transcript.task_set,
        "task_id": transcript.task_id,
        "task_repeat": transcript.task_repeat,
        "agent": transcript.agent,
        "agent_args": transcript.agent_args,
        "model": transcript.model,
        "model_options": transcript.model_options,
        "score": transcript.score,
        "score_explanation": transcript.score_explanation,
        "success": transcript.success,
        "message_count": transcript.message_count,
        "total_time": transcript.total_time,
        "total_tokens": transcript.total_tokens,
        "error": transcript.error,
        "limit": transcript.limit,
        "trust_content": transcript.trust_content,
        "messages_from": transcript.messages_from,
        "metadata": {},  # Placeholder to avoid validation
        "messages": resolved_messages,
        "events": resolved_events,
    }

    validated = Transcript.model_validate(transcript_data)

    # Expand pool refs only after validation, against pool entries validated
    # once: every event then shares the same message objects. Expanding the
    # raw dicts first would validate (and attachment-walk) one copy per ref,
    # which is quadratic in conversation length. Pools are skipped when no
    # retained event references them (e.g. an events filter without "model").
    # With `on_pools` the refs stay in the events: the pools, pruned to what
    # they select and validated the same way, go to the caller.
    if (transcript.message_pool or transcript.call_pool) and any(
        event_has_pool_refs(event) for event in transcript.events
    ):
        message_pool, call_pool = transcript.message_pool, transcript.call_pool
        if on_pools is not None:
            pruned = prune_pools(validated.events, message_pool, call_pool)
            validated.events = pruned.events
            message_pool, call_pool = pruned.message_pool, pruned.call_pool
        pools = EventsData(
            messages=validate_chat_messages(
                [
                    _resolve_dict_attachments(message, resolve_string)
                    for message in message_pool
                ]
            ),
            calls=[
                _resolve_dict_attachments(call, resolve_string) for call in call_pool
            ],
        )
        if on_pools is None:
            validated.events = expand_events(validated.events, pools)
        elif pools["messages"] or pools["calls"]:
            on_pools(pools)

    # Resolve timelines with event UUID context (events must be validated first)
    if transcript.timelines:
        resolved_timelines = [
            timeline_load(tl_dict, validated.events) for tl_dict in transcript.timelines
        ]
        validated.timelines = resolved_timelines

    # Directly assign metadata to preserve LazyJSONDict
    validated.metadata = transcript.metadata
    return validated


def _resolve_dict_attachments(obj: Any, resolve_func: Callable[[str], str]) -> Any:
    if isinstance(obj, str):
        return resolve_func(obj)
    if isinstance(obj, dict):
        return {k: _resolve_dict_attachments(v, resolve_func) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_dict_attachments(item, resolve_func) for item in obj]

    return obj
