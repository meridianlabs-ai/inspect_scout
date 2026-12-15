"""V3 message/call pool helpers.

The materialized load (load_filtered.py) expands pool refs with inspect_ai's
`expand_events` after validation, so events share validated pool entries. A
caller that asks it for the pools instead gets the refs left in place and the
pools pruned to what they select (`prune_pools`).
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Sequence
from typing import Any, NamedTuple, TypeVar

from inspect_ai.event import Event, ModelEvent

T = TypeVar("T")


def slice_positions(start: int, end: int, pool_len: int) -> range:
    """Positions that ``pool[start:end]`` selects from a pool of ``pool_len``.

    Spool-backed callers index by position rather than holding the list, so
    they must enumerate. A bare ``range(start, end)`` is not slicing: it
    addresses the wrong entries for a negative bound and walks the full span
    for a huge one.
    """
    start_index, stop_index, _ = slice(start, end).indices(pool_len)
    return range(start_index, stop_index)


class RefIntervals:
    """The pool entries a set of ref ranges selects, as merged intervals.

    A range selects what ``pool[start:end]`` does. Nothing here walks the
    positions of a range: a sample can hold enough ranges over one pool that
    their positions outnumber its bytes many thousands of times.

    Args:
        refs: Every ``(start, end)`` range into the pool.
        pool_len: Number of entries in the pool.
    """

    def __init__(self, refs: Iterable[tuple[int, int]], pool_len: int) -> None:
        self._pool_len = pool_len
        self._as_written = True
        selected: set[tuple[int, int]] = set()
        for start, end in refs:
            low, high, _ = slice(start, end).indices(pool_len)
            if low < high:
                selected.add((low, high))
            if low >= high or (low, high) != (start, end):
                self._as_written = False
        self._intervals: list[tuple[int, int]] = []
        for low, high in sorted(selected):
            if self._intervals and low <= self._intervals[-1][1]:
                last_low, last_high = self._intervals[-1]
                self._intervals[-1] = (last_low, max(last_high, high))
            else:
                self._intervals.append((low, high))
        # What rebasing subtracts from a position in each interval.
        self._starts = [low for low, _ in self._intervals]
        self._shifts: list[int] = []
        kept = 0
        for low, high in self._intervals:
            self._shifts.append(low - kept)
            kept += high - low

    @property
    def is_identity(self) -> bool:
        """Whether pruning the pool and rebasing the refs would change nothing.

        True when the ranges together select the whole pool and each names,
        in bounds, entries it selects, as in every log inspect_ai writes.
        """
        return self._as_written and self._intervals == [(0, self._pool_len)]

    def prune(self, pool: Sequence[T]) -> list[T]:
        """The entries of `pool` the ranges select, in pool order."""
        return [entry for low, high in self._intervals for entry in pool[low:high]]

    def rebase(self, refs: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
        """Ranges into the pruned pool that select what `refs` select.

        The entries come in the same order, repeats included. Ranges that
        select nothing are dropped and adjacent ones joined, as
        `condense_events` writes refs.

        Args:
            refs: Ranges from among those this was built from.
        """
        rebased: list[tuple[int, int]] = []
        for start, end in refs:
            low, high, _ = slice(start, end).indices(self._pool_len)
            if low >= high:
                continue
            # A range lies within exactly one merged interval.
            shift = self._shifts[bisect_right(self._starts, low) - 1]
            low, high = low - shift, high - shift
            if rebased and rebased[-1][1] == low:
                rebased[-1] = (rebased[-1][0], high)
            else:
                rebased.append((low, high))
        return rebased


class PrunedPools(NamedTuple):
    """Events and the pools their refs index into, after `prune_pools`."""

    events: list[Event]
    message_pool: list[dict[str, Any]]
    call_pool: list[Any]


def has_pool_refs(event: Event) -> bool:
    """Whether `expand_events` would expand `event` against non-empty pools.

    For a validated event; `reducer.event_has_pool_refs` reads a raw one.
    """
    return isinstance(event, ModelEvent) and (
        event.input_refs is not None
        or (event.call is not None and bool(event.call.call_refs))
    )


def prune_pools(
    events: list[Event], message_pool: list[dict[str, Any]], call_pool: list[Any]
) -> PrunedPools:
    """Prune pools to the entries the events' refs select, without expanding them.

    The refs counted are the ones `expand_events` expands: those of top-level
    model events (it does not walk `ToolEvent.events`), into a pool that has
    entries. Expanding the result gives the events that expanding `events`
    against the unpruned pools gives.

    Args:
        events: Validated events, their pool refs unexpanded.
        message_pool: The pool `ModelEvent.input_refs` index into.
        call_pool: The pool `ModelCall.call_refs` index into.

    Returns:
        The pools without the entries no ref selects, and the events with
        their refs rewritten onto them. Events whose refs already select a
        whole pool as written, as in every log inspect_ai writes, are
        returned as they are.
    """
    model_events = [event for event in events if isinstance(event, ModelEvent)]
    if message_pool:
        intervals = RefIntervals(
            (ref for event in model_events for ref in event.input_refs or ()),
            len(message_pool),
        )
        if not intervals.is_identity:
            message_pool = intervals.prune(message_pool)
            events = [_rebase_input_refs(event, intervals) for event in events]
    if call_pool:
        intervals = RefIntervals(
            (
                ref
                for event in model_events
                if event.call is not None
                for ref in event.call.call_refs or ()
            ),
            len(call_pool),
        )
        if not intervals.is_identity:
            call_pool = intervals.prune(call_pool)
            events = [_rebase_call_refs(event, intervals) for event in events]
    return PrunedPools(events, message_pool, call_pool)


def _rebase_input_refs(event: Event, intervals: RefIntervals) -> Event:
    """`event` with its `input_refs` rewritten onto the pruned message pool.

    Refs that select nothing are expanded here, to the empty input
    `expand_events` makes of them: it skips every ref once the pool is empty,
    as the pruned one may be.
    """
    if not isinstance(event, ModelEvent) or event.input_refs is None:
        return event
    refs = intervals.rebase(event.input_refs)
    return event.model_copy(
        update={"input_refs": refs} if refs else {"input": [], "input_refs": None}
    )


def _rebase_call_refs(event: Event, intervals: RefIntervals) -> Event:
    """`event` with its `call_refs` rewritten onto the pruned call pool.

    Refs that select nothing are expanded here, as for inputs: `expand_events`
    skips an empty `call_refs` whatever the pool holds.
    """
    if not isinstance(event, ModelEvent) or event.call is None:
        return event
    call = event.call
    if not call.call_refs:
        return event
    refs = intervals.rebase(call.call_refs)
    update: dict[str, Any] = (
        {"call_refs": refs}
        if refs
        else {
            "request": {**call.request, call.call_key or "messages": []},
            "call_refs": None,
            "call_key": None,
        }
    )
    return event.model_copy(update={"call": call.model_copy(update=update)})
