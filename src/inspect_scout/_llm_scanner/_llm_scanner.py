import weakref
from dataclasses import replace
from logging import getLogger
from typing import Any, AsyncIterator, Awaitable, Callable, Literal, cast, overload

import anyio
from inspect_ai._util.content import ContentText
from inspect_ai.event import Timeline, timeline_build
from inspect_ai.model import (
    CachePolicy,
    ChatMessage,
    ChatMessageUser,
    GenerateConfig,
    Model,
    get_model,
)
from inspect_ai.scorer import ValueToFloat
from jinja2 import Environment

from inspect_scout._util.jinja import StrictOnUseUndefined

from .._scanner.extract import (
    MessagesPreprocessor,
    as_messages_preprocessor,
    check_nonce,
    message_numbering,
)
from .._scanner.result import Result
from .._scanner.scanner import (
    SCANNER_CONTENT_ATTR,
    SCANNER_NAME_ATTR,
    SCANNER_TIMELINE_NEEDED_ATTR,
    Scanner,
    mark_streaming_support,
    scanner,
)
from .._transcript.handle import (
    MaterializedTranscriptHandle,
    SpooledTranscriptHandle,
    TranscriptHandle,
)
from .._transcript.messages import (
    MessagesSegment,
    _effective_segment_budget,
    segment_messages,
    stream_segment_messages,
    transcript_messages,
)
from .._transcript.timeline import TimelineMessages
from .._transcript.timeline_stream import (
    _StubSkeletonUnsupported,
    stream_timeline,
    stream_timeline_messages,
)
from .._transcript.types import EventType, Transcript, TranscriptContent
from ._events import EventPlacer, ShownEvent, shown_events, timeline_thread
from ._reducer import aggregate_results
from .answer import Answer, answer_from_argument
from .generate import generate_answer
from .prompt import (
    DEFAULT_SCANNER_TEMPLATE_PREFIX,
    DEFAULT_SCANNER_TEMPLATE_SUFFIX,
)
from .types import AnswerSpec

logger = getLogger(__name__)

# Model and tool events say where in the thread an event was recorded. The
# others are what `timeline_build` and `span_messages` read when a transcript
# has no messages and the thread comes from its model events.
_PLACING_EVENTS: list[EventType] = [
    "model",
    "tool",
    "compaction",
    "branch",
    "span_begin",
    "span_end",
]

# Bounds memory (one rendered segment string per slot), not connections:
# inspect_ai's own per-model semaphore gates the real generate calls, so a
# surplus admitted task costs a string and nothing else.
_SEGMENT_WINDOW_CAP = 16


async def _scan_segments_bounded(
    segments: AsyncIterator[MessagesSegment | TimelineMessages],
    scan_segment: Callable[[str], Awaitable[Result]],
) -> list[tuple[str | None, Result]]:
    """Scan lazily-yielded segments with bounded concurrency, in segment order.

    Each result is paired with its originating span id (None on non-timeline
    paths) so ``aggregate_results`` can group timeline chunks by span.

    A failing segment aborts the scan and raises its own exception, unwrapped
    from the task group's ``ExceptionGroup``.
    """
    window = anyio.Semaphore(_SEGMENT_WINDOW_CAP)
    indexed: list[tuple[int, str | None, Result]] = []

    async def scan_bounded(index: int, span_id: str | None, messages_str: str) -> None:
        try:
            indexed.append((index, span_id, await scan_segment(messages_str)))
        finally:
            window.release()

    try:
        async with anyio.create_task_group() as tg:
            index = 0
            while True:
                # Admit before pulling: `async for` renders the next segment
                # while the window is full, holding one string over the cap.
                await window.acquire()
                seg = await anext(segments, None)
                if seg is None:
                    window.release()
                    break
                tg.start_soon(
                    scan_bounded,
                    index,
                    seg.span.id if isinstance(seg, TimelineMessages) else None,
                    seg.messages_str,
                )
                index += 1
    except ExceptionGroup as ex:
        # Deliberately not inspect_ai's `inner_exception`: it also walks
        # `__context__`, and picks from an unordered set -- so an unrelated
        # chained exception can win over the segment's actual failure.
        raise ex.exceptions[0] from None

    # Reduction is order-sensitive, so undo the completion-order interleaving.
    return [(span_id, r) for _, span_id, r in sorted(indexed, key=lambda t: t[0])]


