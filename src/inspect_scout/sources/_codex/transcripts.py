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

from datetime import datetime
from logging import getLogger
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

from inspect_ai.event import Event, SpanBeginEvent

if TYPE_CHECKING:
    from inspect_scout import Transcript

from inspect_swe._codex_cli._events import (
    RolloutEvent,
    SessionMetaEvent,
    first_model,
    history_prefix,
    parse_rollout_events,
    parse_session_meta,
    review_thread_ids,
    sum_model_tokens,
)

from .._util import get_source_uri, total_active_time
from .client import (
    CODEX_SOURCE_TYPE,
    RolloutFinder,
    codex_home_for,
    discover_rollout_files,
    iter_rollout_lines,
    load_thread_names,
    peek_first_line,
    read_rollout_lines,
    related_rollout_roots,
    rollout_thread_id,
    user_path,
)
from .events import process_rollout_events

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
    review thread, where its parent's rollout names it. A review of a
    thread written by older codex is imported as a standalone transcript.
    Internal threads (compaction, memory consolidation) are skipped.

    Forked threads are imported as separate transcripts, with
    ``forked_from_id`` recorded in metadata. Threads that inherit a parent
    history prefix by reference (paginated ``history_base``) have that
    prefix resolved from the parent rollout so the transcript is complete.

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

    # Thread names live in session_index.jsonl next to the sessions tree being
    # imported; only fall back to $CODEX_HOME when scanning it by default.
    if path is None:
        thread_names = load_thread_names()
    else:
        home = codex_home_for(rollout_files[0])
        thread_names = load_thread_names(home) if home else {}
    count = 0

    # One finder per set of related roots, shared across rollouts so each tree
    # is scanned at most once per import for child-thread / history lookups.
    # Related roots span sessions AND archived_sessions: threads are archived
    # individually, so a spawned child (or history parent) may live in the
    # other tree regardless of include_archived, which only controls which
    # threads import as standalone transcripts.
    finders: dict[tuple[Path, ...], RolloutFinder] = {}
    imported_path = user_path(path) if path is not None else None

    for rollout_file in rollout_files:
        if limit is not None and count >= limit:
            return

        first_line = peek_first_line(rollout_file)
        meta = parse_session_meta(first_line) if first_line is not None else None
        if meta is None:
            logger.warning(
                f"Skipping file without a session_meta line "
                f"(not a supported codex rollout): {rollout_file}"
            )
            continue

        roots = tuple(related_rollout_roots(rollout_file, imported_path))
        finder = finders.setdefault(roots, RolloutFinder(list(roots)))
        if not _imports_standalone(meta, rollout_file, finder):
            continue

        transcript = await _process_rollout_file(
            rollout_file, meta, thread_names, finder
        )
        if transcript is not None:
            yield transcript
            count += 1


def _imports_standalone(
    meta: SessionMetaEvent, rollout_file: Path, finder: RolloutFinder
) -> bool:
    """Whether a rollout becomes a transcript of its own.

    Internal threads are dropped. A spawned sub-agent is nested inside its
    parent's transcript, and so is a review thread that its parent's
    rollout names. Any other review thread imports standalone.
    """
    kind = meta.thread_kind()
    nested = kind == "spawned" or (kind == "review" and _held_by_parent(meta, finder))
    if nested or kind == "internal":
        logger.debug(f"Skipping {kind} rollout: {rollout_file}")
        return False
    return True


def _held_by_parent(meta: SessionMetaEvent, finder: RolloutFinder) -> bool:
    """Whether a review thread's parent rollout is on disk and names it."""
    if meta.thread_id is None or meta.parent_thread_id is None:
        return False
    parent_file = finder.find(meta.parent_thread_id)
    if parent_file is None:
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
    if meta.history_base is not None:
        prefix = _resolve_history_base(
            meta.history_base.thread_id,
            meta.history_base.end_ordinal_exclusive,
            finder,
        )
        raw_lines = prefix + raw_lines

    events = parse_rollout_events(raw_lines)
    if not events:
        return None

    return await _create_transcript(events, rollout_file, meta, thread_names, finder)


def _resolve_history_base(
    parent_thread_id: str,
    end_ordinal_exclusive: int,
    finder: RolloutFinder,
) -> list[dict[str, Any]]:
    """Load the inherited prefix of a parent rollout."""
    parent_file = finder.find(parent_thread_id)
    if parent_file is None:
        logger.warning(f"Parent rollout for history_base not found: {parent_thread_id}")
        return []
    return history_prefix(iter_rollout_lines(parent_file), end_ordinal_exclusive)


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
    from inspect_scout._transcript.messages import span_conversation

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
    root_events = [event for event in scout_events if event.span_id is None]
    conversation = span_conversation(root_events, compaction="all")
    if not conversation.messages:
        # `codex exec review` starts a thread that makes no model call of
        # its own: the review it hosts is the conversation.
        conversation = span_conversation(
            _first_agent_events(scout_events), compaction="all"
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
        error=None,
        limit=None,
        messages=messages,
        messages_from=[e.uuid for e in conversation.model_events if e.uuid] or None,
        events=scout_events,
        metadata=_extract_metadata(meta),
    )


def _first_agent_events(events: list[Event]) -> list[Event]:
    """The events directly inside the first top-level agent span."""
    agent = next(
        (
            event
            for event in events
            if isinstance(event, SpanBeginEvent)
            and event.type == "agent"
            and event.parent_id is None
        ),
        None,
    )
    if agent is None:
        return []
    return [event for event in events if event.span_id == agent.id]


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
