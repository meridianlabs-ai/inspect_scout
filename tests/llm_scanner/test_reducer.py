"""Tests for ResultReducer and reducer dispatch."""

from collections.abc import Awaitable, Callable
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from inspect_ai.model import ChatMessageSystem, ChatMessageUser
from inspect_scout._llm_scanner._reducer import (
    _SYNTHESIS_SYSTEM_PROMPT,
    ResultReducer,
    aggregate_results,
    default_reducer,
    is_resultset_answer,
    reduce_timeline_results,
)
from inspect_scout._llm_scanner.types import AnswerMultiLabel, AnswerStructured
from inspect_scout._scanner.result import Reference, Result, as_resultset
from pydantic import BaseModel, JsonValue

# ---------------------------------------------------------------------------
# Numeric reducers
# ---------------------------------------------------------------------------


class TestMean:
    @pytest.mark.anyio
    async def test_mean(self) -> None:
        results = [
            Result(value=2.0, answer="2.0"),
            Result(value=4.0, answer="4.0"),
            Result(value=6.0, answer="6.0"),
        ]
        r = await ResultReducer.mean(results)
        assert r.value == 4.0
        assert r.answer == "4.0"

    @pytest.mark.anyio
    async def test_mean_integers(self) -> None:
        results = [Result(value=3, answer="3"), Result(value=5, answer="5")]
        r = await ResultReducer.mean(results)
        assert r.value == 4.0


class TestMedian:
    @pytest.mark.anyio
    async def test_median(self) -> None:
        results = [
            Result(value=1.0, answer="1"),
            Result(value=5.0, answer="5"),
            Result(value=10.0, answer="10"),
        ]
        r = await ResultReducer.median(results)
        assert r.value == 5.0

    @pytest.mark.anyio
    async def test_median_even(self) -> None:
        results = [
            Result(value=1.0, answer="1"),
            Result(value=3.0, answer="3"),
            Result(value=5.0, answer="5"),
            Result(value=7.0, answer="7"),
        ]
        r = await ResultReducer.median(results)
        assert r.value == 4.0


class TestMax:
    @pytest.mark.anyio
    async def test_max(self) -> None:
        results = [
            Result(value=1.0, answer="1"),
            Result(value=9.0, answer="9"),
            Result(value=5.0, answer="5"),
        ]
        r = await ResultReducer.max(results)
        assert r.value == 9.0


class TestMin:
    @pytest.mark.anyio
    async def test_min(self) -> None:
        results = [
            Result(value=1.0, answer="1"),
            Result(value=9.0, answer="9"),
            Result(value=5.0, answer="5"),
        ]
        r = await ResultReducer.min(results)
        assert r.value == 1.0


# ---------------------------------------------------------------------------
# Boolean reducer
# ---------------------------------------------------------------------------