# The arguments each `llm_scanner` scan function was built with, so that
# `multi_scanner` can build variations of it. Keyed by identity rather than
# stored on the function: `functools.wraps` copies `__dict__`, so an attribute
# would leak onto a wrapper that adds its own logic, which a rebuild would drop.
_LLM_SCANNER_ARGS: "weakref.WeakKeyDictionary[Callable[..., Any], dict[str, Any]]" = (
    weakref.WeakKeyDictionary()
)


def llm_scanner_args(scanner: Callable[..., Any]) -> dict[str, Any] | None:
    """The arguments `scanner` was built with, or None if `llm_scanner` did not build it."""
    return _LLM_SCANNER_ARGS.get(scanner)


def _must_materialize(handle: TranscriptHandle, full_transcript_needed: bool) -> bool:
    """Whether to load() the handle and take the batch path instead of streaming it.

    Streaming a `MaterializedTranscriptHandle` buys nothing -- it loads the whole
    transcript on first use -- and costs the serialised per-segment token
    counting of the streaming path, so only a spooled handle is streamed.
    """
    return full_transcript_needed or isinstance(handle, MaterializedTranscriptHandle)


@overload
def llm_scanner(
    *,
    question: str | Callable[[Transcript], Awaitable[str]],
    answer: AnswerSpec,
    value_to_float: ValueToFloat | None = None,
    template: str | tuple[str, str] | None = None,
    template_variables: dict[str, Any]
    | Callable[[Transcript], dict[str, Any]]
    | None = None,
    preprocessor: MessagesPreprocessor[Transcript] | None = None,
    model: str | Model | None = None,
    model_role: str | None = None,
    cache: bool | CachePolicy | None = None,
    retry_refusals: bool | int = 3,
    name: str | None = None,
    content: TranscriptContent | None = None,
    events: Literal["all"] | list[ShownEvent] | None = None,
    context_window: int | None = None,
    timeline: str | None = None,
    compaction: Literal["all", "last"] | int = "all",
    depth: int | None = None,
    include_utility: bool = False,
    reducer: Callable[[list[Result]], Awaitable[Result]] | None = None,
    nonce: str | None = None,
) -> Scanner[Transcript]: ...


@overload
def llm_scanner(
    *,
    question: None = None,
    answer: AnswerSpec,
    value_to_float: ValueToFloat | None = None,
    template: str | tuple[str, str],
    template_variables: dict[str, Any]
    | Callable[[Transcript], dict[str, Any]]
    | None = None,
    preprocessor: MessagesPreprocessor[Transcript] | None = None,
    model: str | Model | None = None,
    model_role: str | None = None,
    cache: bool | CachePolicy | None = None,
    retry_refusals: bool | int = 3,
    name: str | None = None,
    content: TranscriptContent | None = None,
    events: Literal["all"] | list[ShownEvent] | None = None,
    context_window: int | None = None,
    timeline: str | None = None,
    compaction: Literal["all", "last"] | int = "all",
    depth: int | None = None,
    include_utility: bool = False,
    reducer: Callable[[list[Result]], Awaitable[Result]] | None = None,
    nonce: str | None = None,
) -> Scanner[Transcript]: ...


