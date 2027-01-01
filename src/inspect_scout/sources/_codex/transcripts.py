"""Codex CLI transcript import functionality.

This module provides functions to import transcripts from Codex CLI
rollout files into an Inspect Scout transcript database.

Codex sessions are stored at:
    $CODEX_HOME/sessions/YYYY/MM/DD/rollout-<timestamp>-<thread-uuid>.jsonl

Each rollout file is one thread: resuming a session appends to the same
file, while forks and spawned sub-agents create new files linked by
forked_from_id / parent_thread_id.
"""

from __future__ import annotations

import json
from datetime import datetime
from itertools import chain
from logging import getLogger
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Iterator

from inspect_ai.event import Event, InfoEvent, ModelEvent, SpanBeginEvent, ToolEvent

if TYPE_CHECKING:
    from inspect_scout import Transcript

from inspect_swe._codex_cli._events import (
    RolloutEvent,
    SessionMetaEvent,
    first_model,
    history_prefix,
    parse_rollout_events,
    review_thread_ids,
    sum_model_tokens,
)

from .._util import get_source_uri, total_active_time
from .client import (
    CODEX_SOURCE_TYPE,
    ROLLOUT_READ_ERRORS,
    RolloutFinder,
    codex_home_for,
    discover_rollout_files,
    iter_rollout_lines,
    load_thread_names,
    read_rollout_lines,
    related_rollout_roots,
    rollout_thread_id,
    user_path,
)
from .events import own_session_meta, process_rollout_events

logger = getLogger(__name__)


async def codex(
    path: str | PathLike[str] | None = None,
    session_id: str | None = None,
    from_time: datetime | None = None,
    to_time: datetime | None = None,
    limit: int | None = None,
    include_archived: bool = False,
) -> AsyncIterator["Transcript"]:
    """Read transcripts from Codex CLI sessions.

    Each Codex thread is one rollout file and becomes one Scout transcript.
    Sub-agent threads spawned via spawn_agent are nested inside their
    parent's transcript (and excluded from top-level import). So is a
    review thread, where its parent is part of the import and its rollout
    names the review thread. Any other review thread (its parent is not
    being imported, or was written by older codex) is imported as a
    standalone transcript. Internal threads (compaction, memory
    consolidation, approval review) are skipped.

    Forked threads are imported as separate transcripts, with
    ``forked_from_id`` recorded in metadata. Threads that inherit a parent
    history prefix by reference (paginated ``history_base``) have that
    prefix resolved from the parent rollout, and from the parent's own
    parent for a fork of a fork, so the transcript is complete.

    Args:
        path: Path to a Codex sessions directory or specific rollout file.
            If None, scans $CODEX_HOME/sessions
        session_id: Specific thread UUID to import
        from_time: Only fetch sessions modified on or after this time
        to_time: Only fetch sessions modified before this time
        limit: Maximum number of transcripts to yield
        include_archived: Also scan $CODEX_HOME/archived_sessions
            (only applies when path is None)

    Yields:
        Transcript objects ready for insertion into transcript database
    """
    rollout_files = discover_rollout_files(
        path, session_id, from_time, to_time, include_archived
    )

    if not rollout_files:
        logger.info("No Codex rollout files found")
        return

    # Thread names live in session_index.jsonl next to the sessions tree a
    # rollout is in; only fall back to $CODEX_HOME when scanning it by default.
    default_names = load_thread_names() if path is None else None
    names_by_home: dict[Path, dict[str, str]] = {}
    # Thread id → rollout, for a review thread to find its parent among the
    # rollouts being imported
    importing = {
        thread_id: rollout_file
        for rollout_file in rollout_files
        if (thread_id := rollout_thread_id(rollout_file)) is not None
    }
    count = 0

    # One finder per set of related roots, shared across rollouts so each tree
    # is scanned at most once per import for child-thread / history lookups.
    # Related roots span sessions AND archived_sessions: threads are archived
    # individually, so a spawned child (or history parent) may live in the
    # other tree regardless of include_archived, which only controls which
    # threads import as standalone transcripts.
    finders: dict[tuple[Path, ...], RolloutFinder] = {}
    imported_path = user_path(path) if path is not None else None

    def finder_for(rollout_file: Path) -> RolloutFinder:
        roots = tuple(related_rollout_roots(rollout_file, imported_path))
        return finders.setdefault(roots, RolloutFinder(list(roots)))

    for rollout_file in rollout_files:
        if limit is not None and count >= limit:
            return

        meta = own_session_meta(rollout_file)
        if meta is None:
            logger.warning(
                f"Skipping file without a session_meta line of its own "
                f"(not a supported codex rollout): {rollout_file}"
            )
            continue

        if not _imports_standalone(meta, rollout_file, importing, finder_for):
            continue

        finder = finder_for(rollout_file)
        thread_names = (
            _thread_names(rollout_file, names_by_home)
            if default_names is None
            else default_names
        )
        transcript = await _process_rollout_file(
            rollout_file, meta, thread_names, finder
        )
        if transcript is not None:
            yield transcript
            count += 1


