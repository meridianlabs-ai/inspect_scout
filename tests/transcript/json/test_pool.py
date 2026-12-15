"""Tests for v3 message/call pool resolution."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest
from inspect_ai.event import ModelEvent
from inspect_ai.log import EventsData, expand_events
from inspect_scout._transcript.json.load_filtered import load_filtered_transcript
from inspect_scout._transcript.json.pool import RefIntervals
from inspect_scout._transcript.json.reducer import (
    CALL_POOL_ITEM_PREFIX,
    MESSAGE_POOL_ITEM_PREFIX,
    ParseState,
    call_pool_item_coroutine,
    message_pool_item_coroutine,
)
from inspect_scout._transcript.types import EventFilter, Transcript, TranscriptInfo

POOL = [
    {"id": "p0", "role": "system", "content": "You are helpful"},
    {"id": "p1", "role": "user", "content": "Hello"},
    {"id": "p2", "role": "assistant", "content": "Hi there"},
]
CALLS = [{"role": "user", "n": n} for n in range(3)]


def _model_event(**fields: Any) -> dict[str, Any]:
    return {
        "span_id": "s1",
        "timestamp": "2022-01-01T00:00:00+00:00",
        "working_start": 0,
        "event": "model",
        "model": "m",
        "input": [],
        "output": {"model": "m", "choices": []},
        "tools": [],
        "tool_choice": "auto",
        "config": {},
        **fields,
    }


async def _load(sample: dict[str, Any], raw: bytes | None = None) -> Transcript:
    data = raw if raw is not None else json.dumps(sample).encode()
    return await load_filtered_transcript(
        io.BytesIO(data), TranscriptInfo(transcript_id="t1"), "all", "all"
    )


async def _load_pooled(
    sample: dict[str, Any], raw: bytes | None = None, events: EventFilter = "all"
) -> tuple[Transcript, list[EventsData]]:
    """Load with `on_pools`: the transcript, and the pools handed over."""
    pools: list[EventsData] = []
    data = raw if raw is not None else json.dumps(sample).encode()
    transcript = await load_filtered_transcript(
        io.BytesIO(data),
        TranscriptInfo(transcript_id="t1"),
        "all",
        events,
        on_pools=pools.append,
    )
    return transcript, pools


def _model_events(transcript: Transcript) -> list[ModelEvent]:
    return [e for e in transcript.events if isinstance(e, ModelEvent)]


class TestLoadResolvesPools:
    @pytest.mark.asyncio
    async def test_input_refs_expand_to_shared_messages(self) -> None:
        """Events referencing the same pool entry share one validated message.

        Validating a copy per reference is quadratic in conversation length:
        a long agent transcript expands to tens of millions of messages.
        """
        transcript = await _load(
            {
                "events": [
                    _model_event(input_refs=[[0, 2]]),
                    _model_event(input_refs=[[0, 3]]),
                ],
                "events_data": {"messages": POOL, "calls": []},
            }
        )
        first, second = _model_events(transcript)
        assert [m.text for m in first.input] == ["You are helpful", "Hello"]
        assert [m.text for m in second.input] == [
            "You are helpful",
            "Hello",
            "Hi there",
        ]
        assert first.input_refs is None
        assert first.input[0] is second.input[0]

    @pytest.mark.asyncio
    async def test_non_contiguous_ranges(self) -> None:
        transcript = await _load(
            {
                "events": [_model_event(input_refs=[[0, 1], [2, 3]])],
                "events_data": {"messages": POOL, "calls": []},
            }
        )
        (event,) = _model_events(transcript)
        assert [m.id for m in event.input] == ["p0", "p2"]

    @pytest.mark.asyncio
    async def test_inline_input_unchanged(self) -> None:
        """v2 events carry their input inline and have no refs to expand."""
        transcript = await _load(
            {
                "events": [
                    _model_event(input=[{"role": "user", "content": "inline"}]),
                    _model_event(input_refs=[[1, 2]]),
                ],
                "events_data": {"messages": POOL, "calls": []},
            }
        )
        inline, pooled = _model_events(transcript)
        assert [m.text for m in inline.input] == ["inline"]
        assert [m.text for m in pooled.input] == ["Hello"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("call_key", [None, "contents"])
    async def test_call_refs_expand_under_call_key(self, call_key: str | None) -> None:
        call: dict[str, Any] = {"request": {"model": "m"}, "call_refs": [[0, 2]]}
        if call_key:
            call["call_key"] = call_key
        transcript = await _load(
            {
                "events": [_model_event(call=call)],
                "events_data": {
                    "messages": [],
                    "calls": [{"role": "user", "n": 1}, {"role": "user", "n": 2}],
                },
            }
        )
        (event,) = _model_events(transcript)
        assert event.call is not None
        assert event.call.call_refs is None
        assert event.call.request[call_key or "messages"] == [
            {"role": "user", "n": 1},
            {"role": "user", "n": 2},
        ]

    @pytest.mark.asyncio
    async def test_attachment_ref_in_call_pool_entry_resolves(self) -> None:
        att = "a" * 32
        transcript = await _load(
            {
                "events": [_model_event(call={"request": {}, "call_refs": [[0, 1]]})],
                "attachments": {att: "POOLED CALL CONTENT"},
                "events_data": {
                    "messages": [],
                    "calls": [{"role": "user", "content": f"attachment://{att}"}],
                },
            }
        )
        (event,) = _model_events(transcript)
        assert event.call is not None
        assert event.call.request["messages"] == [
            {"role": "user", "content": "POOLED CALL CONTENT"}
        ]

    @pytest.mark.asyncio
    async def test_unreferenced_pool_is_not_validated(self) -> None:
        """An events filter that keeps no model events never touches the pool."""
        sample = {
            "events": [
                _model_event(input_refs=[[0, 1]]),
                {
                    "span_id": "s1",
                    "timestamp": "2022-01-01T00:00:00+00:00",
                    "working_start": 0,
                    "event": "info",
                    "data": "kept",
                },
            ],
            "events_data": {"messages": [{"role": "bogus"}], "calls": []},
        }
        transcript = await load_filtered_transcript(
            io.BytesIO(json.dumps(sample).encode()),
            TranscriptInfo(transcript_id="t1"),
            None,
            ["info"],
        )
        assert [e.event for e in transcript.events] == ["info"]

    @pytest.mark.asyncio
    async def test_legacy_top_level_pools(self) -> None:
        transcript = await _load(
            {
                "events": [
                    _model_event(
                        input_refs=[[1, 2]],
                        call={"request": {}, "call_refs": [[0, 1]]},
                    )
                ],
                "message_pool": POOL,
                "call_pool": [{"role": "user", "content": "call"}],
            }
        )
        (event,) = _model_events(transcript)
        assert [m.text for m in event.input] == ["Hello"]
        assert event.call is not None
        assert event.call.request["messages"] == [{"role": "user", "content": "call"}]

    @pytest.mark.asyncio
    async def test_json5_fallback_expands_shared_messages(self) -> None:
        """NaN forces the non-streaming fallback, which resolves pools the same way."""
        sample = {
            "metadata": {"x": "NAN_PLACEHOLDER"},
            "events": [
                _model_event(input_refs=[[0, 2]]),
                _model_event(input_refs=[[0, 2]]),
            ],
            "events_data": {"messages": POOL, "calls": []},
        }
        raw = json.dumps(sample).replace('"NAN_PLACEHOLDER"', "NaN").encode()
        transcript = await _load(sample, raw)
        first, second = _model_events(transcript)
        assert [m.text for m in first.input] == ["You are helpful", "Hello"]
        assert first.input[1] is second.input[1]


class TestPoolCoroutines:
    """Tests for streaming pool coroutines."""

    def test_message_pool_coroutine_collects_items(self) -> None:
        state = ParseState()
        coro = message_pool_item_coroutine(state, MESSAGE_POOL_ITEM_PREFIX)
        # Simulate ijson events for: message_pool: [{role: "user", content: "hi"}]
        coro.send(("message_pool.item", "start_map", None))
        coro.send(("message_pool.item", "map_key", "role"))
        coro.send(("message_pool.item.role", "string", "user"))
        coro.send(("message_pool.item", "map_key", "content"))
        coro.send(("message_pool.item.content", "string", "hi"))
        coro.send(("message_pool.item", "end_map", None))
        assert state.message_pool == [{"role": "user", "content": "hi"}]

    def test_call_pool_coroutine_collects_items(self) -> None:
        state = ParseState()
        coro = call_pool_item_coroutine(state, CALL_POOL_ITEM_PREFIX)
        coro.send(("call_pool.item", "start_map", None))
        coro.send(("call_pool.item", "map_key", "role"))
        coro.send(("call_pool.item.role", "string", "user"))
        coro.send(("call_pool.item", "map_key", "content"))
        coro.send(("call_pool.item.content", "string", "hello"))
        coro.send(("call_pool.item", "end_map", None))
        assert state.call_pool == [{"role": "user", "content": "hello"}]


def _call(refs: list[list[Any]], **fields: Any) -> dict[str, Any]:
    return {"request": {"model": "m"}, "call_refs": refs, **fields}


class TestLoadHandsPoolsOver:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("legacy", [False, True], ids=["events_data", "legacy"])
    @pytest.mark.parametrize("json5", [False, True], ids=["stream", "json5"])
    async def test_refs_stay_in_place_and_the_pools_are_handed_over(
        self, legacy: bool, json5: bool
    ) -> None:
        pools = (
            {"message_pool": POOL, "call_pool": CALLS[:2]}
            if legacy
            else {"events_data": {"messages": POOL, "calls": CALLS[:2]}}
        )
        sample = {
            "metadata": {"x": "NAN_PLACEHOLDER"},
            "events": [
                _model_event(input_refs=[[0, 2]], call=_call([[0, 1]])),
                _model_event(input_refs=[[0, 3]], call=_call([[0, 2]])),
            ],
            **pools,
        }
        raw = json.dumps(sample)
        if json5:
            # NaN is not JSON, which forces the non-streaming fallback.
            raw = raw.replace('"NAN_PLACEHOLDER"', "NaN")

        transcript, handed_over = await _load_pooled(sample, raw.encode())

        first, second = _model_events(transcript)
        assert (first.input, first.input_refs) == ([], [(0, 2)])
        assert (second.input, second.input_refs) == ([], [(0, 3)])
        assert second.call is not None
        assert second.call.call_refs == [(0, 2)]
        assert "messages" not in second.call.request
        (data,) = handed_over
        assert [m.id for m in data["messages"]] == ["p0", "p1", "p2"]
        assert data["calls"] == CALLS[:2]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("events", "messages", "kept_messages", "kept_calls"),
        [
            pytest.param(
                [_model_event(input_refs=[[1, 2]], call=_call([[2, 3]]))],
                POOL,
                ["p1"],
                CALLS[2:],
                id="unreferenced-entries",
            ),
            pytest.param(
                [_model_event(input_refs=[[2, 3], [0, 1], [2, 3]])],
                POOL,
                ["p0", "p2"],
                [],
                id="gap-between-repeated-ranges",
            ),
            pytest.param(
                [
                    _model_event(
                        input_refs=[[-2, 99]],
                        call=_call([[-1, 99]], call_key="contents"),
                    )
                ],
                POOL,
                ["p1", "p2"],
                CALLS[2:],
                id="negative-and-oversized-ranges",
            ),
            pytest.param(
                [
                    _model_event(input_refs=[[5, 9]], call=_call([[7, 9]])),
                    _model_event(input_refs=[[0, 1]], call=_call([[0, 1]])),
                ],
                POOL,
                ["p0"],
                CALLS[:1],
                id="ranges-selecting-nothing-beside-ones-that-do",
            ),
            pytest.param(
                [_model_event(input_refs=[]), _model_event(input_refs=[[0, 1]])],
                POOL,
                ["p0"],
                [],
                id="empty-ref-list",
            ),
            pytest.param(
                [_model_event(input_refs=[[0, 3]], call=_call([[0, 3]]))],
                [POOL[0], POOL[0], POOL[1]],
                ["p0", "p0", "p1"],
                CALLS,
                id="duplicate-pool-entries",
            ),
            pytest.param(
                [
                    _model_event(
                        input=[{"id": "i0", "role": "user", "content": "inline"}]
                    ),
                    _model_event(input_refs=[[1, 2]]),
                ],
                POOL,
                ["p1"],
                [],
                id="inline-input-beside-a-pooled-one",
            ),
            pytest.param(
                [_model_event(input_refs=[[0, 1]], call=_call([[1, 2]]))],
                [],
                [],
                CALLS[1:2],
                id="empty-message-pool",
            ),
            pytest.param(
                # Not ints, but pydantic reads them as the range (1, 2).
                [_model_event(input_refs=[["1", "2"]])],
                POOL,
                ["p1"],
                [],
                id="ranges-pydantic-coerces",
            ),
        ],
    )
    async def test_expands_to_the_events_of_an_expanding_load(
        self,
        events: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        kept_messages: list[str],
        kept_calls: list[dict[str, Any]],
    ) -> None:
        """The pools hold only what the events reference, and expand as before."""
        sample = {
            # Without a uuid of its own an event gets a new one on each load.
            "events": [{**e, "uuid": f"e{i}"} for i, e in enumerate(events)],
            "events_data": {"messages": messages, "calls": CALLS},
        }
        expected = await _load(sample)

        transcript, handed_over = await _load_pooled(sample)

        (data,) = handed_over
        assert [m.id for m in data["messages"]] == kept_messages
        assert data["calls"] == kept_calls
        assert expand_events(transcript.events, data) == expected.events

    @pytest.mark.asyncio
    async def test_ranges_selecting_nothing_hand_no_pools_over(self) -> None:
        event = _model_event(input_refs=[[5, 9], [2, 1]], call=_call([[7, 9]]))
        sample = {
            "events": [{**event, "uuid": "e0"}],
            "events_data": {"messages": POOL, "calls": CALLS},
        }
        expected = await _load(sample)

        transcript, handed_over = await _load_pooled(sample)

        assert handed_over == []
        assert transcript.events == expected.events

    @pytest.mark.asyncio
    async def test_pools_no_loaded_event_references_are_not_handed_over(self) -> None:
        sample = {
            "events": [
                _model_event(input_refs=[[0, 1]]),
                {
                    "span_id": "s1",
                    "timestamp": "2022-01-01T00:00:00+00:00",
                    "working_start": 0,
                    "event": "info",
                    "data": "kept",
                },
            ],
            "events_data": {"messages": POOL, "calls": []},
        }

        transcript, handed_over = await _load_pooled(sample, events=["info"])

        assert [e.event for e in transcript.events] == ["info"]
        assert handed_over == []


class TestRefIntervals:
    @pytest.mark.parametrize(
        ("pool_len", "refs", "kept", "rebased"),
        [
            pytest.param(5, [(1, 3)], [1, 2], [(0, 2)], id="partial"),
            pytest.param(
                6, [(0, 1), (3, 5), (0, 1)], [0, 3, 4], [(0, 3), (0, 1)], id="repeated"
            ),
            pytest.param(
                6, [(4, 6), (0, 2)], [0, 1, 4, 5], [(2, 4), (0, 2)], id="out-of-order"
            ),
            pytest.param(
                6, [(1, 4), (3, 5)], [1, 2, 3, 4], [(0, 3), (2, 4)], id="overlapping"
            ),
            pytest.param(6, [(1, 3), (3, 5)], [1, 2, 3, 4], [(0, 4)], id="adjacent"),
            pytest.param(
                6, [(1, 5), (2, 3)], [1, 2, 3, 4], [(0, 4), (1, 2)], id="nested"
            ),
            pytest.param(5, [(-2, 5)], [3, 4], [(0, 2)], id="negative"),
            pytest.param(5, [(-99, -3)], [0, 1], [(0, 2)], id="negative-end"),
            pytest.param(3, [(0, 10**12)], [0, 1, 2], [(0, 3)], id="oversized"),
            pytest.param(
                5, [(2, 2), (4, 1), (7, 9), (0, 1)], [0], [(0, 1)], id="empty-ranges"
            ),
            pytest.param(3, [], [], [], id="nothing-referenced"),
        ],
    )
    def test_prunes_a_pool_and_rebases_refs_onto_it(
        self,
        pool_len: int,
        refs: list[tuple[int, int]],
        kept: list[int],
        rebased: list[tuple[int, int]],
    ) -> None:
        pool = list(range(pool_len))

        intervals = RefIntervals(refs, pool_len)

        assert not intervals.is_identity
        assert intervals.prune(pool) == kept
        assert intervals.rebase(refs) == rebased
        # The rebased refs select from the pruned pool what the refs selected.
        assert [entry for start, end in rebased for entry in kept[start:end]] == [
            entry for start, end in refs for entry in pool[start:end]
        ]

    @pytest.mark.parametrize(
        "refs",
        [
            pytest.param([(0, 4)], id="one-range"),
            pytest.param([(0, 4), (0, 4)], id="repeated"),
            pytest.param([(0, 3), (1, 4)], id="overlapping"),
            pytest.param([(2, 4), (0, 2)], id="adjacent"),
            pytest.param([(0, 4), (1, 2)], id="nested"),
        ],
    )
    def test_refs_selecting_the_whole_pool_as_written_change_nothing(
        self, refs: list[tuple[int, int]]
    ) -> None:
        intervals = RefIntervals(refs, 4)

        assert intervals.is_identity
        assert intervals.prune(list(range(4))) == [0, 1, 2, 3]
