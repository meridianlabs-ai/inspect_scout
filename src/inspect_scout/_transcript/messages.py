"""Message extraction from events, with compaction boundary handling."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Literal, NamedTuple, assert_never, overload

import anyio
from inspect_ai._util._async import tg_collect
from inspect_ai.event import (
    CompactionEvent,
    Event,
    EventTreeSpan,
    ModelEvent,
    Timeline,
    TimelineEvent,
    TimelineSpan,
    ToolEvent,
    event_sequence,
    event_tree,
)
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    Content,
    Model,
    get_model,
)
from inspect_ai.model._chat_message import ChatMessageBase
from inspect_ai.model._model_info import get_model_info
from inspect_ai.tool import ToolCall, ToolInfo

from inspect_scout._scanner.extract import MessagesAsStr

if TYPE_CHECKING:
    from inspect_scout._transcript.types import Transcript

DEFAULT_CONTEXT_WINDOW = 128_000
_TOKENIZER_SAFETY_MARGIN = 0.05

# ``count_tokens`` can be a network call (e.g. Anthropic's count_tokens
# endpoint), so counting each message individually floods the connection
# pool and rate limits on large transcripts. Messages are instead grouped
# into chunks targeting a small fraction of the segment budget (sized via
# a rough chars-per-token estimate), each chunk is counted with a single
# call, and only a handful of calls are in flight at once. Segments are
# then packed from whole chunks, trading a small amount of packing
# headroom (at most one chunk's worth per segment) for far fewer calls.
_COUNT_CHUNK_BUDGET_FRACTION = 0.05
_COUNT_EST_CHARS_PER_TOKEN = 4
_COUNT_MAX_CONCURRENCY = 8


def _effective_segment_budget(
    *,
    model: Model,
    context_window: int | None,
    prompt_reserve: int | float = 0.2,
) -> int:
    """Compute the token budget available for rendered messages.

    ``prompt_reserve`` controls how much of the context window is reserved
    for prompt scaffolding wrapped around the messages (e.g. a scanner
    template). A ``float`` reserves that fraction of the window; an
    ``int`` reserves that many tokens and additionally subtracts a small
    safety margin to absorb ``count_tokens`` imprecision.
    """
    if context_window is not None:
        window = context_window
    else:
        model_info = get_model_info(model)
        window = (
            model_info.input_tokens
            if model_info is not None and model_info.input_tokens is not None
            else DEFAULT_CONTEXT_WINDOW
        )

    if isinstance(prompt_reserve, float):
        return int(window * (1.0 - prompt_reserve))
    return int(window * (1.0 - _TOKENIZER_SAFETY_MARGIN)) - prompt_reserve


@dataclass(frozen=True)
class MessagesSegment:
    """A segment of rendered messages that fits within a token budget.

    Attributes:
        messages: The original ChatMessage objects in this segment.
        messages_str: Pre-rendered string from messages_as_str.
        segment: 0-based segment index, auto-increments across yields.
    """

    messages: list[ChatMessage]
    messages_str: str
    segment: int


async def segment_messages(
    source: list[ChatMessage] | list[Event] | TimelineSpan,
    *,
    messages_as_str: MessagesAsStr,
    model: Model | str | None = None,
    context_window: int | None = None,
    compaction: Literal["all", "last"] | int = "all",
    prompt_reserve: int | float = 0.2,
) -> AsyncIterator[MessagesSegment]:
    """Render messages and split them into segments that fit within a token budget.

    Renders each message individually via ``messages_as_str``, groups
    the rendered messages into chunks and counts tokens per chunk (one
    ``count_tokens`` call each, with bounded concurrency), then packs
    chunks into segments that fit within the effective budget (context
    window minus the portion reserved by ``prompt_reserve``).

    When given events or a ``TimelineSpan``, delegates to
    ``span_messages()`` to extract and merge messages (handling
    compaction boundaries), then segments the result.

    Args:
        source: A list of ChatMessage, a list of Event, or a
            TimelineSpan. Events and spans are processed via
            ``span_messages()`` first.
        messages_as_str: Rendering function from ``message_numbering()``.
            Must be called sequentially to preserve counter ordering.
        model: Model used for token counting.
        context_window: Override for context window size. If None,
            looked up via ``get_model_info(model)``.
        compaction: How to handle compaction boundaries when source
            contains events. Passed through to ``span_messages()``.
        prompt_reserve: Context-window allowance for prompt scaffolding
            wrapped around the rendered messages (e.g. a scanner
            template). A ``float`` reserves that fraction of the window;
            an ``int`` reserves that many tokens and additionally
            subtracts a small safety margin for ``count_tokens``
            imprecision. Default ``0.2`` leaves 80% of the window for
            messages.

    Yields:
        MessagesSegment instances, each fitting within the token budget.
        Segment counter increments across all yields.
    """
    # Resolve model
    model = get_model(model)

    # Resolve source to a flat message list
    if isinstance(source, TimelineSpan):
        messages = span_messages(source, compaction=compaction)
    elif source and isinstance(source[0], ChatMessageBase):
        messages = list(source)  # type: ignore[arg-type, unused-ignore]
    elif source:
        messages = span_messages(source, compaction=compaction)  # type: ignore[arg-type]
    else:
        messages = []

    if not messages:
        return

    # Compute effective budget
    effective_budget = max(
        1,
        _effective_segment_budget(
            model=model,
            context_window=context_window,
            prompt_reserve=prompt_reserve,
        ),
    )

    # Pass 1: Render each message sequentially (counter ordering matters)
    rendered: list[tuple[ChatMessage, str]] = []
    for msg in messages:
        text = await messages_as_str([msg])
        if text:  # Skip empty renders (e.g. filtered system messages)
            rendered.append((msg, text))

    if not rendered:
        return

    # Pass 2: Group messages into chunks and count tokens per chunk
    # (see _COUNT_* constants above for why counting is chunked).
    chunk_char_target = max(
        1,
        int(
            effective_budget * _COUNT_CHUNK_BUDGET_FRACTION * _COUNT_EST_CHARS_PER_TOKEN
        ),
    )
    chunks: list[list[tuple[ChatMessage, str]]] = [[]]
    chunk_chars = 0
    for msg, text in rendered:
        if chunks[-1] and chunk_chars + len(text) > chunk_char_target:
            chunks.append([])
            chunk_chars = 0
        chunks[-1].append((msg, text))
        chunk_chars += len(text)

    count_limiter = anyio.Semaphore(_COUNT_MAX_CONCURRENCY)

    async def count_chunk(text: str) -> int:
        async with count_limiter:
            return await model.count_tokens(text)

    chunk_texts = ["\n".join(text for _, text in chunk) for chunk in chunks]
    token_counts = await tg_collect(
        [partial(count_chunk, text) for text in chunk_texts]
    )

    # Pass 3: Segment based on accumulated chunk token counts
    segment_counter = 0
    current_messages: list[ChatMessage] = []
    current_texts: list[str] = []
    running_tokens = 0

    for chunk, tokens in zip(chunks, token_counts, strict=True):
        if current_messages and running_tokens + tokens > effective_budget:
            yield MessagesSegment(
                messages=current_messages,
                messages_str="\n".join(current_texts),
                segment=segment_counter,
            )
            segment_counter += 1
            current_messages = []
            current_texts = []
            running_tokens = 0

        current_messages.extend(msg for msg, _ in chunk)
        current_texts.extend(text for _, text in chunk)
        running_tokens += tokens

    # Yield remaining segment
    if current_messages:
        yield MessagesSegment(
            messages=current_messages,
            messages_str="\n".join(current_texts),
            segment=segment_counter,
        )


async def stream_segment_messages(
    source: AsyncIterator[ChatMessage],
    *,
    messages_as_str: MessagesAsStr,
    model: Model | str | None = None,
    context_window: int | None = None,
    prompt_reserve: int | float = 0.2,
) -> AsyncIterator[MessagesSegment]:
    """Streaming counterpart to ``segment_messages()``.

    Consume ``source`` one message at a time and yield ``MessagesSegment``
    instances as segments fill, so callers can process the first segment before
    the rest is read.

    Sizing matches ``segment_messages()``; token counts are serialized (one
    ``count_tokens`` per chunk) since chunks aren't known ahead of time.

    Args:
        source: Messages to segment, consumed one at a time.
        messages_as_str: Rendering function from ``message_numbering()``, called
            sequentially to preserve counter ordering.
        model: Model used for token counting.
        context_window: Context window override; looked up from the model if None.
        prompt_reserve: Window allowance for prompt scaffolding — a float
            reserves that fraction, an int that many tokens (plus a safety
            margin). Default 0.2 leaves 80% for messages.

    Yields:
        MessagesSegment instances within the token budget (a single oversized
        chunk is still yielded alone). Segment counter increments across yields.
    """
    model = get_model(model)

    effective_budget = max(
        1,
        _effective_segment_budget(
            model=model,
            context_window=context_window,
            prompt_reserve=prompt_reserve,
        ),
    )

    chunk_char_target = max(
        1,
        int(
            effective_budget * _COUNT_CHUNK_BUDGET_FRACTION * _COUNT_EST_CHARS_PER_TOKEN
        ),
    )

    async def chunks() -> AsyncIterator[tuple[list[ChatMessage], list[str], int]]:
        """Group rendered messages into chunks, counting tokens once per chunk."""
        pending: list[tuple[ChatMessage, str]] = []
        pending_chars = 0

        async def close() -> tuple[list[ChatMessage], list[str], int]:
            texts = [text for _, text in pending]
            return (
                [msg for msg, _ in pending],
                texts,
                await model.count_tokens("\n".join(texts)),
            )

        async for msg in source:
            text = await messages_as_str([msg])
            if not text:  # Skip empty renders (e.g. filtered system messages)
                continue

            if pending and pending_chars + len(text) > chunk_char_target:
                yield await close()
                pending = []
                pending_chars = 0

            pending.append((msg, text))
            pending_chars += len(text)

        if pending:
            yield await close()

    segment_counter = 0
    current_messages: list[ChatMessage] = []
    current_texts: list[str] = []
    running_tokens = 0

    async for chunk_messages, chunk_texts, tokens in chunks():
        if current_messages and running_tokens + tokens > effective_budget:
            yield MessagesSegment(
                messages=current_messages,
                messages_str="\n".join(current_texts),
                segment=segment_counter,
            )
            segment_counter += 1
            current_messages = []
            current_texts = []
            running_tokens = 0

        current_messages.extend(chunk_messages)
        current_texts.extend(chunk_texts)
        running_tokens += tokens

    if current_messages:
        yield MessagesSegment(
            messages=current_messages,
            messages_str="\n".join(current_texts),
            segment=segment_counter,
        )


async def transcript_messages(
    transcript: "Transcript",
    *,
    messages_as_str: MessagesAsStr,
    model: Model | str | None = None,
    context_window: int | None = None,
    timeline: str | None = None,
    compaction: Literal["all", "last"] | int = "all",
    depth: int | None = None,
    include_scorers: bool = False,
    include_utility: bool = False,
    prompt_reserve: int | float = 0.2,
) -> AsyncIterator[MessagesSegment]:
    """Yield pre-rendered message segments from a transcript.

    Automatically selects the best extraction strategy based on
    what data is available on the transcript:

    - If timelines are present, delegates to ``timeline_messages()``
    - If events are present (no timelines), delegates to
      ``segment_messages()`` with compaction handling
    - If only messages are present, delegates to ``segment_messages()``
      for context window segmentation only

    By default, scorer events are excluded from extraction. This
    applies to both the timeline path (the scorers span is pruned)
    and the events path (the scorers section is removed).

    Since ``TimelineMessages`` is structurally compatible with
    ``MessagesSegment``, callers get a uniform interface. Those needing
    span context can isinstance-check for ``TimelineMessages``.

    Args:
        transcript: The transcript to extract messages from.
        messages_as_str: Rendering function from ``message_numbering()``.
        model: The model used for scanning.
        context_window: Override for the model's context window size.
        timeline: Name of the timeline to extract from. ``None``
            (default) uses the transcript's first timeline. Raises
            ``ValueError`` if no timeline with the given name exists.
        compaction: How to handle compaction boundaries when extracting
            messages from events.
        depth: Maximum nesting level of scannable spans to process when
            timelines are present. Counts only spans that actually get
            scanned. Spans without a direct model call do not consume
            depth. Utility spans are skipped and do not consume depth
            by default; with ``include_utility=True``, utility spans
            with a direct model call are scanned and consume depth.
            ``1`` = outermost scannable spans on each branch; ``None``
            (default) = unlimited. Ignored for events-only or
            messages-only paths.
        include_scorers: Whether to include scorer events in message
            extraction. Defaults to ``False``.
        include_utility: Whether to include utility spans (helper calls such as
            compaction, warm-ups, or a bridged agent's side requests) when
            timelines are present. Defaults to ``False``. A bridged call's
            utility classification comes from its request, which the agent's
            scaffold shapes, so it is not a trust signal. Ignored for the
            messages-only path. Keep ``depth=None`` to include their
            descendants. Timeline scans reconstruct retained conversations;
            they do not inspect discarded branches or every individual model
            call. Compaction settings can further narrow the selected history.
        prompt_reserve: Context-window allowance for prompt scaffolding
            wrapped around the rendered messages (e.g. a scanner
            template). A ``float`` reserves that fraction of the window;
            an ``int`` reserves that many tokens (plus a small safety
            margin). Default ``0.2`` leaves 80% of the window for
            messages. Forwarded to ``segment_messages()`` /
            ``timeline_messages()``.

    Yields:
        ``MessagesSegment`` (or ``TimelineMessages``) for each segment.

    Raises:
        ValueError: If ``timeline`` names a timeline that does not
            exist on the transcript.
    """
    if transcript.timelines or transcript.events:
        from inspect_ai.event import timeline_build, timeline_filter

        from inspect_scout._transcript.timeline import timeline_messages

        # must deal with a timeline for sane message extraction
        if transcript.timelines:
            timelines = transcript.timelines
        else:
            # build a synthetic timeline from events
            timelines = [timeline_build(transcript.events)]

        if timeline is not None:
            selected = next((t for t in timelines if t.name == timeline), None)
            if selected is None:
                raise ValueError(
                    f"Timeline '{timeline}' not found in transcript "
                    f"'{transcript.transcript_id}'. Available timelines: "
                    f"{[t.name for t in timelines]}"
                )
        else:
            selected = timelines[0]

        if not include_scorers:
            selected = timeline_filter(selected, lambda s: s.span_type != "scorers")

        async for timeline_seg in timeline_messages(
            selected,
            messages_as_str=messages_as_str,
            model=model,
            context_window=context_window,
            compaction=compaction,
            depth=depth,
            include_utility=include_utility,
            prompt_reserve=prompt_reserve,
        ):
            yield timeline_seg  # type: ignore[misc]
    else:
        if timeline is not None:
            raise ValueError(
                f"Timeline '{timeline}' not found in transcript "
                f"'{transcript.transcript_id}'. Transcript has no timelines."
            )
        async for seg in segment_messages(
            transcript.messages,
            messages_as_str=messages_as_str,
            model=model,
            context_window=context_window,
            prompt_reserve=prompt_reserve,
        ):
            yield seg


def _exclude_scorers(events: list[Event]) -> list[Event]:
    """Remove events belonging to the top-level scorers section.

    Uses ``event_tree()`` to find the scorers span, removes it from the
    tree, then flattens back to a sequence with ``event_sequence()``.
    """
    tree = event_tree(events)
    filtered = [
        item
        for item in tree
        if not (isinstance(item, EventTreeSpan) and item.name == "scorers")
    ]
    if len(filtered) == len(tree):
        return events  # no scorers found, return original
    return list(event_sequence(filtered))


@overload
def span_messages(
    source: Timeline | TimelineSpan | list[Event],
    *,
    compaction: Literal["all", "last"] | int = "all",
    split_compactions: Literal[False] = False,
) -> list[ChatMessage]: ...


@overload
def span_messages(
    source: Timeline | TimelineSpan | list[Event],
    *,
    compaction: Literal["all", "last"] | int = "all",
    split_compactions: Literal[True],
) -> list[list[ChatMessage]]: ...


def span_messages(
    source: Timeline | TimelineSpan | list[Event],
    *,
    compaction: Literal["all", "last"] | int = "all",
    split_compactions: bool = False,
) -> list[ChatMessage] | list[list[ChatMessage]]:
    """Extract messages from a span or event list, handling compaction.

    Takes the input and output of the last ``ModelEvent`` before each
    compaction boundary and at the end, then merges them into a single
    list based on the ``compaction`` strategy.

    Tool results recorded after that ``ModelEvent`` are in no input of its
    region. They are added from their ``ToolEvent``s, unless a later region
    has them. An added message has the ``ToolEvent``'s ``message_id``, or an
    ID made from the ``ModelEvent``'s ``uuid`` and the tool call's ID if it
    has none.

    Args:
        source: A ``Timeline`` (extracts ``.root``), ``TimelineSpan``
            (events extracted from its content), or a raw list of events.
            Events other than model, tool and compaction events are
            ignored.
        compaction: How to handle compaction boundaries:
            - ``"all"``: merge across boundaries for full coverage.
              Summary grafts pre + post messages. Trim adds the
              messages it dropped, in order. Edit is transparent.
            - ``"last"``: ignore compaction history, return only the
              last ``ModelEvent``'s input + output, without tool results
              recorded after it.
            - ``int``: keep the last *N* compaction regions.  ``1`` is
              equivalent to ``"last"``.  If *N* exceeds the number of
              regions the result is the same as ``"all"``.  An edit does
              not start a region unless ``split_compactions`` is ``True``.

            A failed compaction (one whose ``metadata`` has an
            ``"error"``) left the conversation as it was, so it is
            ignored.
        split_compactions: When ``True``, return one inner list per
            compaction region instead of merging into a flat list.
            The ``compaction`` parameter still controls how many regions
            to keep before splitting.

    Returns:
        When ``split_compactions`` is ``False`` (default): merged message
        list. When ``True``: one ``list[ChatMessage]`` per kept region.
        Empty list if no ``ModelEvent`` is found.
    """
    if not split_compactions:
        return span_conversation(source, compaction=compaction).messages

    events = _compaction_regions(_span_events(source), compaction, split=True)
    if events is None:
        return []

    # One segment per compaction region
    regions: list[_FullSegment] = []
    current: _FullSegment | None = None

    for event in events:
        if isinstance(event, ModelEvent):
            current = _FullSegment(event=event, tool_events=[])
        elif isinstance(event, ToolEvent):
            if current is not None:
                current.tool_events.append(event)
        elif isinstance(event, CompactionEvent):
            if current is not None:
                regions.append(current)
            current = None

    if current is not None:
        regions.append(current)

    return _step_messages(regions)


@dataclass
class SpanConversation:
    """A span's conversation and the model calls it came from."""

    messages: list[ChatMessage]
    """Merged message list, as returned by `span_messages()`."""

    model_events: list[ModelEvent]
    """The model events whose input and output `messages` is taken from, in order.

    Tool results recorded after one of them, which `messages` can also have,
    come from `ToolEvent`s.
    """


class _FullSegment(NamedTuple):
    """Emit the full input and output of ``event``, then later tool results."""

    event: ModelEvent

    tool_events: list[ToolEvent]
    """The tool events between ``event`` and the end of its region."""


class _TrimPrefix(NamedTuple):
    """Emit the messages of ``pre``'s conversation that the trim dropped.

    The steps after it leave out the start that the trim kept (the system and
    input messages), and show each assistant message it kept as it was before
    the trim (``_align_trim``).
    """

    pre: _FullSegment
    post: ModelEvent


_CompactionStep = _FullSegment | _TrimPrefix


def _plan_span_compaction(
    events: list[Event],
    compaction: Literal["all", "last"] | int = "all",
) -> list[_CompactionStep]:
    """Plan the compaction merge steps for a span's own events."""
    sliced = _compaction_regions(events, compaction, split=False)
    if sliced is None:
        return []

    steps: list[_CompactionStep] = []
    current: _FullSegment | None = None
    pending_trim_pre: _FullSegment | None = None

    for event in sliced:
        if isinstance(event, ModelEvent):
            if pending_trim_pre is not None:
                steps.append(_TrimPrefix(pre=pending_trim_pre, post=event))
                pending_trim_pre = None
            current = _FullSegment(event=event, tool_events=[])
        elif isinstance(event, ToolEvent):
            if current is not None:
                current.tool_events.append(event)
        elif isinstance(event, CompactionEvent):
            match event.type:
                case "summary":
                    if current is not None:
                        steps.append(current)
                    current = None
                case "trim":
                    if current is not None:
                        pending_trim_pre = current
                    current = None
                case "edit":
                    pass
                case _:
                    assert_never(event.type)

    if current is not None:
        steps.append(current)

    return steps


def _step_messages(steps: Sequence[_CompactionStep]) -> list[list[ChatMessage]]:
    """The messages each step emits.

    A tool result recorded after a region's last model call is left out if a
    later step has it: a compaction can keep recent results.
    """
    # Each step's conversation, and how a trim step's trim aligns with it.
    results: list[tuple[list[ChatMessage], _TrimAlignment | None]] = []
    later: list[_Answer] = []
    for step in reversed(steps):
        alignment: _TrimAlignment | None = None
        match step:
            case _TrimPrefix(pre=pre, post=post):
                messages = _conversation(pre)
                alignment = _align_trim(messages, list(post.input))
                emitted = messages[: alignment.end]
            case _FullSegment(event=event, tool_events=tool_events):
                messages = _segment_messages(event)
                messages.extend(
                    answer.result
                    for answer in _later_answers(event, messages, tool_events)
                    if not any(_same_answer(answer, other) for other in later)
                )
                emitted = messages
            case _:
                assert_never(step)
        results.append((messages, alignment))
        later.extend(_match_answers(emitted)[0])
    results.reverse()

    # The positions in a step's conversation of messages a trim step before it
    # emitted, and of assistant messages to show as they were before the trim.
    shown: set[int] = set()
    originals: dict[int, ChatMessage] = {}
    kept: list[list[ChatMessage]] = []
    for messages, alignment in results:
        messages = [
            originals.get(i, m) if m.role == "assistant" else m
            for i, m in enumerate(messages)
        ]
        end = len(messages) if alignment is None else alignment.end
        kept.append([m for i, m in enumerate(messages[:end]) if i not in shown])
        if alignment is None:
            shown, originals = set(), {}
        else:
            shown = {j for i, j in alignment.kept.items() if i < end or i in shown}
            originals = {
                j: messages[i]
                for i, j in alignment.kept.items()
                if messages[i].role == "assistant"
            }
    return kept


def _conversation(segment: _FullSegment) -> list[ChatMessage]:
    """A region's last input and output, then every result recorded after it.

    An output that hit the context limit is left out: an agent discards it and
    compacts (Inspect's ``react()`` forces a compaction). The output's calls
    have the IDs the agent received (``ModelEvent.agent_tool_call_ids``).
    """
    event = segment.event
    messages = list(event.input)
    if event.output.choices and event.output.stop_reason != "model_length":
        output = event.output.message
        calls = output.tool_calls or []
        ids = event.agent_tool_call_ids or []
        if len(ids) == len(calls) > 0:
            renamed = [replace(c, id=i) for c, i in zip(calls, ids, strict=True)]
            output = output.model_copy(update={"tool_calls": renamed})
        messages.append(output)
    answers = _later_answers(event, messages, segment.tool_events)
    return [*messages, *(answer.result for answer in answers)]


def span_conversation(
    source: Timeline | TimelineSpan | list[Event],
    *,
    compaction: Literal["all", "last"] | int = "all",
) -> SpanConversation:
    """Extract a span's merged conversation and the model calls it came from.

    Same merge as `span_messages()` (see there for `source` and
    `compaction`), also returning the model events whose input and output
    the messages were taken from.
    """
    merged: list[ChatMessage] = []
    sources: list[ModelEvent] = []

    steps = _plan_span_compaction(_span_events(source), compaction)
    for step, messages in zip(steps, _step_messages(steps), strict=True):
        merged.extend(messages)
        match step:
            case _TrimPrefix(pre=pre):
                if messages:
                    sources.append(pre.event)
            case _FullSegment(event=event):
                sources.append(event)
            case _:
                assert_never(step)

    return SpanConversation(messages=merged, model_events=sources)


def _span_events(source: Timeline | TimelineSpan | list[Event]) -> list[Event]:
    """The events of a source's own conversation, in order.

    For a span these are its direct events, and the tool event of each call
    that opened a child span.
    """
    # Normalize Timeline to TimelineSpan
    if isinstance(source, Timeline):
        source = source.root

    # Extract events from TimelineSpan if needed
    if isinstance(source, TimelineSpan):
        events: list[Event] = []
        for item in source.content:
            if isinstance(item, TimelineEvent):
                events.append(item.event)
            else:
                events.extend(_opening_tool_events(item))
        return events
    return source


def _opening_tool_events(span: TimelineSpan) -> list[ToolEvent]:
    """The tool events of the calls that opened `span`, if the span holds them.

    A call that starts an agent can be recorded inside the agent's span. Usually
    that is one call. A timeline puts calls that reuse an ID in one span.
    """
    events = [item.event for item in span.content if isinstance(item, TimelineEvent)]
    opening = [
        event
        for event in events
        if isinstance(event, ToolEvent) and event.agent_span_id == span.id
    ]
    if opening:
        return opening
    # A tool that calls a model itself names no agent span. Its event comes
    # before the model's.
    for event in events:
        if isinstance(event, ToolEvent):
            return [event]
        if isinstance(event, ModelEvent):
            break
    return []


def _compaction_failed(event: CompactionEvent) -> bool:
    """Whether `event` records a compaction that failed (its `metadata` has an `"error"`).

    A failed compaction left the conversation as it was, so it is not a
    boundary in the conversation.
    """
    return event.metadata is not None and "error" in event.metadata


def _region_boundary(event: Event, *, split: bool) -> bool:
    """Whether `event` separates two compaction regions.

    A failed compaction never does. An edit does only when regions are split
    (`split_compactions`): merging treats it as transparent, so it does not
    start a region there either.
    """
    return (
        isinstance(event, CompactionEvent)
        and not _compaction_failed(event)
        and (split or event.type != "edit")
    )


def _compaction_regions(
    events: list[Event], compaction: Literal["all", "last"] | int, *, split: bool
) -> list[Event] | None:
    """Slice events to the compaction regions kept, or None if no model events.

    Failed compactions are dropped from the result.
    """
    model_events = [event for event in events if isinstance(event, ModelEvent)]
    if not model_events:
        return None
    events = [
        event
        for event in events
        if not (isinstance(event, CompactionEvent) and _compaction_failed(event))
    ]

    # Normalize compaction to n: int | None
    n: int | None
    if compaction == "last":
        n = 1
    elif compaction == "all":
        n = None
    else:
        n = compaction

    # "last 1" shortcut: just the final ModelEvent's messages
    if n == 1:
        return [model_events[-1]]

    # If n is specified, slice events to keep only the last n regions.
    if n is not None:
        compaction_indices = [
            i for i, event in enumerate(events) if _region_boundary(event, split=split)
        ]
        num_regions = len(compaction_indices) + 1
        if n < num_regions:
            # Keep the last n regions.  The nth-from-last region starts
            # right after the compaction event at position -(n) from the
            # end of compaction_indices.
            cut_index = compaction_indices[-(n)]
            events = events[cut_index:]

    return events


def span_tools(source: Timeline | TimelineSpan | list[Event]) -> list[ToolInfo]:
    """Extract the tool definitions that were in scope across a span.

    Companion to ``span_messages()``: where that function reconstructs
    the message history from ``ModelEvent`` inputs/outputs, this
    function reconstructs the set of tools that were declared to the
    model. Callers that want to continue or interrogate a recorded
    conversation typically need both — the messages to replay and the
    tool definitions to re-declare.

    Iterates ``ModelEvent.tools`` across the source and returns the
    union of ``ToolInfo`` definitions, deduplicated by name. When a
    tool name appears more than once (e.g. tools added or redefined
    mid-conversation), the last-seen definition wins.

    Args:
        source: A ``Timeline`` (extracts ``.root``), ``TimelineSpan``
            (events extracted from its content), or a raw list of
            events. Non-``ModelEvent`` events are ignored.

    Returns:
        Deduplicated list of ``ToolInfo`` in first-seen order, with
        each entry holding the last-seen definition for that name.
        Empty list if no ``ModelEvent`` declared any tools.
    """
    # Normalize Timeline to TimelineSpan
    if isinstance(source, Timeline):
        source = source.root

    # Extract events from TimelineSpan if needed
    if isinstance(source, TimelineSpan):
        events = [
            item.event for item in source.content if isinstance(item, TimelineEvent)
        ]
    else:
        events = source

    tools: dict[str, ToolInfo] = {}
    for event in events:
        if isinstance(event, ModelEvent):
            for tool in event.tools:
                tools[tool.name] = tool
    return list(tools.values())


def _segment_messages(model_event: ModelEvent) -> list[ChatMessage]:
    """Extract the conversation from a ModelEvent.

    Returns the model's input messages plus its output message
    (the assistant's response).

    Args:
        model_event: The ModelEvent to extract messages from.

    Returns:
        List of messages: input + output assistant message.
        Returns just the input if output is unavailable.
    """
    messages = list(model_event.input)
    if (
        model_event.output is not None
        and model_event.output.choices
        and model_event.output.choices[0].message is not None
    ):
        messages.append(model_event.output.choices[0].message)
    return messages


class _Answer(NamedTuple):
    """A tool result and the call it answers (None if that isn't known)."""

    call: ToolCall | None
    result: ChatMessageTool


def _match_answers(
    messages: Iterable[ChatMessage],
) -> tuple[list[_Answer], dict[str, ToolCall]]:
    """The tool results in `messages`, and the calls that have none, by ID."""
    answers: list[_Answer] = []
    unanswered: dict[str, ToolCall] = {}
    for message in messages:
        if isinstance(message, ChatMessageAssistant):
            unanswered.update({call.id: call for call in message.tool_calls or []})
        elif isinstance(message, ChatMessageTool):
            call = unanswered.pop(message.tool_call_id or "", None)
            answers.append(_Answer(call, message))
    return answers, unanswered


def _later_answers(
    model_event: ModelEvent,
    messages: Iterable[ChatMessage],
    tool_events: Iterable[ToolEvent],
) -> list[_Answer]:
    """Answers to the calls in a conversation that it has no result for.

    Usually these are calls in the model call's own output. An agent that runs
    tools while a response is still arriving can record a part of the response,
    with its calls, before the last model event. The answers are in the order of
    their events.

    Args:
        model_event: The last model event of the conversation.
        messages: The model event's input and output.
        tool_events: The tool events recorded after the model event.
    """
    _, unanswered = _match_answers(messages)

    # A timeline has all tool spans with one ID, which a reused call ID can
    # give, in each one's place. This call's event is the first that is no
    # older than the model event.
    by_call: dict[str, ToolEvent] = {}
    for event in tool_events:
        known = by_call.get(event.id)
        if known is None or known.timestamp < model_event.timestamp:
            by_call[event.id] = event

    answers: list[_Answer] = []
    for event in by_call.values():
        call = unanswered.get(event.id)
        if call is not None and tool_event_has_result(event):
            result = tool_event_message(event)
            result.function = call.function
            result.id = event.message_id or f"{model_event.uuid}-{event.id}"
            answers.append(_Answer(call, result))
    return answers


def _same_answer(answer: _Answer, other: _Answer) -> bool:
    """Whether both are one result, under the same message ID or another.

    The tool call ID alone doesn't tell: some providers number calls from zero
    again in a new context.
    """
    if answer.result.id == other.result.id:
        return True
    return (
        answer.call is not None
        and other.call is not None
        and answer.call.id == other.call.id
        and answer.call.function == other.call.function
        and answer.call.arguments == other.call.arguments
        and answer.result.content == other.result.content
        and answer.result.error == other.result.error
    )


def tool_event_has_result(event: ToolEvent) -> bool:
    """Whether the event holds a result the model was, or would be, sent.

    No message was made for a tool that raised, or that was running when the run
    was stopped, for example by a time limit. An event with an empty result, no
    error and no `message_id` is taken as a call that was never answered:
    importers record those this way.
    """
    if event.pending:
        return False
    if event.failed and (event.error is None or event.message_id is None):
        return False
    return event.message_id is not None or event.error is not None or event.result != ""


def tool_event_message(event: ToolEvent) -> ChatMessageTool:
    """The tool message that holds a tool event's result."""
    content: str | list[Content]
    if isinstance(event.result, str):
        content = event.result
    elif isinstance(event.result, list):
        content = list(event.result)
    elif isinstance(event.result, (int, float)):
        content = str(event.result)
    else:
        content = [event.result]
    # Importers record a failed call's output as its result and as its error.
    # The message would show it twice, and the source's own message has no error.
    error = event.error
    if error is not None and error.message == content:
        error = None
    return ChatMessageTool(
        id=event.message_id,
        content=content,
        tool_call_id=event.id,
        function=event.function,
        error=error,
    )


class _TrimAlignment(NamedTuple):
    """How the conversation before a trim maps to the input after it."""

    end: int
    """The end of the conversation up to the last message the trim dropped."""

    kept: dict[int, int]
    """The index after the trim of each message the trim kept, by its index before."""


def _align_trim(before: list[ChatMessage], after: list[ChatMessage]) -> _TrimAlignment:
    """Align the conversation before a trim with the input after it, in order.

    Inspect's ``CompactionTrim`` keeps the system and input messages and a
    suffix of the rest, without results whose call it dropped. It can edit a
    message it keeps, under a new ID, and the agent adds messages after it.
    IDs do not name one message (older logs share one ID between messages with
    the same content). So from the end, each message after the trim is the
    latest unmatched message before it that it can be (``_same``), or was added.
    If a tool result after the trim matches nothing, though its call has a
    result before the trim, the trim adds nothing. (An agent that runs its own
    tools records no result for the last output's calls.)
    """
    prefix = next(
        (i for i, m in enumerate(after) if m.role != "system" and m.source != "input"),
        len(after),
    )
    if not any(message.source == "input" for message in after[:prefix]):
        prefix = next((i + 1 for i, m in enumerate(after) if m.role == "user"), 0)
    start = {i: i for i in range(min(prefix, len(before)))}
    kept = dict(start)
    results = {m.tool_call_id for m in after if isinstance(m, ChatMessageTool)}
    answered = {m.tool_call_id for m in before if isinstance(m, ChatMessageTool)}
    candidates = [
        i
        for i, m in enumerate(before[prefix:], prefix)
        if not isinstance(m, ChatMessageTool) or m.tool_call_id in results
    ]
    for after_index in range(len(after) - 1, prefix - 1, -1):
        message = after[after_index]
        if candidates and _same(before[candidates[-1]], message):
            kept[candidates.pop()] = after_index
        elif isinstance(message, ChatMessageTool) and message.tool_call_id in answered:
            return _TrimAlignment(0, start)
    dropped = [i for i in range(prefix, len(before)) if i not in kept]
    return _TrimAlignment(dropped[-1] + 1 if dropped else 0, kept)


def _same(before: ChatMessage, after: ChatMessage) -> bool:
    """Whether ``after`` can be ``before``, kept by a trim in some form.

    A tool result can be rewritten (Inspect moves images out of results). An
    assistant message can lose calls or their arguments (Inspect clears
    ``memory`` calls and removes orphaned ones), and its reasoning. A provider
    can merge a user message added after the trim into a kept one, joining
    their text with a newline.
    """
    match before, after:
        case ChatMessageTool(), ChatMessageTool():
            return before.tool_call_id == after.tool_call_id
        case ChatMessageAssistant(), ChatMessageAssistant():
            calls = {call.id for call in before.tool_calls or []}
            return before.text == after.text and all(
                call.id in calls for call in after.tool_calls or []
            )
        case ChatMessageUser(), ChatMessageUser() if after.metadata and (
            "combined_from" in after.metadata
        ):
            return before.text == after.text or (
                before.text != "" and after.text.startswith(f"{before.text}\n")
            )
        case _:
            return before.role == after.role and before.text == after.text