def _thread_names(
    rollout_file: Path, names_by_home: dict[Path, dict[str, str]]
) -> dict[str, str]:
    """Thread names from the session index of the rollout's codex home."""
    home = codex_home_for(rollout_file)
    if home is None:
        return {}
    if home not in names_by_home:
        names_by_home[home] = load_thread_names(home)
    return names_by_home[home]


def _imports_standalone(
    meta: SessionMetaEvent,
    rollout_file: Path,
    importing: dict[str, Path],
    finder_for: Callable[[Path], RolloutFinder],
) -> bool:
    """Whether a rollout becomes a transcript of its own.

    Internal threads are dropped. A spawned sub-agent is nested inside its
    parent's transcript, and so is a review thread that its parent's
    transcript holds. Any other review thread imports standalone.
    """
    kind = meta.thread_kind()
    nested = kind == "spawned" or (
        kind == "review" and _held_by_parent(meta, importing, finder_for)
    )
    if nested or kind == "internal":
        logger.debug(f"Skipping {kind} rollout: {rollout_file}")
        return False
    return True


def _held_by_parent(
    meta: SessionMetaEvent,
    importing: dict[str, Path],
    finder_for: Callable[[Path], RolloutFinder],
) -> bool:
    """Whether this import nests a review thread in its parent's transcript.

    The parent has to be one of the rollouts being imported and start with
    its own ``session_meta``, its rollout has to name the review thread,
    and the review's rollout has to be where the parent's conversion looks
    for it.
    """
    if meta.thread_id is None or meta.parent_thread_id is None:
        return False
    parent_file = importing.get(meta.parent_thread_id)
    if (
        parent_file is None
        or own_session_meta(parent_file) is None
        or finder_for(parent_file).find(meta.thread_id) is None
    ):
        return False
    parent_events = parse_rollout_events(read_rollout_lines(parent_file))
    return meta.thread_id in review_thread_ids(parent_events)


async def _process_rollout_file(
    rollout_file: Path,
    meta: SessionMetaEvent,
    thread_names: dict[str, str],
    finder: RolloutFinder,
) -> "Transcript" | None:
    """Process a single rollout file into a transcript."""
    raw_lines = read_rollout_lines(rollout_file)
    if not raw_lines:
        return None

    # Resolve a referenced parent-history prefix (paginated forks) so the
    # transcript is complete. Copied forks inline the prefix and need nothing.
    raw_lines = _inherited_lines(meta, finder, frozenset()) + raw_lines

    events = parse_rollout_events(raw_lines)
    if not events:
        return None

    return await _create_transcript(events, rollout_file, meta, thread_names, finder)


def _inherited_lines(
    meta: SessionMetaEvent, finder: RolloutFinder, seen: frozenset[str]
) -> list[dict[str, Any]]:
    """The lines a thread inherits by reference (``history_base``), oldest first.

    A fork of a fork refers to its parent, which refers to its own parent,
    so this follows the chain. ``seen`` holds the threads already followed.

    Ordinals run on from parent to fork, and the cut applies to the whole
    chain: a fork can be made from a point inside what its parent inherited.
    """
    base = meta.history_base
    if base is None:
        return []
    parent_file = None if base.thread_id in seen else finder.find(base.thread_id)
    if parent_file is None:
        logger.warning(f"Parent rollout for history_base not found: {base.thread_id}")
        return []
    parent_meta = own_session_meta(parent_file)
    inherited = (
        _inherited_lines(parent_meta, finder, seen | {base.thread_id})
        if parent_meta is not None
        else []
    )
    try:
        return history_prefix(
            chain(inherited, iter_rollout_lines(parent_file)),
            base.end_ordinal_exclusive,
        )
    except ROLLOUT_READ_ERRORS as e:
        logger.warning(
            f"Parent rollout for history_base unreadable: {parent_file}: {e}"
        )
        return []