class TestAny:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("fallback_first", [False, True])
    async def test_failed_subgroup_does_not_replace_converted_negative(
        self, fallback_first: bool
    ) -> None:
        negative = Result(value=3.0, parsed=False, answer="No")
        fallback = await ResultReducer.any([Result(value=False), Result(value=False)])
        assert fallback.parsed is None
        results = [fallback, negative] if fallback_first else [negative, fallback]
        result = await ResultReducer.any(results)
        assert result.value == 3.0
        assert isinstance(result.value, float)
        assert result.parsed is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fallback_first", [False, True])
    async def test_parsed_negative_survives_parse_failure(
        self, fallback_first: bool
    ) -> None:
        negative = Result(value=3.0, parsed=False, answer="No")
        fallback = Result(value=False)
        results = [fallback, negative] if fallback_first else [negative, fallback]
        result = await ResultReducer.any(results)
        assert result.value == 3.0
        assert isinstance(result.value, float)
        assert result.parsed is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("inner_fallback_first", [False, True])
    @pytest.mark.parametrize("outer_fallback_first", [False, True])
    async def test_nested_reduction_keeps_converted_negative(
        self, inner_fallback_first: bool, outer_fallback_first: bool
    ) -> None:
        negative = Result(value=3.0, parsed=False, answer="No")
        inner_results = [Result(value=False), negative]
        if not inner_fallback_first:
            inner_results.reverse()
        inner = await ResultReducer.any(inner_results)
        outer_results = [Result(value=False), inner]
        if not outer_fallback_first:
            outer_results.reverse()
        result = await ResultReducer.any(outer_results)
        assert result.value == 3.0
        assert isinstance(result.value, float)
        assert result.parsed is False
        assert result.answer == "No"

    @pytest.mark.asyncio
    async def test_all_unparsed_results_stay_unparsed(self) -> None:
        inner = await ResultReducer.any([Result(value=False), Result(value=False)])
        result = await ResultReducer.any([inner, Result(value=False)])
        for reduced in (inner, result):
            assert reduced.value is False
            assert reduced.parsed is None
            assert reduced.answer == "No"

    @pytest.mark.asyncio
    async def test_reducing_converted_results_twice_preserves_boolean(self) -> None:
        positive = Result(value=0.0, parsed=True, answer="Yes")
        negative = Result(value=1.0, parsed=False, answer="No")
        first = await ResultReducer.any([negative, positive])
        result = await ResultReducer.any([first, negative])
        assert result.value == 0.0
        assert result.parsed is True
        assert result.answer == "Yes"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "first",
        [ResultReducer.majority, ResultReducer.mode, ResultReducer.last],
    )
    async def test_converted_boolean_survives_a_picking_reducer(
        self, first: Callable[[list[Result]], Awaitable[Result]]
    ) -> None:
        positive = Result(value=0.0, parsed=True, answer="Yes")
        result = await ResultReducer.any([await first([positive, positive])])
        assert result.value == 0.0
        assert result.parsed is True
        assert result.answer == "Yes"

    @pytest.mark.asyncio
    async def test_unparsed_numeric_values_are_not_boolean_answers(self) -> None:
        result = await ResultReducer.any([Result(value=1.0), Result(value=None)])
        assert result.value is False
        assert result.answer == "No"

    @pytest.mark.anyio
    async def test_any_all_false(self) -> None:
        results = [
            Result(value=False, answer="No"),
            Result(value=False, answer="No"),
        ]
        r = await ResultReducer.any(results)
        assert r.value is False
        assert r.answer == "No"

    @pytest.mark.anyio
    async def test_any_one_true(self) -> None:
        results = [
            Result(value=False, answer="No"),
            Result(value=True, answer="Yes"),
            Result(value=False, answer="No"),
        ]
        r = await ResultReducer.any(results)
        assert r.value is True
        assert r.answer == "Yes"


