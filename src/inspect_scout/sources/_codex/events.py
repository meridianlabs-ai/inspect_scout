"""Codex rollout event conversion — scout-specific child-thread loading.

Most conversion logic lives in inspect_swe._codex_cli._events.
This module injects a file-based child-thread loader (spawned agents
and reviewing threads live in their own rollout files, located by thread
id).
"""

from collections import defaultdict, deque
from collections.abc import AsyncIterator, Sequence
from logging import getLogger
from pathlib import Path

from inspect_ai.event import Event, ToolEvent
from inspect_swe._codex_cli._events import (
    RolloutEvent,
    SessionMetaEvent,
    parse_rollout_events,
    parse_session_meta,
)
from inspect_swe._codex_cli._events import (
    process_rollout_events as _swe_process_rollout_events,
)
from inspect_swe._codex_cli._events.rollout_models import (
    ResponseCustomToolCall,
    ResponseCustomToolCallOutput,
    ResponseFunctionCall,
    ResponseFunctionCallOutput,
    ResponseLocalShellCall,
    TurnAbortedEvent,
)

from .client import (
    RolloutFinder,
    peek_first_line,
    read_rollout_lines,
    rollout_thread_id,
)

logger = getLogger(__name__)


def own_session_meta(rollout_file: Path) -> SessionMetaEvent | None:
    """The ``session_meta`` a rollout starts with, if it is the file's own.

    A sub-agent's file goes on with a copy of its parent's history,
    ``session_meta`` included. A file that lost its first line starts with
    its parent's, and would be read as the parent's thread.
    """
    first_line = peek_first_line(rollout_file)
    meta = parse_session_meta(first_line) if first_line is not None else None
    named = rollout_thread_id(rollout_file)
    if meta is None or (named is not None and meta.thread_id != named):
        return None
    return meta


def _result_message_ids(events: Sequence[RolloutEvent]) -> dict[str, deque[str]]:
    """The IDs of the messages with each call ID's results, in order.

    These are the IDs the converter gives those messages: the output item's own,
    or the thread's plus the item's position. Codex answers the calls an
    interrupt left open itself. An output of a call that has one already (a code
    mode script can add some) is not the result its tool event has.
    """
    meta = next((e for e in events if isinstance(e, SessionMetaEvent)), None)
    thread_id = (meta.thread_id if meta else None) or "rollout"
    own_start = meta.subagent_history_start_ordinal if meta else None
    message_ids: dict[str, deque[str]] = defaultdict(deque)
    pending: dict[str, None] = {}
    for index, event in enumerate(events):
        if own_start is not None:
            # The parent's history, which a sub-agent's rollout starts with.
            if event.ordinal is None or event.ordinal < own_start:
                continue
            own_start = None
        if isinstance(event, (ResponseFunctionCall, ResponseCustomToolCall)):
            pending[event.call_id] = None
        elif isinstance(event, ResponseLocalShellCall):
            pending[event.call_id or event.id or ""] = None
        elif isinstance(
            event, (ResponseFunctionCallOutput, ResponseCustomToolCallOutput)
        ):
            if event.call_id in pending:
                del pending[event.call_id]
                message_ids[event.call_id].append(event.id or f"{thread_id}-{index}")
        elif isinstance(event, TurnAbortedEvent):
            for call_id in pending:
                message_ids[call_id].append(f"{thread_id}-{call_id}-aborted")
            pending.clear()
    return message_ids


async def process_rollout_events(
    events: Sequence[RolloutEvent],
    finder: RolloutFinder,
    max_depth: int = 5,
) -> AsyncIterator[Event]:
    """Convert parsed rollout events to Scout events.

    Thin wrapper around the shared implementation that injects a
    file-based child-thread loader: a child thread's rollout is located
    via the finder, converted, and recursed into for its own children
    (depth accounting is handled by the shared processor).

    Each tool event also gets the ID of the message with its result as its
    `message_id`. It stays `None` for a call the rollout has no output for.
    """

    async def load_child_thread(thread_id: str, max_depth: int) -> list[Event]:
        child_file = finder.find(thread_id)
        if child_file is None:
            logger.debug(f"Child rollout not found for thread: {thread_id}")
            return []
        if own_session_meta(child_file) is None:
            logger.warning(
                f"Skipping child rollout that does not start with its own "
                f"session_meta line: {child_file}"
            )
            return []
        raw_lines = read_rollout_lines(child_file)
        if not raw_lines:
            return []
        child_events = parse_rollout_events(raw_lines)
        return [event async for event in convert_thread(child_events, max_depth)]

    async def convert_thread(
        thread_events: Sequence[RolloutEvent], max_depth: int
    ) -> AsyncIterator[Event]:
        message_ids = _result_message_ids(thread_events)
        children: set[int] = set()

        async def load_child(thread_id: str, max_depth: int) -> list[Event]:
            child_events = await load_child_thread(thread_id, max_depth)
            children.update(id(event) for event in child_events)
            return child_events

        async for event in _swe_process_rollout_events(
            thread_events,
            max_depth=max_depth,
            child_loader=load_child,
        ):
            # A child's rollout can repeat its parent's calls, so its events
            # get their IDs from its own.
            if isinstance(event, ToolEvent) and id(event) not in children:
                results = message_ids[event.id]
                event.message_id = results.popleft() if results else None
            yield event

    async for event in convert_thread(events, max_depth):
        yield event


__all__ = ["process_rollout_events"]