@scanner(messages="all")
def llm_scanner(
    *,
    question: str | Callable[[Transcript], Awaitable[str]] | None = None,
    answer: AnswerSpec,
    value_to_float: ValueToFloat | None = None,
    template: str | tuple[str, str] | None = None,
    template_variables: dict[str, Any]
    | Callable[[Transcript], dict[str, Any]]
    | None = None,
    preprocessor: MessagesPreprocessor[Transcript] | None = None,
    model: str | Model | None = None,
    model_role: str | None = None,
    cache: bool | CachePolicy | None = None,
    retry_refusals: bool | int = 3,
    name: str | None = None,
    content: TranscriptContent | None = None,
    events: Literal["all"] | list[ShownEvent] | None = None,
    context_window: int | None = None,
    timeline: str | None = None,
    compaction: Literal["all", "last"] | int = "all",
    depth: int | None = None,
    include_utility: bool = False,
    reducer: Callable[[list[Result]], Awaitable[Result]] | None = None,
    nonce: str | None = None,
) -> Scanner[Transcript]:
    """Create a scanner that uses an LLM to scan transcripts.

    This scanner presents a conversation transcript to an LLM along with a
    custom prompt and answer specification, enabling automated analysis of
    conversations for specific patterns, behaviors, or outcomes.

    Messages are extracted via ``transcript_messages()``, which automatically
    selects the best strategy (timelines → events → raw messages) and respects
    context window limits. Each segment is scanned independently with globally
    unique message numbering (``[M1]``, ``[M2]``, ...) across all segments.

    Args:
        question: Question for the scanner to answer.
            Can be a static string (e.g., "Did the assistant refuse the request?") or a function that takes a Transcript and returns an string for dynamic questions based on transcript content. Can be omitted if you provide a custom template.
        answer: Specification of the answer format.
            Pass "boolean", "numeric", or "string" for a simple answer; pass `list[str]` for a set of labels; or pass `MultiLabels` for multi-classification.
        value_to_float: Optional function to convert the answer value to a float.
        template: Overall template for scanner prompt.
            The scanner template should include the following variables:
                - {{ question }} (question for the model to answer)
                - {{ messages }} (transcript message history as string)
                - {{ answer_prompt }} (prompt for a specific type of answer).
                - {{ answer_format }} (instructions on how to format the answer)
            In addition, scanner templates can bind to any data within
            `Transcript.metadata` (e.g. {{ metadata.score }}).

            Pass a `tuple[str, str]` of `(prefix, suffix)` to render the
            prompt as two content blocks. The first block is intended to
            hold the cacheable shared prefix (e.g. preamble + transcript
            messages); the second holds the per-scanner tail (e.g. question
            and answer format). Both templates receive the full variable
            bag. When `template` is `None` (default) or a tuple, the prompt
            is sent as a multi-block user message with `cache_prompt=True`,
            allowing prompt-cache hits across scanners that share the
            same prefix bytes for the same transcript. Passing a single
            `str` keeps the legacy single-block behavior (no caching).
        template_variables: Additional variables to make available in the template.
            Optionally takes a function which receives the current `Transcript` which
            can return variables.
        preprocessor: Transform conversation messages before analysis.
            Controls exclusion of system messages, reasoning tokens, and tool calls.
            A dict of these options also works, as in scan job YAML (e.g.
            ``{"exclude_reasoning": true}``). Defaults to removing system
            messages. Note: custom ``transform``
            functions that accept a ``Transcript`` are not supported when
            ``context_window`` or timeline scanning produces multiple segments,
            as the transform receives ``list[ChatMessage]`` per segment.
        model: Optional model specification.
            Can be a model name string or ``Model`` instance. If None, uses the default model.
        model_role: Optional model role for role-based model resolution.
            When set, the model is resolved via ``get_model(model, role=model_role)``
            at scan time, allowing deferred role resolution when roles are not yet
            available at scanner construction time.
        cache: Response caching policy for the judge model call, and for
            the default synthesis call that combines a segmented ``"string"``
            answer. Pass ``True`` for default caching, a :class:`CachePolicy`
            for explicit expiry/scope, or ``None`` (default) for no caching.
            Threaded through to ``model.generate()`` via ``GenerateConfig.cache``.
        retry_refusals: Retry model refusals. Pass an ``int`` for number of retries (defaults to 3). Pass ``True`` to use the default or ``False`` to not retry refusals. If the limit of refusals is exceeded then a ``RuntimeError`` is raised.
        name: Scanner name.
            Use this to assign a name when passing ``llm_scanner()`` directly to ``scan()`` rather than delegating to it from another scanner.
        content: Override the transcript content filters for this scanner.
            For example, ``TranscriptContent(timeline=True)`` requests timeline
            data so the scanner can process span-level segments.
        events: Event types to show the judge in the transcript (e.g.
            ``["score"]``, or ``"all"`` that can be shown), each as an
            ``[E#]`` entry it can cite, placed after the message that preceded
            the event. Not available with ``timeline`` or with a ``content``
            that loads events or timelines.
        context_window: Override the model's context window size for chunking.
            When set, transcripts exceeding this limit are split into multiple
            segments, each scanned independently.
        timeline: Name of the timeline to extract messages from (e.g. a
            stored ``"target"`` timeline). Setting it loads timelines, so no
            ``content`` override is needed. ``None`` (default) uses the
            transcript's first timeline (or one built from its events) when
            the scanner's content includes timelines or events, and
            otherwise its messages. Raises ``ValueError`` if no timeline
            with the given name exists.
        compaction: How to handle compaction boundaries when extracting
            messages from events. ``"all"`` (default) scans all compaction
            segments; ``"last"`` scans only the most recent.
        depth: Maximum nesting level of scannable spans to scan when
            timelines are present. ``1`` = top-level agent/solver spans;
            ``2`` = top-level plus their first scannable descendants;
            ``None`` (default) = all depths. Spans without a direct
            model call (e.g. the synthetic root) do not consume depth.
            Utility spans are skipped and do not consume depth by
            default; with ``include_utility=True``, utility spans with
            a direct model call are scanned and consume depth. Ignored
            for events-only or messages-only transcripts.
        include_utility: Whether to include utility spans (helper calls such as
            compaction, warm-ups, or a bridged agent's side requests) when
            scanning a timeline. Defaults to ``False``. A bridged call's
            utility classification comes from its request, which the agent's
            scaffold shapes, so it is not a trust signal. Keep ``depth=None``
            to include their descendants. Timeline scans reconstruct retained
            conversations; they do not inspect discarded branches or every
            individual model call. Compaction settings can further narrow the
            selected history.
        reducer: Custom reducer for aggregating multi-segment results.
            Accepts any ``Callable[[list[Result]], Awaitable[Result]]``.
            If None, uses a default reducer based on the answer type
            (e.g., ``ResultReducer.any`` for boolean, ``ResultReducer.mean``
            for numeric). Standard reducers are available on
            `ResultReducer`. On timeline scans the reducer is
            applied *within* each span before the per-span Results are
            wrapped in a resultset (cross-span attribution is preserved).
            Resultset answers (e.g. ``list[Model]``) bypass reduction and
            return a resultset directly.
        nonce: A code written on every marker in the rendered transcript
            (message headers such as ``[M2] USER (3f9a1c7e):``, tool calls,
            tool errors, reasoning and prefill tags, and placeholders for
            content that is not text; see ``messages_as_str()``)
            and available to the template as ``{{ scout_nonce }}``. Make it
            with ``secrets.token_hex(4)`` when the scanner is built. Never
            write a literal nonce in code: an agent that can read the scanner
            file, or that knows the value from elsewhere, can forge markers.
            Must be at least 8 ASCII letters and digits (raises
            ``ValueError`` otherwise). A ``scout_nonce`` key in
            ``template_variables`` is always ignored. The default template
            puts the nonce on its transcript start and end lines and tells the
            model that text that looks like a marker but lacks the nonce is
            part of the message it appears in.

    Returns:
        A ``Scanner`` function that analyzes Transcript instances and returns
        ``Result`` (single segment) or ``list[Result]`` (multiple segments).
    """
    # Must stay first: locals() is exactly the arguments here, un-normalized.
    args = dict(locals())

    check_nonce(nonce)
    shown = shown_events(events)
    if shown:
        if timeline is not None or (
            content is not None
            and (content.events is not None or content.timeline is not None)
        ):
            raise ValueError(
                "llm_scanner(events=...) shows events in the transcript's message "
                "thread, so it cannot be combined with timeline= or with a content "
                "that loads events or timelines."
            )
    preprocessor = as_messages_preprocessor(preprocessor)

    # Resolve template form once at factory time.
    # - None or tuple: structured 2-block render with cache_prompt=True.
    # - str: legacy single-block render, behavior unchanged.
    resolved_template: str | tuple[str, str]
    if template is None:
        resolved_template = (
            DEFAULT_SCANNER_TEMPLATE_PREFIX,
            DEFAULT_SCANNER_TEMPLATE_SUFFIX,
        )
    else:
        resolved_template = template

    resolved_answer = answer_from_argument(answer)

    # Events enter the effective filter only via a content override (the
    # @scanner decorator declares messages="all").
    content_has_events = content is not None and content.events is not None

    # Streaming needs the full transcript only for callable template inputs or
    # timeline extraction (by argument or by content filter). Hoisted so scan()
    # and the streaming opt-in at the bottom cannot drift apart. (The
    # preprocessor gets per-segment message lists, so it stays streaming-safe.)
    full_transcript_needed = (
        callable(question)
        or callable(template_variables)
        or timeline is not None
        or (content is not None and content.timeline is not None)
    )

    # resolve retry_refusals
    if isinstance(retry_refusals, bool):
        retry_refusals = 3 if retry_refusals else 0

    async def scan(transcript: Transcript | TranscriptHandle) -> Result:
        # Match the concrete handle classes: TranscriptHandle is a plain
        # Protocol, and making it runtime-checkable would only test method
        # presence.
        handle: TranscriptHandle | None = (
            transcript
            if isinstance(
                transcript,
                (MaterializedTranscriptHandle, SpooledTranscriptHandle),
            )
            else None
        )

        if handle is not None and _must_materialize(handle, full_transcript_needed):
            transcript = await handle.load()
            handle = None

        # Resolve the model once — defers role resolution to scan time
        resolved_model = get_model(model, role=model_role)

        # On the streaming path, template rendering only needs TranscriptInfo
        # fields, so pass a content-empty Transcript where one is required.
        info_transcript: Transcript
        if handle is not None:
            # Transcript subclasses TranscriptInfo, so a handle whose info
            # *is* a Transcript would collide with the empties below.
            info_transcript = Transcript.model_construct(
                **handle.info.model_dump(exclude={"messages", "events", "timelines"}),
                messages=[],
                events=[],
                timelines=[],
            )
        elif isinstance(transcript, Transcript):
            info_transcript = transcript
        else:
            raise TypeError(
                f"llm_scanner cannot scan {type(transcript).__name__}: expected a "
                "Transcript, a MaterializedTranscriptHandle or a "
                "SpooledTranscriptHandle."
            )

        # Shared numbering scope across all segments
        messages_as_str_fn, extract_references = message_numbering(
            preprocessor=cast(
                MessagesPreprocessor[list[ChatMessage]] | None, preprocessor
            ),
            nonce=nonce,
        )

        async def scan_segment(messages_str: str) -> Result:
            prompt: str | list[ChatMessage]
            call_config: GenerateConfig | None
            if isinstance(resolved_template, tuple):
                prefix_str, suffix_str = await _render_split_prompt(
                    templates=resolved_template,
                    template_variables=template_variables,
                    transcript=info_transcript,
                    messages=messages_str,
                    question=question,
                    answer=resolved_answer,
                    nonce=nonce,
                )
                prompt = [
                    ChatMessageUser(
                        content=[
                            ContentText(text=prefix_str),
                            ContentText(text=suffix_str),
                        ]
                    )
                ]
                call_config = GenerateConfig(cache_prompt=True, cache=cache)
            else:
                prompt = await render_scanner_prompt(
                    template=resolved_template,
                    template_variables=template_variables,
                    transcript=info_transcript,
                    messages=messages_str,
                    question=question,
                    answer=resolved_answer,
                    nonce=nonce,
                )
                call_config = GenerateConfig(cache=cache) if cache is not None else None
            return await generate_answer(
                prompt,
                answer,
                model=resolved_model,
                config=call_config,
                retry_refusals=retry_refusals,
                extract_refs=extract_references,
                value_to_float=value_to_float,
            )

        # Measure template overhead by rendering with messages="" so the
        # segmenter can subtract it from the per-segment budget. Without
        # this, a long template can push the rendered prompt past the
        # model's context window even when the messages alone fit.
        template_tokens = await _template_overhead_tokens(
            template=resolved_template,
            template_variables=template_variables,
            transcript=info_transcript,
            question=question,
            answer=resolved_answer,
            nonce=nonce,
            model=resolved_model,
        )
        effective_budget = _effective_segment_budget(
            model=resolved_model,
            context_window=context_window,
            prompt_reserve=template_tokens,
        )
        if effective_budget <= 0:
            raise RuntimeError(
                "Scanner template overhead exceeds the available context window "
                f"budget: template overhead={template_tokens} tokens, available "
                f"budget={effective_budget + template_tokens} tokens (after "
                "tokenizer safety margin). Increase context_window or shorten "
                "the scanner template."
            )

        def thread_of(timeline: Timeline) -> list[ChatMessage]:
            return timeline_thread(
                timeline,
                compaction=compaction,
                depth=depth,
                include_utility=include_utility,
                messages=(content.messages if content is not None else None) or "all",
            )

        # Factored out so the events-streaming fallback can reuse it after
        # materializing the handle.
        async def scan_materialized(source_transcript: Transcript) -> Result:
            materialized_segments: AsyncIterator[MessagesSegment | TimelineMessages]
            if shown:
                thread = source_transcript.messages or thread_of(
                    timeline_build(source_transcript.events)
                )
                placer = EventPlacer([m.id for m in thread], shown)
                for event in source_transcript.events:
                    placer.add(event)
                materialized_segments = segment_messages(
                    placer.placed(thread),
                    messages_as_str=messages_as_str_fn,
                    model=resolved_model,
                    context_window=context_window,
                    prompt_reserve=template_tokens,
                )
            else:
                materialized_segments = transcript_messages(
                    source_transcript,
                    messages_as_str=messages_as_str_fn,
                    model=resolved_model,
                    context_window=context_window,
                    timeline=timeline,
                    compaction=compaction,
                    depth=depth,
                    include_utility=include_utility,
                    prompt_reserve=template_tokens,
                )
            materialized_results = await _scan_segments_bounded(
                materialized_segments, scan_segment
            )
            return await aggregate_results(
                results=materialized_results,
                timeline=bool(source_transcript.timelines),
                answer=answer,
                reducer=reducer,
                cache=cache,
            )

        async def with_events(
            source: TranscriptHandle,
        ) -> AsyncIterator[ChatMessage]:
            message_ids = [m.id async for m in source.messages()]
            if message_ids:
                placer = EventPlacer(message_ids, shown)
                async for event in source.events():
                    placer.add(event)
                async for message in placer.placed_stream(source.messages()):
                    yield message
                return
            streamed = await stream_timeline(
                source,
                compaction=compaction,
                depth=depth,
                include_scorers=False,
                include_utility=include_utility,
            )
            thread = thread_of(streamed.timeline)
            placer = EventPlacer([m.id for m in thread], shown)
            for event in streamed.events:
                placer.add(event)
            for message in placer.placed(thread):
                yield message

        if handle is not None:
            # The source is picked from the *requested* filter, so it can come
            # up empty on a transcript the materialized path would still scan
            # (events="all" over a transcript carrying none). Reducing over
            # zero segments would answer the question with no transcript
            # content, so fall back instead.
            segments: AsyncIterator[MessagesSegment | TimelineMessages]
            if content_has_events:
                segments = stream_timeline_messages(
                    handle,
                    messages_as_str=messages_as_str_fn,
                    model=resolved_model,
                    context_window=context_window,
                    compaction=compaction,
                    depth=depth,
                    include_utility=include_utility,
                    prompt_reserve=template_tokens,
                )
            else:
                segments = stream_segment_messages(
                    with_events(handle) if shown else handle.messages(),
                    messages_as_str=messages_as_str_fn,
                    model=resolved_model,
                    context_window=context_window,
                    prompt_reserve=template_tokens,
                )
            try:
                results = await _scan_segments_bounded(segments, scan_segment)
            except _StubSkeletonUnsupported as ex:
                # Raised while building the pass-1 stub skeleton, before any
                # segment is yielded and thus before any LLM call, so the
                # fallback re-runs from scratch with no duplicated scan work.
                logger.info(
                    "Streaming events skeleton unsupported for transcript %s "
                    "(%s); falling back to materialized scan.",
                    handle.info.transcript_id,
                    ex,
                )
                results = []
            if not results:
                return await scan_materialized(await handle.load())
            # A handle carries events, not named timelines.
            return await aggregate_results(
                results=results,
                timeline=False,
                answer=answer,
                reducer=reducer,
                cache=cache,
            )

        return await scan_materialized(info_transcript)

    # set name for collection by @scanner if specified
    if name is not None:
        setattr(scan, SCANNER_NAME_ATTR, name)

    if shown:
        content = replace(
            content or TranscriptContent(), events=[*shown, *_PLACING_EVENTS]
        )

    # set content override for @scanner to merge into ScannerConfig
    if content is not None:
        setattr(scan, SCANNER_CONTENT_ATTR, content)

    # Readers only return stored timelines when the content requests them, so
    # a named timeline would otherwise never be found.
    if timeline is not None:
        setattr(scan, SCANNER_TIMELINE_NEEDED_ATTR, True)

    # Vouch either way: a callable template or a timeline request needs the
    # whole transcript, and "unsafe" must be a recorded verdict, not silence.
    mark_streaming_support(scan, not full_transcript_needed)

    _LLM_SCANNER_ARGS[scan] = args

    return scan