class TestAll:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("values", "expected"),
        [
            pytest.param([True, True], True, id="every_yes"),
            pytest.param([True, False, True], False, id="one_no"),
            pytest.param([False, False], False, id="every_no"),
            pytest.param([True, None, 1.0], True, id="non_boolean_left_out"),
            pytest.param([None, 1.0], False, id="no_boolean_answer"),
            pytest.param([], False, id="empty"),
        ],
    )
    async def test_all(self, values: list[JsonValue], expected: bool) -> None:
        r = await ResultReducer.all([Result(value=v) for v in values])
        assert r.value is expected
        assert r.answer == ("Yes" if expected else "No")

    @pytest.mark.asyncio
    async def test_converted_yes_keeps_its_value(self) -> None:
        positive = Result(value=0.0, parsed=True, answer="Yes")
        result = await ResultReducer.all([positive, positive])
        assert result.value == 0.0
        assert result.parsed is True
        assert result.answer == "Yes"

    @pytest.mark.asyncio
    async def test_converted_no_decides(self) -> None:
        positive = Result(value=0.0, parsed=True, answer="Yes")
        negative = Result(value=3.0, parsed=False, answer="No")
        result = await ResultReducer.all([positive, negative, positive])
        assert result.value == 3.0
        assert result.parsed is False
        assert result.answer == "No"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fallback_first", [False, True])
    async def test_parsed_no_replaces_parse_failure(self, fallback_first: bool) -> None:
        negative = Result(value=3.0, parsed=False, answer="No")
        fallback = Result(value=False)
        results = [fallback, negative] if fallback_first else [negative, fallback]
        result = await ResultReducer.all(results)
        assert result.value == 3.0
        assert result.parsed is False
        assert result.answer == "No"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("inner_fallback_first", [False, True])
    @pytest.mark.parametrize("outer_fallback_first", [False, True])
    async def test_nested_reduction_keeps_converted_no(
        self, inner_fallback_first: bool, outer_fallback_first: bool
    ) -> None:
        negative = Result(value=3.0, parsed=False, answer="No")
        inner_results = [Result(value=False), negative]
        if not inner_fallback_first:
            inner_results.reverse()
        inner = await ResultReducer.all(inner_results)
        outer_results = [Result(value=False), inner]
        if not outer_fallback_first:
            outer_results.reverse()
        result = await ResultReducer.all(outer_results)
        assert result.value == 3.0
        assert result.parsed is False
        assert result.answer == "No"

    @pytest.mark.asyncio
    async def test_first_converted_no_is_kept(self) -> None:
        first = Result(value=3.0, parsed=False, answer="No")
        second = Result(value=7.0, parsed=False, answer="No")
        result = await ResultReducer.all([first, second])
        assert result.value == 3.0
        assert result.parsed is False

    @pytest.mark.asyncio
    async def test_first_converted_yes_is_kept(self) -> None:
        first = Result(value=0.0, parsed=True, answer="Yes")
        second = Result(value=5.0, parsed=True, answer="Yes")
        result = await ResultReducer.all([Result(value=True), first, second])
        assert result.value == 0.0
        assert result.parsed is True

    @pytest.mark.asyncio
    async def test_parse_failure_counts_as_no(self) -> None:
        positive = Result(value=0.0, parsed=True, answer="Yes")
        result = await ResultReducer.all([positive, Result(value=False)])
        assert result.value is False
        assert result.parsed is None
        assert result.answer == "No"


# ---------------------------------------------------------------------------
# Multi-value reducer
# ---------------------------------------------------------------------------


class TestUnion:
    @pytest.mark.anyio
    async def test_union_labels(self) -> None:
        results = [
            Result(value=["A", "B"], answer="A, B"),
            Result(value=["B", "C"], answer="B, C"),
        ]
        r = await ResultReducer.union(results)
        assert r.value == ["A", "B", "C"]
        assert r.answer == "A, B, C"

    @pytest.mark.anyio
    async def test_union_deduplication(self) -> None:
        results = [
            Result(value=["X", "Y"], answer="X, Y"),
            Result(value=["X", "Y"], answer="X, Y"),
        ]
        r = await ResultReducer.union(results)
        assert r.value == ["X", "Y"]

    @pytest.mark.anyio
    async def test_union_preserves_order(self) -> None:
        results = [
            Result(value=["C", "A"], answer="C, A"),
            Result(value=["B", "A"], answer="B, A"),
        ]
        r = await ResultReducer.union(results)
        assert r.value == ["C", "A", "B"]


# ---------------------------------------------------------------------------
# Voting and set reducers
# ---------------------------------------------------------------------------


def _results(values: list[JsonValue]) -> list[Result]:
    return [Result(value=v, answer=None if v is None else str(v)) for v in values]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("values", "expected"),
    [
        pytest.param(["A", "A", "B"], "A", id="two_of_three"),
        pytest.param(["A", "B"], None, id="one_of_two"),
        pytest.param(["A", "A", "B", "B", "C"], None, id="tie"),
        pytest.param(["A", None], None, id="none_counts_in_total"),
        pytest.param(["A", "A", None], "A", id="majority_despite_none"),
        pytest.param([False, False, True], False, id="falsy_value_wins"),
        pytest.param([["A", "B"], ["C"], ["B", "A"]], ["A", "B"], id="label_order"),
        pytest.param([None, None], None, id="no_values"),
    ],
)
async def test_majority_is_strict(values: list[JsonValue], expected: JsonValue) -> None:
    r = await ResultReducer.majority(_results(values))
    assert r.value == expected
    assert r.answer == (None if expected is None else str(expected))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("values", "expected"),
    [
        pytest.param(["A", "B", "B"], "B", id="most_common"),
        pytest.param([3.0, 3.0, 5.0], 3.0, id="numeric"),
        pytest.param([2.0, 1, 1.0], 1, id="equal_numbers_are_one_vote"),
        pytest.param([2, "1", "1", 1, 1.0, True], "1", id="types_vote_apart"),
        pytest.param(
            [["a", 1], ["b"], [1, "a"]], ["a", 1], id="other_lists_keep_order"
        ),
        pytest.param(["A", "B"], "A", id="tie_to_first"),
        pytest.param([None, None, "A"], "A", id="none_does_not_vote"),
        pytest.param([True, False, True], True, id="boolean"),
        pytest.param([None, None], None, id="no_values"),
    ],
)
async def test_mode_any_value(values: list[JsonValue], expected: JsonValue) -> None:
    r = await ResultReducer.mode(_results(values))
    assert r.value == expected


