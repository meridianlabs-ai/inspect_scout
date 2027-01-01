"""Result aggregation for multi-segment scanning.

Provides :class:`ResultReducer` with standard reducers (mean, any, union, etc.)
and a factory for LLM-based reduction, plus helpers for default reducer
dispatch and resultset detection.
"""

import builtins
import statistics
from collections import Counter
from collections.abc import Awaitable, Callable, Hashable
from functools import partial
from typing import NamedTuple, cast, get_args, get_origin

from inspect_ai._util.json import jsonable_python
from inspect_ai.model import (
    CachePolicy,
    ChatMessage,
    ChatMessageSystem,
    ChatMessageUser,
    GenerateConfig,
    Model,
)
from pydantic import BaseModel, JsonValue

from .._scanner.result import Reference, Result, as_resultset
from .generate import generate_answer
from .types import AnswerMultiLabel, AnswerSpec, AnswerStructured


def _numeric_values(results: list[Result]) -> list[float]:
    """Extract numeric values from results, skipping non-numeric."""
    values: list[float] = []
    for r in results:
        if isinstance(r.value, int | float) and not isinstance(r.value, bool):
            values.append(float(r.value))
    return values


def _merge_explanations(results: list[Result], heading: str = "Segment") -> str | None:
    """Concatenate non-None explanations under numbered headings."""
    parts: list[str] = []
    for i, r in enumerate(results):
        if r.explanation is not None:
            parts.append(f"[{heading} {i + 1}]\n{r.explanation}")
    return "\n\n".join(parts) if parts else None


def _merge_metadata(results: list[Result]) -> dict[str, object] | None:
    """Shallow-merge all metadata dicts (later segments override)."""
    merged: dict[str, object] = {}
    for r in results:
        if r.metadata is not None:
            merged.update(r.metadata)
    return merged if merged else None


def _merge_references(results: list[Result]) -> list[Reference]:
    """Combine all references, deduplicated by (type, id)."""
    seen: set[tuple[str, str]] = set()
    refs: list[Reference] = []
    for r in results:
        for ref in r.references:
            key = (ref.type, ref.id)
            if key not in seen:
                seen.add(key)
                refs.append(ref)
    return refs


class _Reduced(NamedTuple):
    """What a reducer computed, before the Result is assembled around it."""

    value: JsonValue
    answer: str | None
    winner: int | None = None
    """Index of the input whose value won, for reducers that pick one."""
    parsed: bool | None = None
    """The boolean answer behind a converted ``value``, if there was one."""


def _build_result(results: list[Result], reduced: _Reduced) -> Result:
    """Build a reduced Result with merged auxiliary fields."""
    return Result(
        value=reduced.value,
        answer=reduced.answer,
        parsed=reduced.parsed,
        explanation=_merge_explanations(results),
        metadata=_merge_metadata(results),
        references=_merge_references(results),
    )


_NOTHING = _Reduced(value=None, answer=None)


def _numeric(
    results: list[Result], compute: Callable[[list[float]], float]
) -> _Reduced:
    values = _numeric_values(results)
    if not values:
        return _NOTHING
    computed = compute(values)
    return _Reduced(value=computed, answer=str(computed))


def _ballot(value: JsonValue) -> Hashable:
    """What a value votes for.

    Equal numbers are the same vote (``1`` and ``1.0``), as is a list of
    labels in any order. Values of different types are never the same vote.
    """
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int | float):
        return ("number", float(value))
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return ("labels", tuple(sorted(cast(list[str], value))))
    return (type(value).__name__, str(value))


def _vote(results: list[Result], *, strict: bool) -> _Reduced:
    """Pick the most common value, ties to the first.

    A ``None`` value is never a candidate.

    Args:
        results: Results to count.
        strict: Require more than half of all results, ``None`` ones included.
    """
    counts = Counter(_ballot(r.value) for r in results if r.value is not None)
    top = builtins.max(counts.values(), default=0)
    if top == 0 or (strict and top * 2 <= len(results)):
        return _NOTHING

    winner = next(
        i
        for i, r in enumerate(results)
        if r.value is not None and counts[_ballot(r.value)] == top
    )
    selected = results[winner]
    return _Reduced(
        value=selected.value,
        answer=selected.answer,
        winner=winner,
        parsed=selected.parsed if isinstance(selected.parsed, bool) else None,
    )


def _list_values(results: list[Result]) -> list[list[str]]:
    return [
        [str(item) for item in r.value] for r in results if isinstance(r.value, list)
    ]


