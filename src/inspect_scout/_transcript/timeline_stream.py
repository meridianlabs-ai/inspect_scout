"""Two-pass streaming timeline message extraction over a `TranscriptHandle`.

Design context: see
``docs/superpowers/specs/2026-05-18-scan-result-legibility-design.md``.

Pass 1 streams the handle once, replacing bulk-content events with stripped
stand-ins ("stubs"), and runs the unmodified ``timeline_build`` classifier on
the resulting skeleton to determine span structure and which events the
scanning path actually reads. Pass 2 re-streams the handle and substitutes
the *full* events back in. ``stream_timeline_messages`` orchestrates both and
yields the same *extracted messages* -- span ids and rendered segment strings
-- as running over a fully materialized transcript.

Stubs must preserve every signal the classifier reads, so ``stub_event`` and
its helpers keep uuids/span_ids/timestamps, system prompts, tool-call
presence, warmup signals, and agent-span fields; see those functions for the
per-field details. One stub per original event, always (the classifier counts
ModelEvents/ToolEvents per span).

Accepted fidelity loss, all in the ``TimelineMessages.span`` metadata rather
than the messages:

- ``TimelineSpan.agent_result`` is unpopulated. The stub sets
  ``ToolEvent.result = ""`` and reduces ``ModelEvent.input`` to system
  messages, which is every field ``_extract_agent_results`` reads, so all
  three of its sources (tool-spawned, sibling-ToolEvent, bridge flow) come up
  empty.
- Events pass 1 did *not* select stay stubs in the returned tree: pass 2
  substitutes only the ``ModelEvent``s and ``ToolEvent``s the message
  extraction reads.

Harmless for this module's callers: they consume ``span.id`` and
``messages_str``, ``agent_result`` has no reader in inspect_ai outside
``_extract_agent_results`` itself and none in scout, and these spans are
transient -- never serialized into results or sent to the viewer.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, AsyncIterator, Literal, NamedTuple, assert_never

from inspect_ai.event import (
    Event,
    ModelEvent,
    Timeline,
    TimelineEvent,
    TimelineSpan,
    ToolEvent,
    timeline_build,
    timeline_filter,
)
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageUser,
    Content,
    ContentText,
    ContentToolUse,
    Model,
)

from inspect_scout._transcript.messages import (
    _FullSegment,
    _plan_span_compaction,
    _span_events,
    _TrimPrefix,
)
from inspect_scout._transcript.timeline import (
    TimelineMessages,
    _walk_spans,
    timeline_messages,
)

if TYPE_CHECKING:
    from inspect_scout._scanner.extract import MessagesAsStr
    from inspect_scout._transcript.handle import TranscriptHandle


class _StubSkeletonUnsupported(Exception):
    """Transcript cannot be faithfully represented by a stub skeleton.

    Raised for events lacking a ``uuid``, which cannot be targeted for
    full-event substitution in pass 2.
    """


class _PromptInterner:
    """Dict-backed interner for system-prompt strings.

    Agentic transcripts repeat the same system prompt across many
    ``ModelEvent``s; interning keeps one copy per distinct prompt in the stub
    skeleton instead of one per event.
    """

    def __init__(self) -> None:
        self._pool: dict[str, str] = {}

    def intern(self, s: str) -> str:
        """Return a canonical instance for `s`, storing it on first sight."""
        existing = self._pool.get(s)
        if existing is not None:
            return existing
        self._pool[s] = s
        return s


def _stub_model_event(event: ModelEvent, interner: _PromptInterner) -> ModelEvent:
    """Return a stripped copy of `event` preserving classification signals.

    Keeps `uuid`, `span_id`, timestamps, `input` reduced to its
    `ChatMessageSystem` entries (content interned), and `output` reduced to
    each choice's message with its tool use kept (`_stub_output_message`) so
    the tool-use classifiers still read correctly. When `config.max_tokens <= 1`,
    the trailing `ChatMessageUser` is also retained (truncated) to preserve
    the `_is_warmup_call` signal; see the inline note below.
    """
    stub_input: list[ChatMessageSystem | ChatMessageUser] = []
    for msg in event.input:
        if isinstance(msg, ChatMessageSystem):
            if isinstance(msg.content, str):
                stub_input.append(
                    msg.model_copy(update={"content": interner.intern(msg.content)})
                )
            else:
                # `_get_system_prompt_for_event` reads each part's `.text`;
                # intern `ContentText` parts, keep other (already-small) parts.
                interned_content = [
                    part.model_copy(update={"text": interner.intern(part.text)})
                    if isinstance(part, ContentText)
                    else part
                    for part in msg.content
                ]
                stub_input.append(msg.model_copy(update={"content": interned_content}))

    # Retain the warmup signal `_is_warmup_call` reads (max_tokens <= 1 plus a
    # single-word trailing user message). Append the last ChatMessageUser after
    # the system messages so it stays the trailing message found when scanning
    # `reversed(input)`. Keep up to TWO whitespace tokens: the classifier tests
    # `len(content.split()) <= 1`, so two tokens preserve the single-vs-multi-
    # word distinction in BOTH directions (a one-token truncation would flip
    # multi-word judge calls into false warmups) while still stripping bulk.
    if event.config.max_tokens is not None and event.config.max_tokens <= 1:
        for msg in reversed(event.input):
            if isinstance(msg, ChatMessageUser):
                if isinstance(msg.content, str):
                    tokens = msg.content.split()
                    truncated = " ".join(tokens[:2])
                    stub_input.append(msg.model_copy(update={"content": truncated}))
                # Non-string user content never qualifies as a warmup call.
                break

    # Every choice is kept: the classifier asks whether any of them used a
    # tool. logprobs carry per-token top-k tables that can dwarf the message
    # itself, and no classifier or extractor reads them.
    stub_choices = [
        choice.model_copy(
            update={
                "message": _stub_output_message(choice.message),
                "logprobs": None,
                "prompt_logprobs": None,
            }
        )
        for choice in event.output.choices
    ]
    stub_output = event.output.model_copy(
        update={"choices": stub_choices, "completion": ""}
    )

    return event.model_copy(
        update={
            "input": stub_input,
            "input_refs": None,
            "tools": [],
            "call": None,
            "output": stub_output,
        }
    )


def _stub_output_message(message: ChatMessageAssistant) -> ChatMessageAssistant:
    """Return `message` reduced to the tool use the classifier reads.

    Keeps `tool_calls` (arguments, parse error and view emptied) and, of its content, the
    provider-side tool uses (`ContentToolUse`: web search, code execution,
    remote MCP) with their arguments, result, context, error and provider-internal
    payload (`internal`, where Gemini keeps the original parts) emptied. A
    model call that used a tool is classified differently from one that used
    none, wherever in its output the tool use is recorded.
    """
    tool_calls = (
        [
            dataclasses.replace(call, arguments={}, parse_error=None, view=None)
            for call in message.tool_calls
        ]
        if message.tool_calls
        else message.tool_calls
    )
    tool_uses: list[Content] = (
        [
            part.model_copy(
                update={
                    "arguments": "",
                    "result": "",
                    "context": None,
                    "error": None,
                    "internal": None,
                }
            )
            for part in message.content
            if isinstance(part, ContentToolUse)
        ]
        if isinstance(message.content, list)
        else []
    )
    return message.model_copy(
        update={"content": tool_uses or "", "tool_calls": tool_calls, "metadata": None}
    )


def _stub_tool_event(event: ToolEvent, interner: _PromptInterner) -> ToolEvent:
    """Return a stripped copy of `event` preserving classification signals.

    Keeps everything except `arguments`, `result`, and `view` (the bulk
    payload). `agent`, `agent_span_id`, `function`, and `id` are preserved
    unchanged for `_is_agent_span` / `_extract_agent_results`.

    `events` is NOT emptied but recursively stubbed: `inspect_ai` expands a
    `ToolEvent` with `.agent` set and non-empty `.events` into a nested
    `TimelineSpan`, so emptying it would collapse that span and hide its
    `ModelEvent`s from pass-1 selection.
    """
    return event.model_copy(
        update={
            "arguments": {},
            "result": "",
            "events": [stub_event(e, interner) for e in event.events],
            "view": None,
        }
    )


def stub_event(event: Event, interner: _PromptInterner) -> Event:
    """Return a bulk-content-stripped stand-in for `event`.

    `ModelEvent` and `ToolEvent` are reduced to the fields the classifier
    reads (see module docstring); every other event type is returned
    unchanged. Always preserves `uuid` and `span_id` so pass 2 can substitute
    full events back in by uuid.

    Stubbing is therefore partial: over this repo's four `.eval` fixtures the
    stub skeleton retains 58-86% of the full events' serialized size, the
    balance being untouched kinds (`StateEvent.changes` and `ScoreEvent.score`
    dominate). It bounds the two kinds that grow with conversation length,
    not total memory.
    """
    if isinstance(event, ModelEvent):
        return _stub_model_event(event, interner)
    if isinstance(event, ToolEvent):
        return _stub_tool_event(event, interner)
    return event


def _require_uuid(event: ModelEvent | ToolEvent) -> str:
    """Return `event.uuid`, or raise `_StubSkeletonUnsupported` if absent.

    Pass 2 targets selected events by uuid, so a selected event lacking one
    fails loudly rather than silently dropping its content.
    """
    if event.uuid is None:
        raise _StubSkeletonUnsupported(
            f"selected {type(event).__name__} has no uuid; cannot target it for "
            "pass-2 substitution"
        )
    return event.uuid


def _needed_uuids_for_span(
    span_events: list[Event],
    *,
    compaction: Literal["all", "last"] | int,
) -> set[str]:
    """Select the events whose content `span_messages` reads for one span.

    Consumes `_plan_span_compaction` (`_transcript/messages.py`) directly so
    the returned set matches the ModelEvents whose ``input``/``output``
    `span_conversation` touches for ``compaction``. It also has every
    ToolEvent after a region's last ModelEvent: which of those answer its
    calls depends on content the stubs don't have.

    Args:
        span_events: A span's events, in order, as ``_span_events`` gives
            them (events other than model, tool and compaction events are
            ignored, as in ``span_messages``).
        compaction: Same semantics as ``span_messages``' parameter.

    Returns:
        The set of selected event uuids. Raises ``_StubSkeletonUnsupported``
        if any selected event lacks a uuid.
    """
    needed: set[str] = set()
    for step in _plan_span_compaction(span_events, compaction):
        match step:
            case _TrimPrefix(pre=pre, post=post):
                needed.add(_require_uuid(pre))
                needed.add(_require_uuid(post))
            case _FullSegment(event=event, tool_events=tool_events):
                needed.add(_require_uuid(event))
                needed.update(_require_uuid(tool_event) for tool_event in tool_events)
            case _:
                assert_never(step)
    return needed


def needed_event_uuids(
    root: TimelineSpan,
    *,
    compaction: Literal["all", "last"] | int,
    depth: int | None,
    include_utility: bool = False,
) -> set[str]:
    """Select every event whose content the scanning path reads.

    Walks scannable spans like ``timeline_messages`` and, per span, runs
    ``_plan_span_compaction`` over the span's own events. The
    union across spans is the set of events whose full content pass 2 must
    substitute back into the stub skeleton.

    Args:
        root: Root ``TimelineSpan`` of the built (stub) timeline.
        compaction: Compaction strategy (``"all"``, ``"last"``, or an int N).
        depth: Scannable-span nesting limit (``None`` = unlimited).
        include_utility: Whether utility spans are scannable.

    Returns:
        The set of selected event uuids across all scannable spans.

    Raises:
        _StubSkeletonUnsupported: If any selected event lacks a uuid.
    """
    needed: set[str] = set()
    for span in _walk_spans(root, depth=depth, include_utility=include_utility):
        needed |= _needed_uuids_for_span(_span_events(span), compaction=compaction)
    return needed


def _collect_needed_events(
    event: Event, needed: set[str], out: dict[str, ModelEvent | ToolEvent]
) -> None:
    """Recursively collect full events from `event` whose uuid is needed.

    Recurses into `ToolEvent.events` so nested tool-spawned-agent events are
    found too -- they never appear at the top level of a handle's flat event
    stream. Only the matched events are retained (not their enclosing
    `ToolEvent` payload).

    Args:
        event: A full (non-stubbed) event from pass 2's stream.
        needed: uuids selected by ``needed_event_uuids`` in pass 1.
        out: Accumulator mapping uuid -> full event, updated in place.
    """
    if not isinstance(event, (ModelEvent, ToolEvent)):
        return
    if event.uuid is not None and event.uuid in needed:
        out[event.uuid] = event
    if isinstance(event, ToolEvent):
        for nested in event.events:
            _collect_needed_events(nested, needed, out)


def _substitute_full_events(
    span: TimelineSpan, full_by_uuid: dict[str, ModelEvent | ToolEvent]
) -> None:
    """In-place: replace stub events in `span`'s tree with full ones.

    Walks `span.content`, recursing into nested `TimelineSpan`s, and replaces
    every `TimelineEvent` wrapping an event whose uuid is in `full_by_uuid`.
    Reaches nested tool-spawned-agent events too, since the tree builder
    expands such `ToolEvent`s into nested spans. `span.branches` is not walked:
    `full_by_uuid` is keyed by the uuids `_walk_spans` selected, and it does
    not descend into branches either.
    """
    for item in span.content:
        if isinstance(item, TimelineEvent):
            uuid = item.event.uuid
            if uuid is not None and uuid in full_by_uuid:
                item.event = full_by_uuid[uuid]
        else:
            _substitute_full_events(item, full_by_uuid)


async def stream_timeline_messages(
    handle: TranscriptHandle,
    *,
    messages_as_str: MessagesAsStr,
    model: Model | str | None = None,
    context_window: int | None = None,
    compaction: Literal["all", "last"] | int = "all",
    depth: int | None = None,
    include_scorers: bool = False,
    include_utility: bool = False,
    prompt_reserve: int | float = 0.2,
) -> AsyncIterator[TimelineMessages]:
    """Yield timeline message segments by streaming a `TranscriptHandle` twice.

    Pass 1 builds a stub skeleton and selects which events the scanning path
    reads; pass 2 re-streams the handle, substitutes those full events
    back in, and hands the skeleton to `timeline_messages`. The extracted
    messages match running `timeline_messages` on a fully materialized
    transcript, without ever holding more than one pass's events plus the stub
    skeleton in memory. See the module docstring for the full design and the
    span-metadata divergences.

    Args:
        handle: Multi-shot streaming access to the transcript's events.
        messages_as_str: Rendering function from `message_numbering()`.
        model: The model used for scanning (for `count_tokens()`).
        context_window: Override for the model's context window size.
        compaction: How to handle compaction boundaries.
        depth: Maximum nesting level of scannable spans to process.
        include_scorers: Whether to include scorer events. Defaults to
            ``False``, matching ``transcript_messages()`` -- a grader's rubric
            typically contains the expected answer.
        include_utility: Whether to scan utility spans. Defaults to
            ``False``, matching ``transcript_messages()``.
        prompt_reserve: Context-window allowance for prompt scaffolding.

    Yields:
        `TimelineMessages` segments whose span ids and rendered strings match
        `transcript_messages` over the fully materialized transcript. The
        `span` metadata carries the divergences listed in the module
        docstring.

    Raises:
        _StubSkeletonUnsupported: If pass 1 selects an event lacking a uuid
            (see `needed_event_uuids`). Raised before any segment
            is yielded, so callers may fall back to a materialized scan.
        RuntimeError: If pass 2's stream does not contain a full event for
            every uuid pass 1 selected -- `handle.events()` returned different
            content across the two calls, violating the multi-shot contract.
    """
    streamed = await stream_timeline(
        handle,
        compaction=compaction,
        depth=depth,
        include_scorers=include_scorers,
        include_utility=include_utility,
    )
    async for seg in timeline_messages(
        streamed.timeline,
        messages_as_str=messages_as_str,
        model=model,
        context_window=context_window,
        compaction=compaction,
        depth=depth,
        include_utility=include_utility,
        prompt_reserve=prompt_reserve,
    ):
        yield seg


class StreamedTimeline(NamedTuple):
    timeline: Timeline
    """Holds in full the events that scanning it reads."""

    events: list[Event]
    """Every event, in recorded order, as `stub_event` leaves it."""


async def stream_timeline(
    handle: TranscriptHandle,
    *,
    compaction: Literal["all", "last"] | int,
    depth: int | None,
    include_scorers: bool,
    include_utility: bool,
) -> StreamedTimeline:
    """Passes 1 and 2 of `stream_timeline_messages`."""
    interner = _PromptInterner()
    stubs: list[Event] = [stub_event(ev, interner) async for ev in handle.events()]
    tree = timeline_build(stubs)
    if not include_scorers:
        tree = timeline_filter(tree, lambda s: s.span_type != "scorers")

    needed = needed_event_uuids(
        tree.root,
        compaction=compaction,
        depth=depth,
        include_utility=include_utility,
    )

    full_by_uuid: dict[str, ModelEvent | ToolEvent] = {}
    async for ev in handle.events():
        _collect_needed_events(ev, needed, full_by_uuid)

    missing = needed - full_by_uuid.keys()
    if missing:
        # Not _StubSkeletonUnsupported: callers fall back to a materialized
        # scan on that, and a handle that streams different content twice
        # cannot be trusted to materialize correctly either.
        raise RuntimeError(
            "pass 2 did not find a full event for every uuid selected in "
            f"pass 1 (missing {sorted(missing)!r}); this indicates "
            "handle.events() returned different content across its two "
            "calls, violating the TranscriptHandle multi-shot contract"
        )

    _substitute_full_events(tree.root, full_by_uuid)
    return StreamedTimeline(tree, stubs)