@pytest.mark.anyio
async def test_mode_answer_is_from_first_winner() -> None:
    r = await ResultReducer.mode(
        [Result(value="A", answer="first"), Result(value="A", answer="second")]
    )
    assert r.answer == "first"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("values", "expected", "answer"),
    [
        pytest.param(
            [["b", "a", "c"], ["a", "b"], None, ["b", "a", "d"]],
            ["b", "a"],
            "b, a",
            id="common_items_in_first_order",
        ),
        pytest.param([["a"], ["b"]], [], None, id="nothing_in_common"),
        pytest.param([None, "x"], [], None, id="no_lists"),
    ],
)
async def test_intersection(
    values: list[JsonValue], expected: list[str], answer: str | None
) -> None:
    r = await ResultReducer.intersection(_results(values))
    assert r.value == expected
    assert r.answer == answer


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reducer",
    [ResultReducer.mean, ResultReducer.median, ResultReducer.max, ResultReducer.min],
)
async def test_numeric_reducers_without_numbers_are_none(
    reducer: Callable[[list[Result]], Awaitable[Result]],
) -> None:
    r = await reducer(
        [Result(value=None, explanation="a"), Result(value="x", explanation="b")]
    )
    assert r.value is None
    assert r.explanation == "[Segment 1]\na\n\n[Segment 2]\nb"


# ---------------------------------------------------------------------------
# Last reducer
# ---------------------------------------------------------------------------


class TestLast:
    @pytest.mark.anyio
    async def test_last(self) -> None:
        results = [
            Result(value="first", answer="first"),
            Result(value="second", answer="second"),
            Result(value="third", answer="third"),
        ]
        r = await ResultReducer.last(results)
        assert r.value == "third"
        assert r.answer == "third"


# ---------------------------------------------------------------------------
# Field merging
# ---------------------------------------------------------------------------


class TestFieldUnion:
    @pytest.mark.anyio
    async def test_field_union_explanations(self) -> None:
        results = [
            Result(value=True, answer="Yes", explanation="Reason A"),
            Result(value=True, answer="Yes", explanation="Reason B"),
        ]
        r = await ResultReducer.any(results)
        assert r.explanation is not None
        assert "[Segment 1]" in r.explanation
        assert "Reason A" in r.explanation
        assert "[Segment 2]" in r.explanation
        assert "Reason B" in r.explanation

    @pytest.mark.anyio
    async def test_field_union_explanations_skips_none(self) -> None:
        results = [
            Result(value=True, answer="Yes", explanation=None),
            Result(value=True, answer="Yes", explanation="Only reason"),
        ]
        r = await ResultReducer.any(results)
        assert r.explanation is not None
        assert "[Segment 2]" in r.explanation
        assert "Only reason" in r.explanation
        assert "[Segment 1]" not in r.explanation

    @pytest.mark.anyio
    async def test_field_union_metadata(self) -> None:
        results = [
            Result(value=1.0, answer="1", metadata={"a": 1, "b": 2}),
            Result(value=2.0, answer="2", metadata={"b": 3, "c": 4}),
        ]
        r = await ResultReducer.mean(results)
        assert r.metadata == {"a": 1, "b": 3, "c": 4}

    @pytest.mark.anyio
    async def test_field_union_metadata_none(self) -> None:
        results = [
            Result(value=1.0, answer="1"),
            Result(value=2.0, answer="2"),
        ]
        r = await ResultReducer.mean(results)
        assert r.metadata is None

    @pytest.mark.anyio
    async def test_field_union_references(self) -> None:
        ref1 = Reference(type="message", id="m1", cite="[M1]")
        ref2 = Reference(type="message", id="m2", cite="[M2]")
        ref3 = Reference(type="message", id="m1", cite="[M1]")  # duplicate
        results = [
            Result(value=True, answer="Yes", references=[ref1, ref2]),
            Result(value=True, answer="Yes", references=[ref3]),
        ]
        r = await ResultReducer.any(results)
        assert len(r.references) == 2
        assert r.references[0].id == "m1"
        assert r.references[1].id == "m2"