def _union(results: list[Result]) -> _Reduced:
    combined = dict.fromkeys(item for value in _list_values(results) for item in value)
    return _Reduced(value=list(combined), answer=", ".join(combined) or None)


def _intersection(results: list[Result]) -> _Reduced:
    values = _list_values(results)
    common = [
        item
        for item in dict.fromkeys(values[0] if values else [])
        if builtins.all(item in value for value in values)
    ]
    return _Reduced(value=list(common), answer=", ".join(common) or None)


def _any(results: list[Result]) -> _Reduced:
    selected: Result | None = None
    value = False
    for result in results:
        # Conversion can map True to any float, including zero. Use the
        # parsed answer when available rather than the converted score.
        boolean = result.parsed if isinstance(result.parsed, bool) else result.value
        if isinstance(boolean, bool):
            # A failed parse's fallback must not replace a converted No.
            if boolean or selected is None or isinstance(result.parsed, bool):
                selected = result
            value = boolean
            if value:
                break
    return _Reduced(
        value=selected.value if selected is not None else False,
        answer="Yes" if value else "No",
        parsed=value
        if selected is not None and isinstance(selected.parsed, bool)
        else None,
    )


def _all(results: list[Result]) -> _Reduced:
    selected: Result | None = None
    value = True
    for result in results:
        boolean = result.parsed if isinstance(result.parsed, bool) else result.value
        if not isinstance(boolean, bool):
            continue
        if not boolean:
            # The first No decides. A parsed No replaces a failed parse's fallback.
            if value or (
                isinstance(result.parsed, bool)
                and selected is not None
                and not isinstance(selected.parsed, bool)
            ):
                selected = result
            value = False
        elif value and (
            selected is None
            or (
                isinstance(result.parsed, bool)
                and not isinstance(selected.parsed, bool)
            )
        ):
            selected = result
    if selected is None:
        return _Reduced(value=False, answer="No")
    return _Reduced(
        value=selected.value,
        answer="Yes" if value else "No",
        parsed=value if isinstance(selected.parsed, bool) else None,
    )


PANEL_REDUCERS: dict[str, Callable[[list[Result]], _Reduced]] = {
    "majority": partial(_vote, strict=True),
    "mode": partial(_vote, strict=False),
    "mean": partial(_numeric, compute=statistics.mean),
    "median": partial(_numeric, compute=statistics.median),
    "max": partial(_numeric, compute=builtins.max),
    "min": partial(_numeric, compute=builtins.min),
    "union": _union,
    "intersection": _intersection,
    "any": _any,
    "all": _all,
}
"""The reducers `multi_scanner` accepts by name."""


class ResultReducer:
    """Standard reducers for aggregating multi-segment scan results.

    Each static method is an async reducer with signature
    ``(list[Result]) -> Result``. The :meth:`llm` factory returns a
    reducer that uses an LLM to synthesize results.
    """

    @staticmethod
    async def mean(results: list[Result]) -> Result:
        """Arithmetic mean of numeric values (``None`` if there are none)."""
        return _build_result(results, _numeric(results, statistics.mean))

    @staticmethod
    async def median(results: list[Result]) -> Result:
        """Median of numeric values (``None`` if there are none)."""
        return _build_result(results, _numeric(results, statistics.median))

    @staticmethod
    async def mode(results: list[Result]) -> Result:
        """Most common value, of any type.

        Results whose ``value`` is ``None`` do not vote. Ties go to the
        value that appears first. The ``answer`` is taken from the first
        result with the winning value. ``None`` if no result has a value.
        """
        return _build_result(results, _vote(results, strict=False))

    @staticmethod
    async def max(results: list[Result]) -> Result:
        """Maximum of numeric values (``None`` if there are none)."""
        return _build_result(results, _numeric(results, builtins.max))

    @staticmethod
    async def min(results: list[Result]) -> Result:
        """Minimum of numeric values (``None`` if there are none)."""
        return _build_result(results, _numeric(results, builtins.min))

    @staticmethod
    async def any(results: list[Result]) -> Result:
        """Boolean OR, preserving the selected answer's numeric conversion."""
        return _build_result(results, _any(results))

    @staticmethod
    async def all(results: list[Result]) -> Result:
        """Boolean AND, preserving the selected answer's numeric conversion.

        Results without a boolean answer are left out. ``False`` if no
        result has one.
        """
        return _build_result(results, _all(results))

    @staticmethod
    async def union(results: list[Result]) -> Result:
        """Union of list values, deduplicated, preserving order."""
        return _build_result(results, _union(results))

    @staticmethod
    async def intersection(results: list[Result]) -> Result:
        """Items present in every list value, in the order of the first list.

        Results whose ``value`` is not a list are ignored.
        """
        return _build_result(results, _intersection(results))

    @staticmethod
    async def majority(results: list[Result]) -> Result:
        """Value held by more than half of all results.

        A result whose ``value`` is ``None`` is never a candidate but still
        counts toward the total, so two of three wins and one of two does
        not. ``None`` if no value has a majority. Use :meth:`mode` for the
        most common value regardless of how many results hold it.
        """
        return _build_result(results, _vote(results, strict=True))

    @staticmethod
    async def last(results: list[Result]) -> Result:
        """Return the last result with merged auxiliary fields."""
        last = results[-1]
        return _build_result(
            results,
            _Reduced(
                value=last.value,
                answer=last.answer,
                parsed=last.parsed if isinstance(last.parsed, bool) else None,
            ),
        )

    @staticmethod
    def llm(
        model: str | Model | None = None,
        prompt: str | None = None,
    ) -> Callable[[list[Result]], Awaitable[Result]]:
        """Factory that returns an LLM-based reducer.

        The returned reducer formats all segment results into a prompt
        and asks the model to synthesize the best answer.

        Args:
            model: Model to use for synthesis. Defaults to the
                default model.
            prompt: Custom synthesis prompt template. If None, uses
                a default template.

        Returns:
            An async reducer function.
        """
        return _llm_reducer(model, prompt, cache=None)