async def _create_transcript(
    events: list[RolloutEvent],
    rollout_file: Path,
    meta: SessionMetaEvent,
    thread_names: dict[str, str],
    finder: RolloutFinder,
) -> "Transcript" | None:
    """Create a Transcript from parsed rollout events."""
    from inspect_ai.event import timeline_build

    from inspect_scout import Transcript
    from inspect_scout._transcript.messages import SpanConversation, span_conversation

    thread_id = meta.thread_id or rollout_thread_id(rollout_file)
    if thread_id is None:
        thread_id = rollout_file.name.removesuffix(".zst").removesuffix(".jsonl")

    scout_events: list[Event] = []
    async for event in process_rollout_events(events, finder):
        scout_events.append(event)
    if not scout_events:
        return None

    # Build the timeline for timing, but derive messages from explicitly
    # root-scoped events. timeline_build() may classify a post-compaction
    # Codex model call as a utility agent when its refreshed system prompt
    # differs from the first tool-calling prompt. That inferred span is not a
    # real thread boundary. Spawned child events, in contrast, are assigned an
    # explicit span_id by the rollout processor and remain excluded here.
    timeline = timeline_build(scout_events)
    root_events = _thread_events(scout_events, None)
    conversation = span_conversation(root_events, compaction="all")
    if not conversation.messages:
        # `codex exec review` starts a thread that makes no model call of
        # its own: the reviews it hosts are the conversation, in order.
        hosted = [
            span_conversation(agent_events, compaction="all")
            for agent_events in _top_level_agent_events(scout_events)
        ]
        conversation = SpanConversation(
            messages=[m for review in hosted for m in review.messages],
            model_events=[e for review in hosted for e in review.model_events],
        )
    messages = conversation.messages

    # Skip transcripts with no messages (e.g. context-only threads)
    if not messages:
        return None

    # A thread that only hosts a review has no model of its own
    model_name = first_model(events) or next(
        (event.model for event in conversation.model_events), None
    )
    total_tokens = sum_model_tokens(scout_events)
    total_time = total_active_time(timeline.root)
    first_timestamp = meta.timestamp or events[0].timestamp

    return Transcript(
        transcript_id=thread_id,
        source_type=CODEX_SOURCE_TYPE,
        source_id=thread_id,
        source_uri=get_source_uri(rollout_file, thread_id),
        date=first_timestamp,
        task_set=meta.cwd,
        task_id=thread_names.get(thread_id) or thread_id,
        task_repeat=1,
        agent="codex-cli",
        agent_args=None,
        model=model_name,
        model_options=None,
        score=None,
        success=None,
        message_count=len(messages),
        total_tokens=total_tokens if total_tokens > 0 else None,
        total_time=total_time if total_time > 0 else None,
        error=_final_turn_error(root_events),
        limit=None,
        messages=messages,
        messages_from=[e.uuid for e in conversation.model_events if e.uuid] or None,
        events=scout_events,
        metadata=_extract_metadata(meta),
    )


def _final_turn_error(root_events: list[Event]) -> str | None:
    """The error the thread's last turn ended in, if no model call came after."""
    for event in reversed(root_events):
        if isinstance(event, ModelEvent):
            return None
        if isinstance(event, InfoEvent) and isinstance(event.data, dict):
            if event.data.get("type") == "turn_error":
                error = event.data.get("error")
                return error if isinstance(error, str) else json.dumps(error)
    return None


def _top_level_agent_events(events: list[Event]) -> Iterator[list[Event]]:
    """The events directly inside each top-level agent span, in order."""
    for agent in events:
        if (
            isinstance(agent, SpanBeginEvent)
            and agent.type == "agent"
            and agent.parent_id is None
        ):
            yield _thread_events(events, agent.id)


def _thread_events(events: list[Event], span_id: str | None) -> list[Event]:
    """One thread's events: those directly in its span, and its calls' tool events.

    A tool event is in a span of its own, or in the span of the agent its call
    started.

    Args:
        events: The transcript's events.
        span_id: The thread's agent span, or `None` for the root thread.
    """
    call_spans = {
        event.id
        for event in events
        if isinstance(event, SpanBeginEvent) and event.parent_id == span_id
    }
    return [
        event
        for event in events
        if event.span_id == span_id
        or (isinstance(event, ToolEvent) and event.span_id in call_spans)
    ]


def _extract_metadata(meta: SessionMetaEvent) -> dict[str, Any]:
    """Session-level metadata for the transcript."""
    metadata: dict[str, Any] = {}
    if meta.cwd:
        metadata["cwd"] = meta.cwd
    if meta.originator:
        metadata["originator"] = meta.originator
    if meta.cli_version:
        metadata["version"] = meta.cli_version
    if meta.source is not None:
        metadata["source"] = meta.source
    if meta.model_provider:
        metadata["model_provider"] = meta.model_provider
    if meta.forked_from_id:
        metadata["forked_from_id"] = meta.forked_from_id
    if meta.parent_thread_id:
        metadata["parent_thread_id"] = meta.parent_thread_id
    if meta.history_mode != "legacy":
        metadata["history_mode"] = meta.history_mode
    if meta.history_base is not None:
        metadata["history_base_thread_id"] = meta.history_base.thread_id
    if meta.agent_nickname:
        metadata["agent_nickname"] = meta.agent_nickname
    if meta.agent_role:
        metadata["agent_role"] = meta.agent_role
    if meta.git is not None:
        if meta.git.branch:
            metadata["gitBranch"] = meta.git.branch
        if meta.git.commit_hash:
            metadata["gitCommit"] = meta.git.commit_hash
        if meta.git.repository_url:
            metadata["gitRepository"] = meta.git.repository_url
    return metadata


# Re-exports
__all__ = ["codex", "CODEX_SOURCE_TYPE"]