# ---------------------------------------------------------------------------
# Default reducer dispatch
# ---------------------------------------------------------------------------


class TestDefaultReducer:
    def test_boolean(self) -> None:
        assert default_reducer("boolean") is ResultReducer.any

    def test_numeric(self) -> None:
        assert default_reducer("numeric") is ResultReducer.mean

    def test_string(self) -> None:
        reducer = default_reducer("string")
        assert callable(reducer)
        assert reducer is not ResultReducer.last

    def test_labels(self) -> None:
        assert default_reducer(["A", "B", "C"]) is ResultReducer.mode

    def test_multi_label(self) -> None:
        assert (
            default_reducer(AnswerMultiLabel(labels=["X", "Y"])) is ResultReducer.union
        )

    def test_structured(self) -> None:
        class M(BaseModel):
            x: int

        assert default_reducer(AnswerStructured(type=M)) is ResultReducer.last


# ---------------------------------------------------------------------------
# is_resultset_answer
# ---------------------------------------------------------------------------


class TestIsResultsetAnswer:
    def test_simple_types_are_not_resultset(self) -> None:
        assert is_resultset_answer("boolean") is False
        assert is_resultset_answer("numeric") is False
        assert is_resultset_answer("string") is False

    def test_labels_not_resultset(self) -> None:
        assert is_resultset_answer(["A", "B"]) is False

    def test_structured_single_not_resultset(self) -> None:
        class M(BaseModel):
            x: int

        assert is_resultset_answer(AnswerStructured(type=M)) is False

    def test_structured_list_is_resultset(self) -> None:
        class M(BaseModel):
            x: int

        assert is_resultset_answer(AnswerStructured(type=list[M])) is True


# ---------------------------------------------------------------------------
# LLM synthesis reducer
# ---------------------------------------------------------------------------


