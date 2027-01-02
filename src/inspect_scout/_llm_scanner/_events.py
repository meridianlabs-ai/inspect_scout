"""Transcript events shown to the ``llm_scanner`` judge as ``[E#]`` entries."""

from collections import defaultdict
from typing import AsyncIterator, Collection, Iterable, Literal, get_args

from inspect_ai.event import (
    Event,
    ModelEvent,
    Timeline,
    ToolEvent,
    timeline_filter,
)
from inspect_ai.model import ChatMessage

from .._grep_scanner._event import event_as_str
from .._scanner.extract import EventEntry
from .._scanner.util import _event_id
from .._transcript.messages import span_messages
from .._transcript.timeline import _walk_spans

ShownEvent = Literal[
    "approval",
    "error",
    "info",
    "logger",
    "sample_limit",
    "score",
    "score_edit",
    "sentinel",
]
"""Event types ``llm_scanner(events=...)`` can show."""


def shown_events(
    events: Literal["all"] | list[ShownEvent] | None,
) -> list[ShownEvent]:
    """The event types to show.

    Raises:
        ValueError: If ``events`` has a name that cannot be shown.
    """
    if events == "all":
        return list(get_args(ShownEvent))
    names = list(events or [])
    unknown = sorted(set(names) - set(get_args(ShownEvent)))
    if unknown:
        raise ValueError(
            f"llm_scanner cannot show the events {unknown}. "
            f"It can show: {', '.join(get_args(ShownEvent))}."
        )
    return names


def timeline_thread(
    timeline: Timeline,
    *,
    compaction: Literal["all", "last"] | int,
    depth: int | None,
    include_utility: bool,
) -> list[ChatMessage]:
    """The messages a timeline scan reads, one agent's after another's."""
    agents = timeline_filter(timeline, lambda s: s.span_type != "scorers")
    return [
        message
        for span in _walk_spans(
            agents.root, depth=depth, include_utility=include_utility
        )
        for message in span_messages(span, compaction=compaction)
    ]


class EventPlacer:
    """Places each shown event after the message that preceded it.

    A model or tool event moves the position to the message it produced, if
    that message is in the thread. An event recorded before the first such
    message goes ahead of the thread. One recorded after a model call whose
    message is not in the thread (a sub-agent's, or a last turn the agent
    rewrote) stays where it is if a later message is in the thread, and
    otherwise goes to the end.
    """

    def __init__(
        self, message_ids: Iterable[str | None], shown: Collection[str]
    ) -> None:
        self._positions = {
            message_id: position
            for position, message_id in enumerate(message_ids)
            if message_id is not None
        }
        self._shown = shown
        self._position = -1
        self._entries: defaultdict[int, list[EventEntry]] = defaultdict(list)
        self._off_thread = False
        self._off_thread_entries: list[EventEntry] = []

    def add(self, event: Event) -> None:
        """Take the next event of the transcript, in recorded order."""
        if isinstance(event, ModelEvent):
            choices = event.output.choices
            if not self._move_to(choices[0].message.id if choices else None):
                self._off_thread = True
        elif isinstance(event, ToolEvent):
            self._move_to(event.message_id)
        elif event.event in self._shown:
            text = event_as_str(event)
            if text:
                entry = EventEntry(id=_event_id(event), content=text)
                if self._off_thread:
                    self._off_thread_entries.append(entry)
                else:
                    self._entries[self._position].append(entry)

    def _move_to(self, message_id: str | None) -> bool:
        position = None if message_id is None else self._positions.get(message_id)
        if position is None:
            return False
        self._entries[self._position].extend(self._off_thread_entries)
        self._off_thread_entries = []
        self._off_thread = False
        # Never back, so that entries stay in recorded order.
        self._position = max(self._position, position)
        return True

    def placed(self, messages: Iterable[ChatMessage]) -> list[ChatMessage]:
        """``messages`` with the entries placed among them."""
        result: list[ChatMessage] = list(self._entries.get(-1, []))
        for position, message in enumerate(messages):
            result.append(message)
            result.extend(self._entries.get(position, []))
        return result + self._off_thread_entries

    async def placed_stream(
        self, messages: AsyncIterator[ChatMessage]
    ) -> AsyncIterator[ChatMessage]:
        """``placed()`` for a stream of messages."""
        for entry in self._entries.get(-1, []):
            yield entry
        position = 0
        async for message in messages:
            yield message
            for entry in self._entries.get(position, []):
                yield entry
            position += 1
        for entry in self._off_thread_entries:
            yield entry
