"""Codex rollout event conversion — scout-specific child-thread loading.

Most conversion logic lives in inspect_swe._codex_cli._events.
This module injects a file-based child-thread loader (spawned agents
and reviewing threads live in their own rollout files, located by thread
id).
"""

from collections.abc import AsyncIterator, Sequence
from logging import getLogger

from inspect_ai.event import Event
from inspect_swe._codex_cli._events import (
    RolloutEvent,
    parse_rollout_events,
    parse_session_meta,
)
from inspect_swe._codex_cli._events import (
    process_rollout_events as _swe_process_rollout_events,
)

from .client import RolloutFinder, peek_first_line, read_rollout_lines

logger = getLogger(__name__)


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
    """

    async def load_child_thread(thread_id: str, max_depth: int) -> list[Event]:
        child_file = finder.find(thread_id)
        if child_file is None:
            logger.debug(f"Child rollout not found for thread: {thread_id}")
            return []
        # A sub-agent's file goes on with a copy of its parent's history,
        # session_meta included. Without its own first line, conversion
        # would take the parent's identity and nest the parent in itself.
        first_line = peek_first_line(child_file)
        meta = parse_session_meta(first_line) if first_line is not None else None
        if meta is None or meta.thread_id != thread_id:
            logger.warning(
                f"Skipping child rollout that does not start with its own "
                f"session_meta line: {child_file}"
            )
            return []
        raw_lines = read_rollout_lines(child_file)
        if not raw_lines:
            return []
        child_events = parse_rollout_events(raw_lines)
        return [
            event
            async for event in _swe_process_rollout_events(
                child_events,
                max_depth=max_depth,
                child_loader=load_child_thread,
            )
        ]

    async for event in _swe_process_rollout_events(
        events,
        max_depth=max_depth,
        child_loader=load_child_thread,
    ):
        yield event


__all__ = ["process_rollout_events"]