class TestLlmReducer:
    @pytest.mark.anyio
    @patch(
        "inspect_scout._llm_scanner._reducer.generate_answer", new_callable=AsyncMock
    )
    async def test_llm_reducer_synthesizes(self, mock_generate: AsyncMock) -> None:
        """LLM reducer calls generate_answer and merges segment fields."""
        mock_generate.return_value = Result(
            value="synthesized answer",
            answer="synthesized answer",
            explanation="LLM synthesis reasoning",
        )

        ref1 = Reference(type="message", id="m1", cite="[M1]")
        ref2 = Reference(type="message", id="m2", cite="[M2]")
        segment_results = [
            Result(
                value="partial A",
                answer="partial A",
                explanation="Reason A",
                metadata={"key_a": 1},
                references=[ref1],
            ),
            Result(
                value="partial B",
                answer="partial B",
                explanation="Reason B",
                metadata={"key_b": 2},
                references=[ref2],
            ),
        ]

        reducer = ResultReducer.llm()
        result = await reducer(segment_results)

        # Value/answer come from the LLM synthesis
        assert result.value == "synthesized answer"
        assert result.answer == "synthesized answer"

        # Explanation is the LLM's synthesized reasoning (not the raw
        # per-segment concat).
        assert result.explanation == "LLM synthesis reasoning"

        # Metadata and references are merged from segments
        assert result.metadata == {"key_a": 1, "key_b": 2}
        assert len(result.references) == 2

    @pytest.mark.anyio
    @patch(
        "inspect_scout._llm_scanner._reducer.generate_answer", new_callable=AsyncMock
    )
    async def test_llm_reducer_falls_back_to_segment_concat(
        self, mock_generate: AsyncMock
    ) -> None:
        """When the synthesis produces no reasoning, fall back to the merged segment concat."""
        mock_generate.return_value = Result(
            value="synthesized answer",
            answer="synthesized answer",
            explanation=None,  # e.g. a custom prompt that doesn't elicit reasoning
        )

        segment_results = [
            Result(value="partial A", answer="partial A", explanation="Reason A"),
            Result(value="partial B", answer="partial B", explanation="Reason B"),
        ]

        reducer = ResultReducer.llm()
        result = await reducer(segment_results)

        assert result.explanation is not None
        assert "[Segment 1]" in result.explanation
        assert "Reason A" in result.explanation
        assert "[Segment 2]" in result.explanation
        assert "Reason B" in result.explanation

    @pytest.mark.anyio
    @patch(
        "inspect_scout._llm_scanner._reducer.generate_answer", new_callable=AsyncMock
    )
    async def test_llm_reducer_passes_system_message(
        self, mock_generate: AsyncMock
    ) -> None:
        """LLM reducer sends a system message and user message."""
        mock_generate.return_value = Result(value="answer", answer="answer")

        segment_results = [
            Result(value="seg1", answer="seg1", explanation="Reason"),
        ]

        reducer = ResultReducer.llm()
        await reducer(segment_results)

        # Verify generate_answer was called with a message list
        call_args = mock_generate.call_args
        messages = call_args.args[0]
        assert len(messages) == 2
        assert isinstance(messages[0], ChatMessageSystem)
        assert messages[0].content == _SYNTHESIS_SYSTEM_PROMPT
        assert isinstance(messages[1], ChatMessageUser)
        assert "Segment 1" in messages[1].content

        # Verify answer type is "string"
        assert call_args.kwargs["answer"] == "string"

    def test_synthesis_prompt_instructs_citation_preservation(self) -> None:
        """System prompt tells the synthesizer to preserve [M1]-style citations."""
        # Lock this in so a future prompt edit can't silently drop the
        # instruction — without it the synthesized explanation loses the
        # citations that back its claims.
        assert "[M1]" in _SYNTHESIS_SYSTEM_PROMPT
        assert "citation" in _SYNTHESIS_SYSTEM_PROMPT.lower()

    @pytest.mark.anyio
    @patch(
        "inspect_scout._llm_scanner._reducer.generate_answer", new_callable=AsyncMock
    )
    async def test_llm_reducer_custom_prompt(self, mock_generate: AsyncMock) -> None:
        """LLM reducer uses custom prompt when provided."""
        mock_generate.return_value = Result(value="answer", answer="answer")

        segment_results = [
            Result(value="seg1", answer="seg1"),
        ]

        custom_prompt = "Custom synthesis instructions."
        reducer = ResultReducer.llm(prompt=custom_prompt)
        await reducer(segment_results)

        messages = mock_generate.call_args.args[0]
        user_content = messages[1].content
        assert custom_prompt in user_content


# ---------------------------------------------------------------------------
# reduce_timeline_results
# ---------------------------------------------------------------------------