def _llm_reducer(
    model: str | Model | None,
    prompt: str | None,
    cache: bool | CachePolicy | None,
) -> Callable[[list[Result]], Awaitable[Result]]:
    """:meth:`ResultReducer.llm`, with the scanner's response cache policy."""

    async def reducer(results: list[Result]) -> Result:
        segments_text = _format_segments_for_llm(results)
        synthesis_prompt = prompt or _DEFAULT_SYNTHESIS_PROMPT

        messages: list[ChatMessage] = [
            ChatMessageSystem(content=_SYNTHESIS_SYSTEM_PROMPT),
            ChatMessageUser(content=f"{synthesis_prompt}\n\n{segments_text}"),
        ]

        result = await generate_answer(
            messages,
            answer="string",
            model=model,
            config=GenerateConfig(cache=cache) if cache is not None else None,
        )

        # Prefer the synthesized reasoning (everything before "ANSWER:"
        # in the LLM's completion) over a raw concat of segment
        # explanations — the LLM was explicitly asked for it. Fall back
        # to the concat only if the synthesis didn't produce reasoning
        # (e.g. a custom `prompt=` that doesn't elicit one).
        return Result(
            value=result.value,
            answer=result.answer,
            explanation=result.explanation or _merge_explanations(results),
            metadata=_merge_metadata(results),
            references=_merge_references(results),
        )

    return reducer


_SYNTHESIS_SYSTEM_PROMPT = """\
You are an expert analyst synthesizing results from a multi-segment transcript analysis. \
Your task is to combine per-segment findings into a single coherent answer. \
Be concise and focus on the overall assessment rather than restating each segment.

Preserve any message citations of the form [M1], [M2], ... exactly as they appear \
in the per-segment explanations so the reader can trace claims back to specific \
messages. Do not invent new citations."""

_DEFAULT_SYNTHESIS_PROMPT = """\
The following are results from analyzing different segments of a conversation transcript. \
Each segment was analyzed independently. Please synthesize these into a single best answer.

Provide your synthesis reasoning, then give your final answer on a line starting with "ANSWER:"."""


