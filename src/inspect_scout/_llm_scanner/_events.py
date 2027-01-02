"""Transcript events shown to the ``llm_scanner`` judge as ``[E#]`` entries."""

from bisect import bisect, insort
from collections import defaultdict
from typing import AsyncIterator, Collection, Iterable, Literal, Sequence, get_args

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
from .._scanner.filter import _reject_bare_string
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
    _reject_bare_string(events, "events")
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
        self, message_ids: Sequence[str | None], shown: Collection[str]
    ) -> None:
        self._positions = {
            message_id: position
            for position, message_id in enumerate(message_ids)
            if message_id is not None
        }
        self._last = len(message_ids) - 1
        self._shown = shown
        self._position = -1
        self._turns: list[int] = []
        self._entries: defaultdict[int, list[EventEntry]] = defaultdict(list)
        self._off_thread = False
        self._off_thread_entries: list[EventEntry] = []

    def add(self, event: Event) -> None:
        """Take the next event of the transcript, in recorded order."""
        if isinstance(event, ModelEvent):
            choices = event.output.choices
            position = self._find(choices[0].message.id if choices else None)
            self._off_thread = position is None
            if position is not None:
                insort(self._turns, position)
                self._move_to(position)
        elif isinstance(event, ToolEvent):
            position = self._find(event.message_id)
            if position is not None:
                # The results of one turn's parallel calls can be recorded in
                # another order than they stand in the thread.
                same_turn = bisect(self._turns, position) == bisect(
                    self._turns, self._position
                )
                self._move_to(max(self._position, position) if same_turn else position)
        elif event.event in self._shown:
            text = event_as_str(event)
            if text:
                entry = EventEntry(id=_event_id(event), content=text)
                if self._off_thread:
                    self._off_thread_entries.append(entry)
                else:
                    self._entries[self._position].append(entry)

    def _find(self, message_id: str | None) -> int | None:
        return None if message_id is None else self._positions.get(message_id)

    def _move_to(self, position: int) -> None:
        self._entries[self._position] += self._off_thread_entries
        self._off_thread_entries = []
        self._off_thread = False
        self._position = position

    def after(self, position: int) -> list[EventEntry]:
        """The entries after the message at ``position``, or ahead of all for -1."""
        entries = self._entries.get(position, [])
        return entries + self._off_thread_entries if position == self._last else entries

    async def placed(
        self, messages: AsyncIterator[ChatMessage]
    ) -> AsyncIterator[ChatMessage]:
        """``messages`` with the entries placed among them."""
        for entry in self.after(-1):
            yield entry
        position = 0
        async for message in messages:
            yield message
            for entry in self.after(position):
                yield entry
            position += 1


def place_events(
    thread: Sequence[ChatMessage], events: Iterable[Event], shown: Collection[str]
) -> list[ChatMessage]:
    """``thread`` with the shown ``events`` placed in it as entries."""
    placer = EventPlacer([m.id for m in thread], shown)
    for event in events:
        placer.add(event)
    result: list[ChatMessage] = [*placer.after(-1)]
    for position, message in enumerate(thread):
        result += [message, *placer.after(position)]
    return result