class TestReduceTimelineResults:
    @pytest.mark.anyio
    async def test_single_span_single_chunk_passes_through(self) -> None:
        """One span, one chunk: returned unchanged, reducer not called."""
        only = Result(value=True, answer="yes")
        reducer = AsyncMock(return_value=Result(value=False, answer="no"))

        out = await reduce_timeline_results([("span-a", only)], reducer)

        assert out is only
        reducer.assert_not_called()

    @pytest.mark.anyio
    async def test_single_span_multi_chunk_returns_reducer_output_unwrapped(
        self,
    ) -> None:
        """One span with multiple chunks: returns reducer output (no resultset)."""
        chunks = [
            Result(value=False, answer="no"),
            Result(value=True, answer="yes"),
        ]
        reduced = Result(value=True, answer="yes")
        reducer = AsyncMock(return_value=reduced)

        out = await reduce_timeline_results(
            [("span-a", chunks[0]), ("span-a", chunks[1])], reducer
        )

        assert out is reduced
        assert out.type != "resultset"
        reducer.assert_awaited_once_with(chunks)

    @pytest.mark.anyio
    async def test_multiple_spans_all_single_chunk_wrapped_as_resultset(self) -> None:
        """Multiple spans, each single-chunk: resultset preserving walk order."""
        r1 = Result(value=True, answer="yes")
        r2 = Result(value=False, answer="no")
        reducer = AsyncMock()

        out = await reduce_timeline_results([("a", r1), ("b", r2)], reducer)

        assert out.type == "resultset"
        assert isinstance(out.value, list)
        entries = cast(list[dict[str, Any]], out.value)
        assert len(entries) == 2
        assert entries[0]["answer"] == "yes"
        assert entries[1]["answer"] == "no"
        reducer.assert_not_called()

    @pytest.mark.anyio
    async def test_mixed_chunked_and_single_chunk_spans(self) -> None:
        """Span ordering and within-span reduction both preserved."""
        a1 = Result(value=False, answer="no")
        a2 = Result(value=True, answer="yes")
        b1 = Result(value=False, answer="no-b")
        c1 = Result(value=True, answer="yes-c")
        c2 = Result(value=True, answer="yes-c2")
        reduced_a = Result(value=True, answer="reduced-a")
        reduced_c = Result(value=True, answer="reduced-c")

        async def fake_reducer(group: list[Result]) -> Result:
            if group == [a1, a2]:
                return reduced_a
            if group == [c1, c2]:
                return reduced_c
            raise AssertionError(f"unexpected group: {group}")

        out = await reduce_timeline_results(
            [
                ("a", a1),
                ("a", a2),
                ("b", b1),
                ("c", c1),
                ("c", c2),
            ],
            fake_reducer,
        )

        assert out.type == "resultset"
        assert isinstance(out.value, list)
        entries = cast(list[dict[str, Any]], out.value)
        assert [entry["answer"] for entry in entries] == [
            "reduced-a",
            "no-b",
            "reduced-c",
        ]

    @pytest.mark.anyio
    async def test_preserves_first_encounter_span_order(self) -> None:
        """Span order tracks first-seen, even with interleaved chunks."""
        # Note: real timeline walks are contiguous per span; this guards the
        # dict-ordering contract regardless.
        results = [
            ("a", Result(value=1, answer="a1")),
            ("b", Result(value=2, answer="b1")),
            ("a", Result(value=3, answer="a2")),
        ]
        reduced_a = Result(value=99, answer="reduced-a")

        async def fake_reducer(group: list[Result]) -> Result:
            assert [r.answer for r in group] == ["a1", "a2"]
            return reduced_a

        out = await reduce_timeline_results(results, fake_reducer)

        assert out.type == "resultset"
        assert isinstance(out.value, list)
        entries = cast(list[dict[str, Any]], out.value)
        assert [entry["answer"] for entry in entries] == ["reduced-a", "b1"]


# ---------------------------------------------------------------------------
# aggregate_results — exercises each dispatch branch directly
# ---------------------------------------------------------------------------


class _Finding(BaseModel):
    label: str