def _format_segments_for_llm(results: list[Result]) -> str:
    """Format segment results for the LLM synthesis prompt."""
    parts: list[str] = []
    for i, r in enumerate(results):
        lines = [f"--- Segment {i + 1} ---"]
        if r.answer is not None:
            lines.append(f"Answer: {r.answer}")
        lines.append(f"Value: {r.value}")
        if r.explanation is not None:
            lines.append(f"Explanation: {r.explanation}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def is_resultset_answer(answer: AnswerSpec) -> bool:
    """Check if the answer spec produces a resultset (list of models)."""
    if isinstance(answer, AnswerStructured):
        origin = get_origin(answer.type)
        if origin is list:
            args = get_args(answer.type)
            if args and isinstance(args[0], type) and issubclass(args[0], BaseModel):
                return True
        return False
    return False


async def reduce_timeline_results(
    results: list[tuple[str, Result]],
    reducer: Callable[[list[Result]], Awaitable[Result]],
) -> Result:
    """Group timeline scan results by span id and reduce within-span chunks.

    Each tuple is ``(span_id, result)`` in walk order. Spans that produced
    multiple chunks are collapsed via ``reducer``; single-chunk spans pass
    through unchanged. If the walk produced exactly one span, that span's
    Result is returned directly. Otherwise the per-span Results are wrapped
    in a resultset to preserve cross-span attribution.
    """
    by_span: dict[str, list[Result]] = {}
    span_order: list[str] = []
    for span_id, result in results:
        if span_id not in by_span:
            span_order.append(span_id)
            by_span[span_id] = []
        by_span[span_id].append(result)

    per_span: list[Result] = []
    for sid in span_order:
        group = by_span[sid]
        per_span.append(group[0] if len(group) == 1 else await reducer(group))

    if len(per_span) == 1:
        return per_span[0]
    return as_resultset(per_span)


def _is_segment_resultset(result: Result) -> bool:
    """Whether a segment's result is its own unlabeled list of findings.

    A labeled resultset is a named group, kept whole as one finding.
    """
    return result.type == "resultset" and result.label is None


def _join_segment_resultsets(results: list[Result]) -> Result:
    """Join the segments' findings into one single-level resultset."""
    parsed = [
        r.parsed
        for r in results
        if _is_segment_resultset(r) and isinstance(r.parsed, list)
    ]
    return Result(
        value=[
            entry
            for r in results
            for entry in (
                r.value
                if _is_segment_resultset(r) and isinstance(r.value, list)
                else [jsonable_python(r)]
            )
        ],
        type="resultset",
        metadata=_merge_metadata(results),
        parsed=[p for ps in parsed for p in ps]
        if len(parsed) == len(results)
        else None,
    )


async def aggregate_results(
    *,
    results: list[tuple[str | None, Result]],
    timeline: bool,
    answer: AnswerSpec,
    reducer: Callable[[list[Result]], Awaitable[Result]] | None,
    cache: bool | CachePolicy | None = None,
) -> Result:
    """Aggregate per-segment scanner results into one final Result.

    Decision table on ``(timeline, is_resultset_answer(answer))``:

    - ``len(results) == 1``    → return that Result (no aggregation).
    - ``(True,  False)``       → :func:`reduce_timeline_results`: group
      chunks by span and reduce within span; wrap multiple spans in a
      resultset.
    - ``(_,     True)``        → :func:`_join_segment_resultsets`: the answer is
      inherently a list of findings, so the segments' findings are joined
      into one single-level resultset.
    - ``(False, False)``       → collapse all segments to one Result via
      ``reducer or default_reducer(answer)``.

    Args:
        results: ``(span_id, Result)`` pairs in walk order. ``span_id`` is
            ``None`` on non-timeline paths and a string on timeline paths.
        timeline: Whether the scan produced timeline-aware segments.
        answer: The answer specification, used to pick the default reducer
            and to detect resultset-shaped answers.
        reducer: Optional caller-supplied reducer. When ``None``,
            :func:`default_reducer` is used.
        cache: The scanner's response cache policy, for the default reducer.
    """
    if len(results) == 1:
        return results[0][1]

    flat = [r for _, r in results]

    if timeline and not is_resultset_answer(answer):
        effective_reducer = reducer or default_reducer(answer, cache)
        return await reduce_timeline_results(
            cast(list[tuple[str, Result]], results),
            effective_reducer,
        )

    if is_resultset_answer(answer):
        return _join_segment_resultsets(flat)

    effective_reducer = reducer or default_reducer(answer, cache)
    return await effective_reducer(flat)


def default_reducer(
    answer: AnswerSpec,
    cache: bool | CachePolicy | None = None,
) -> Callable[[list[Result]], Awaitable[Result]]:
    """Return the default reducer for the given answer spec.

    Args:
        answer: The answer specification.
        cache: Response cache policy for the synthesis call of a string answer.

    Returns:
        An async reducer function.
    """
    match answer:
        case "boolean":
            return ResultReducer.any
        case "numeric":
            return ResultReducer.mean
        case "string":
            return _llm_reducer(None, None, cache)
        case list():
            return ResultReducer.mode
        case AnswerMultiLabel():
            return ResultReducer.union
        case AnswerStructured():
            return ResultReducer.last
        case _:
            return ResultReducer.last