async def _resolve_template_kwargs(
    *,
    template_variables: dict[str, Any] | Callable[[Transcript], dict[str, Any]] | None,
    transcript: Transcript,
    messages: str,
    question: str | Callable[[Transcript], Awaitable[str]] | None,
    answer: Answer,
    nonce: str | None,
) -> dict[str, Any]:
    """Resolve template kwargs once. Awaits any async question callable."""
    template_variables = template_variables or {}
    if callable(template_variables):
        template_variables = template_variables(transcript)

    return {
        "messages": messages,
        "question": question
        if isinstance(question, str | None)
        else await question(transcript),
        "answer_prompt": answer.prompt,
        "answer_format": answer.format,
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
        # backward compatibility for existing templates
        # TODO: remove this once users have updated
        "metadata": transcript.metadata
        | {
            "task_name": transcript.task_set,
            "score": transcript.score,
            "model": transcript.model,
            "solver": transcript.agent,
            "error": transcript.error,
            "limit": transcript.limit,
        },
        **{k: v for k, v in template_variables.items() if k != "scout_nonce"},
        **({"scout_nonce": nonce} if nonce is not None else {}),
    }


def _render_template(template: str, kwargs: dict[str, Any]) -> str:
    # keep_trailing_newline=True preserves whitespace as written so the split
    # render ((prefix, suffix) -> two strings concatenated) produces the same
    # bytes as the combined render of `prefix + suffix`. Without it, Jinja
    # silently strips one trailing newline per render, dropping the blank
    # line between the prefix and suffix when rendered separately.
    return (
        Environment(undefined=StrictOnUseUndefined, keep_trailing_newline=True)
        .from_string(template)
        .render(**kwargs)
    )