class TestAggregateResults:
    @pytest.mark.anyio
    async def test_single_result_returned_unchanged(self) -> None:
        """len(results) == 1: bypass all aggregation, return the lone Result."""
        only = Result(value=True, answer="yes")
        reducer = AsyncMock()

        out = await aggregate_results(
            results=[("span-a", only)],
            timeline=True,
            answer="boolean",
            reducer=reducer,
        )

        assert out is only
        reducer.assert_not_called()

    @pytest.mark.anyio
    async def test_timeline_scalar_uses_reduce_timeline_results(self) -> None:
        """Timeline + scalar: within-span reduction, single span collapses to Result."""
        chunks = [
            Result(value=False, answer="no"),
            Result(value=True, answer="yes"),
        ]
        # default_reducer for "boolean" is ResultReducer.any
        out = await aggregate_results(
            results=[("span-a", chunks[0]), ("span-a", chunks[1])],
            timeline=True,
            answer="boolean",
            reducer=None,
        )

        # Single span -> reduce_timeline_results unwraps it (no resultset)
        assert out.type != "resultset"
        assert out.value is True

    @pytest.mark.anyio
    async def test_timeline_scalar_multi_span_wraps_in_resultset(self) -> None:
        """Timeline + scalar + multiple spans: per-span Results wrapped in resultset."""
        out = await aggregate_results(
            results=[
                ("span-a", Result(value=True, answer="yes")),
                ("span-b", Result(value=False, answer="no")),
            ],
            timeline=True,
            answer="boolean",
            reducer=None,
        )

        assert out.type == "resultset"
        assert isinstance(out.value, list)
        entries = cast(list[dict[str, Any]], out.value)
        assert [e["value"] for e in entries] == [True, False]

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("timeline", "span_ids"),
        [
            (False, [None, None, None, None]),
            (True, ["span-a", "span-a", "span-b", "span-b"]),
        ],
    )
    async def test_resultset_answer_joins_segment_findings(
        self, timeline: bool, span_ids: list[str | None]
    ) -> None:
        """Each segment's findings join one single-level resultset, unreduced.

        Labeled groups stay intact and the segments' metadata is kept.
        """
        cite = Reference(type="message", cite="[M1]", id="m1")
        stop = {"stop_reason": "tool_calls"}
        segments = [
            as_resultset(
                [
                    Result(value=True, label="a", explanation="x", references=[cite]),
                    Result(value=None, label="b"),
                ]
            ).model_copy(update={"metadata": stop}),
            as_resultset([]),
            as_resultset([Result(value=True, label="a")]),
            as_resultset([Result(value=True, label="inside")]).model_copy(
                update={"label": "group"}
            ),
        ]

        out = await aggregate_results(
            results=list(zip(span_ids, segments, strict=True)),
            timeline=timeline,
            answer=AnswerStructured(type=list[_Finding]),
            reducer=None,
        )

        assert out.type == "resultset"
        assert out.metadata == stop
        assert isinstance(out.value, list)
        entries = [
            Result.model_validate({"value": None, **e})
            for e in out.value
            if isinstance(e, dict)
        ]
        assert [(e.label, e.type) for e in entries] == [
            ("a", None),
            ("b", None),
            ("a", None),
            ("group", "resultset"),
        ]
        assert [e.value for e in entries[:3]] == [True, None, True]
        assert entries[0].explanation == "x"
        assert entries[0].references == [cite]

    @pytest.mark.anyio
    async def test_resultset_answer_joins_segment_parsed(self) -> None:
        """The joined resultset's parsed models are the segments' in order."""
        segments = [
            as_resultset([Result(value=True, label=label)]).model_copy(
                update={"parsed": [_Finding(label=label)]}
            )
            for label in ("a", "b")
        ]

        out = await aggregate_results(
            results=[(None, segment) for segment in segments],
            timeline=False,
            answer=AnswerStructured(type=list[_Finding]),
            reducer=None,
        )

        assert out.parsed == [_Finding(label="a"), _Finding(label="b")]

    @pytest.mark.anyio
    async def test_plain_multi_segment_uses_reducer(self) -> None:
        """No timeline, scalar answer: collapse all segments via default reducer."""
        out = await aggregate_results(
            results=[
                (None, Result(value=False, answer="no")),
                (None, Result(value=True, answer="yes")),
            ],
            timeline=False,
            answer="boolean",
            reducer=None,
        )

        # default for "boolean" is ResultReducer.any
        assert out.type != "resultset"
        assert out.value is True

    @pytest.mark.anyio
    async def test_custom_reducer_propagates(self) -> None:
        """A caller-supplied reducer is used in place of the default."""
        sentinel = Result(value="from-reducer", answer="from-reducer")

        async def custom(group: list[Result]) -> Result:
            return sentinel

        out = await aggregate_results(
            results=[
                (None, Result(value=False, answer="no")),
                (None, Result(value=True, answer="yes")),
            ],
            timeline=False,
            answer="boolean",
            reducer=custom,
        )

        assert out is sentinel
