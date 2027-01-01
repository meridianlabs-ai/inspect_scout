"""Claude Code's own IDs for imported messages and model events."""

import json
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator, Sequence
from logging import getLogger
from typing import NamedTuple

import mmh3
from inspect_ai.event import (
    Event,
    ModelEvent,
    SpanBeginEvent,
    SpanEndEvent,
    ToolEvent,
)
from inspect_ai.model import (
    ChatMessage,
    ChatMessageTool,
    ChatMessageUser,
    stable_message_ids,
)
from inspect_swe._claude_code._events.extraction import extract_user_message
from inspect_swe._claude_code._events.models import (
    AssistantEvent,
    BaseEvent,
    UserEvent,
)

from inspect_scout._transcript.messages import (
    tool_event_has_result,
    tool_event_message,
)

from .._message_ids import edit_id

logger = getLogger(__name__)


class UnpairedModelEventsError(RuntimeError):
    """A session's model events can't be paired with its assistant lines."""


def apply_source_ids(
    conversation: Sequence[BaseEvent], events: Sequence[Event]
) -> None:
    """Give one conversation's model events and messages their Claude Code IDs.

    - A model event's `uuid` is the `uuid` of its assistant line (the last
      line of the response, which is the one later lines' `parentUuid` names).
    - An assistant message keeps the Anthropic `message.id` it was built with,
      or takes its line's `uuid` if it has none. Fragments of one response
      split apart by other lines become separate replies that share the
      `message.id` until `apply_edit_ids` runs over the whole transcript.
    - The messages a user line adds (its text, then its tool results) take the
      line's `uuid`, with `-1`, `-2`, ... added after the first. One that
      matches no line takes its call's `uuid` plus its position.
    - A tool event's `message_id` is the ID of the message with its result.
      It stays `None` for a call the session has no result for.

    Events from nested agents are left alone; they get their IDs when their
    own conversation is loaded.

    Args:
        conversation: The conversation's parsed Claude Code lines, as they
            were converted (assistant fragments already merged).
        events: The events converted from them.

    Raises:
        UnpairedModelEventsError: If the conversion didn't make one model
            event per assistant line, so events can't be paired with their
            lines. Nothing has been changed when it is raised.
    """
    calls = [
        (index, line)
        for index, line in enumerate(conversation)
        if isinstance(line, AssistantEvent)
    ]
    model_events = _own_model_events(events)
    if len(calls) != len(model_events):
        # inspect_swe's converter makes exactly one model event per (merged)
        # assistant line; pairing by position depends on it.
        raise UnpairedModelEventsError(
            f"Claude Code session {_session_id(conversation)}: conversion made "
            f"{len(model_events)} model events from {len(calls)} assistant "
            "lines, so model events can't be matched to their lines."
        )
    pairs = list(zip(model_events, calls, strict=True))

    sources = _line_messages(conversation)
    starts = [source.line for source in sources]
    seen: set[int] = set()
    for event, (line_index, line) in pairs:
        event.uuid = line.uuid
        if event.output.choices:
            event.output.message.id = line.message.id or line.uuid
        _apply_input_ids(event, sources, bisect_left(starts, line_index) - 1, seen)
        seen.update(id(message) for message in event.input)
        if event.output.choices:
            seen.add(id(event.output.message))
    _apply_tool_event_ids(
        events, {id(event): index for event, (index, _) in pairs}, sources
    )


HashIds = Callable[[Sequence[ChatMessage] | ModelEvent], None]


def apply_source_ids_or_hash_ids(
    conversation: Sequence[BaseEvent], events: Sequence[Event]
) -> HashIds | None:
    """`apply_source_ids`, or content-hash IDs if the events can't be paired.

    A conversation whose model events can't be paired with its lines gets
    inspect_ai's `stable_message_ids()` on its own model events (not nested
    agents', which are labelled when they load), and a warning naming the
    session, so the rest of an import keeps source IDs.

    Args:
        conversation: As for `apply_source_ids`.
        events: As for `apply_source_ids`.

    Returns:
        `None` if source IDs were applied. Otherwise the function that gave
        the hash IDs, for messages taken from these events.
    """
    try:
        apply_source_ids(conversation, events)
        return None
    except UnpairedModelEventsError as ex:
        logger.warning("%s Its messages get content-hash IDs instead.", ex)
        hash_ids = stable_message_ids()
        for event in _own_model_events(events):
            hash_ids(event)
        # A model input's copy can differ from the event: Claude Code sends only
        # the start of a large result.
        sent = {
            message.tool_call_id: message.id
            for event in _own_model_events(events)
            for message in event.input
            if isinstance(message, ChatMessageTool)
        }
        for tool_event in _own_tool_events(events):
            if tool_event.id in sent:
                tool_event.message_id = sent[tool_event.id]
            elif tool_event_has_result(tool_event):
                result = tool_event_message(tool_event)
                hash_ids([result])
                tool_event.message_id = result.id
        return hash_ids


def _session_id(conversation: Sequence[BaseEvent]) -> str | None:
    return conversation[0].sessionId if conversation else None