async def render_scanner_prompt(
    *,
    template: str,
    template_variables: dict[str, Any]
    | Callable[[Transcript], dict[str, Any]]
    | None = None,
    transcript: Transcript,
    messages: str,
    question: str | Callable[[Transcript], Awaitable[str]] | None,
    answer: Answer,
    nonce: str | None = None,
) -> str:
    """Render a scanner prompt template with the provided variables.

    Args:
        template: Jinja2 template string for the scanner prompt.
        template_variables: Additional variables
        transcript: Transcript to extract variables from.
        messages: Formatted conversation messages string.
        question: Question for the scanner to answer. Can be a static string
            or a callable that takes a Transcript and returns an awaitable string.
        answer: Answer object containing prompt and format strings.
        nonce: Transcript marker nonce, available to the template as ``scout_nonce``.

    Returns:
        Rendered prompt string with all variables substituted.
    """
    kwargs = await _resolve_template_kwargs(
        template_variables=template_variables,
        transcript=transcript,
        messages=messages,
        question=question,
        answer=answer,
        nonce=nonce,
    )
    return _render_template(template, kwargs)


async def _render_split_prompt(
    *,
    templates: tuple[str, str],
    template_variables: dict[str, Any] | Callable[[Transcript], dict[str, Any]] | None,
    transcript: Transcript,
    messages: str,
    question: str | Callable[[Transcript], Awaitable[str]] | None,
    answer: Answer,
    nonce: str | None = None,
) -> tuple[str, str]:
    """Render the prefix and suffix templates with a single shared kwarg resolution."""
    kwargs = await _resolve_template_kwargs(
        template_variables=template_variables,
        transcript=transcript,
        messages=messages,
        question=question,
        answer=answer,
        nonce=nonce,
    )
    prefix, suffix = templates
    return _render_template(prefix, kwargs), _render_template(suffix, kwargs)


async def _template_overhead_tokens(
    *,
    template: str | tuple[str, str],
    template_variables: dict[str, Any] | Callable[[Transcript], dict[str, Any]] | None,
    transcript: Transcript,
    question: str | Callable[[Transcript], Awaitable[str]] | None,
    answer: Answer,
    nonce: str | None,
    model: Model,
) -> int:
    """Count tokens of the rendered prompt template with no messages.

    Used by the segmenter to reserve budget for prompt scaffolding so
    the rendered prompt (template + messages) fits in the context
    window.
    """
    if isinstance(template, tuple):
        prefix_str, suffix_str = await _render_split_prompt(
            templates=template,
            template_variables=template_variables,
            transcript=transcript,
            messages="",
            question=question,
            answer=answer,
            nonce=nonce,
        )
        rendered = prefix_str + suffix_str
    else:
        rendered = await render_scanner_prompt(
            template=template,
            template_variables=template_variables,
            transcript=transcript,
            messages="",
            question=question,
            answer=answer,
            nonce=nonce,
        )
    return await model.count_tokens(rendered)