def apply_edit_ids(events: Sequence[Event]) -> None:
    """Give replies that share an ID but differ in content their own IDs.

    Runs once over a finished transcript's events (nested agents' and merged
    sessions' included), after `apply_source_ids` has labelled each
    conversation, so every real ID is known before any edit ID is chosen.
    In event order, the first content under an ID keeps it; each other
    content takes `edit_id(ID, content)`, plus a `.1`, `.2`, ... suffix if
    that equals another ID in the transcript. Every copy of an edit (a
    resumed session repeating earlier lines) takes the same ID. Running it
    again changes nothing.

    Args:
        events: All of the transcript's events.
    """
    model_events = [event for event in events if isinstance(event, ModelEvent)]
    taken = {
        message.id
        for event in model_events
        for message in [*event.input, *_replies(event)]
        if message.id is not None
    }
    first: dict[str, str] = {}
    edits: dict[tuple[str, str], str] = {}
    for event in model_events:
        for reply in _replies(event):
            if reply.id is None:
                continue
            content = _content_key(reply)
            if first.setdefault(reply.id, content) == content:
                continue
            reply_id = edits.get((reply.id, content))
            if reply_id is None:
                candidate = edit_id(reply.id, content)
                reply_id, suffix = candidate, 1
                while reply_id in taken:
                    reply_id, suffix = f"{candidate}.{suffix}", suffix + 1
                taken.add(reply_id)
                first[reply_id] = content
                edits[(reply.id, content)] = reply_id
            reply.id = reply_id


def _replies(event: ModelEvent) -> list[ChatMessage]:
    return [event.output.message] if event.output.choices else []


class _LineMessage(NamedTuple):
    """A message a user line adds to the conversation."""

    line: int
    key: str
    id: str


def _line_messages(conversation: Sequence[BaseEvent]) -> list[_LineMessage]:
    """The messages user lines add, in the order the converter adds them."""
    messages: list[_LineMessage] = []
    for index, line in enumerate(conversation):
        if not isinstance(line, UserEvent):
            continue
        keys: list[str] = []
        user = extract_user_message(line)
        if user is not None:
            keys.append(_user_key(user))
        content = line.message.content
        if isinstance(content, list):
            keys.extend(
                _tool_key(str(block.get("tool_use_id", "")))
                for block in content
                if isinstance(block, dict) and block.get("type") == "tool_result"
            )
        messages.extend(
            _LineMessage(index, key, f"{line.uuid}-{k}" if k else line.uuid)
            for k, key in enumerate(keys)
        )
    return messages


def _apply_input_ids(
    event: ModelEvent, sources: list[_LineMessage], last: int, seen: set[int]
) -> None:
    """Match the messages new in a call's input to the lines before the call.

    The input grows by appending (or restarts after a compaction), so its new
    messages are a suffix, and each matches the nearest earlier line message
    with the same key. Matching from the end keeps repeated keys (the same
    text sent twice, a reused tool call ID) in order, and skips lines whose
    messages were dropped before any call.
    """
    position = len(event.input)
    for message in reversed(event.input):
        if id(message) in seen:
            break
        position -= 1
        key = _message_key(message)
        if key is None:
            continue
        match = next((s for s in range(last, -1, -1) if sources[s].key == key), None)
        if match is not None:
            message.id = sources[match].id
            last = match - 1
        else:
            message.id = f"{event.uuid}-{position}"


def _apply_tool_event_ids(
    events: Sequence[Event], call_lines: dict[int, int], sources: list[_LineMessage]
) -> None:
    """Match each tool event to the line message with its result.

    The converter makes a tool event when it reads the result's line, so that
    line is the first with the call's ID after the line of the last model event
    before the tool event.

    Args:
        events: The conversation's events.
        call_lines: Line index of each of its model events, by `id()`.
        sources: The messages its user lines add.
    """
    own = {id(event) for event in _own_tool_events(events)}
    lines = [source.line for source in sources]
    start = 0
    for event in events:
        if id(event) in call_lines:
            start = bisect_right(lines, call_lines[id(event)])
        elif isinstance(event, ToolEvent) and id(event) in own:
            key = _tool_key(event.id)
            later = (sources[i] for i in range(start, len(sources)))
            event.message_id = next((s.id for s in later if s.key == key), None)


def _message_key(message: ChatMessage) -> str | None:
    if isinstance(message, ChatMessageTool):
        return _tool_key(str(message.tool_call_id))
    if isinstance(message, ChatMessageUser):
        return _user_key(message)
    return None


def _tool_key(tool_call_id: str) -> str:
    return f"tool:{tool_call_id}"


def _user_key(message: ChatMessageUser) -> str:
    return "user:" + _content_key(message)


def _content_key(message: ChatMessage) -> str:
    data = message.model_dump(
        mode="json", exclude={"id", "metadata"}, exclude_none=True
    )
    return mmh3.hash_bytes(json.dumps(data, sort_keys=True).encode()).hex()


def _own_model_events(events: Sequence[Event]) -> list[ModelEvent]:
    """Model events outside the spans of nested tools and agents."""
    return [
        event
        for event, depth in _with_depth(events)
        if depth == 0 and isinstance(event, ModelEvent)
    ]


def _own_tool_events(events: Sequence[Event]) -> list[ToolEvent]:
    """Tool events of the conversation's own calls, each in its call's span."""
    return [
        event
        for event, depth in _with_depth(events)
        if depth == 1 and isinstance(event, ToolEvent)
    ]


def _with_depth(events: Sequence[Event]) -> Iterator[tuple[Event, int]]:
    """Each event with the number of spans it is in."""
    depth = 0
    for event in events:
        if isinstance(event, SpanBeginEvent):
            depth += 1
        elif isinstance(event, SpanEndEvent):
            depth -= 1
        yield event, depth
