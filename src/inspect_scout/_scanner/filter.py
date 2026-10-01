from typing import Literal, get_args

from .._transcript.types import EventFilter, EventType, MessageType


def _reject_bare_string(filter: object, param: str) -> None:
    """Reject a non-empty bare string filter other than "all".

    A string is iterable, so a filter like `assistant` would otherwise be read as
    its characters and rejected as a list of single letters, which says nothing
    about what the caller did wrong. The empty string is left alone so that it
    still reaches the existing "provide at least one filter" message, which is
    the right advice for it.
    """
    if isinstance(filter, str) and filter:
        raise ValueError(
            f'{param}={filter!r} is not a valid filter. Use "all", or a list, '
            f'for example ["{filter}"].'
        )


def normalize_messages_filter(
    filter: list[MessageType] | Literal["all"],
) -> list[MessageType] | Literal["all"]:
    if filter == "all":
        return filter
    _reject_bare_string(filter, "messages")
    uniq: list[MessageType] = []
    seen: set[MessageType] = set()
    for x in filter:
        if x not in seen:
            uniq.append(x)
            seen.add(x)
    validate_messages_filter(uniq)
    return uniq


def normalize_events_filter(
    filter: list[EventType] | Literal["all"],
) -> list[EventType] | Literal["all"]:
    if filter == "all":
        return filter
    _reject_bare_string(filter, "events")
    uniq: list[EventType] = []
    seen: set[EventType] = set()
    for x in filter:
        if x not in seen:
            uniq.append(x)
            seen.add(x)
    validate_events_filter(uniq)
    return uniq


def validate_messages_filter(filter: list[MessageType] | None) -> None:
    if filter is None:
        return
    # "all" is deliberately absent: it selects every message as a bare filter, but
    # inside a list it is matched against message roles, where nothing carries it.
    allowed: set[str] = {"system", "user", "assistant", "tool"}
    if not filter:
        raise ValueError("messages=[] is not allowed; provide at least one filter")
    bad = [x for x in filter if x not in allowed]
    if bad:
        raise ValueError(
            f"Invalid messages filter(s): {bad}. Allowed: {sorted(allowed)}"
        )


TIMELINE_DEFAULT_EVENTS: list[EventType] = [
    "model",
    "tool",
    "approval",
    "sentinel",
    "compaction",
    "branch",
    "error",
    "info",
    "span_begin",
    "span_end",
]


def widen_timeline_for_events(
    timeline: Literal[True] | list[EventType] | Literal["all"] | None,
    events: EventFilter,
) -> list[EventType] | Literal["all"] | None:
    """Widen a timeline filter to cover an explicit events selection.

    Timeline content is pruned by its own filter, and interleaved entries are
    rendered from the timeline -- so an event type present in ``events`` but
    absent from the timeline filter is dropped silently rather than rendered.
    ``timeline=True`` resolves to the default set, which excludes ``score``
    -- the case this exists for.
    """
    if timeline is True:
        timeline = normalize_timeline_filter(True)
    if timeline is None:
        return timeline
    if timeline == "all" or events == "all":
        return "all"
    if events is None:
        return timeline
    # Iterate the known event types rather than the selection: `events` admits
    # arbitrary strings, and only real event types can widen a timeline filter.
    selected = set(events)
    widened = list(timeline)
    for event_type in get_args(EventType):
        if event_type in selected and event_type not in widened:
            widened.append(event_type)
    return widened if len(widened) > len(timeline) else timeline


def normalize_timeline_filter(
    filter: Literal[True] | list[EventType] | Literal["all"],
) -> list[EventType] | Literal["all"]:
    if filter is True:
        return list(TIMELINE_DEFAULT_EVENTS)
    if filter == "all":
        return filter
    _reject_bare_string(filter, "timeline")
    uniq: list[EventType] = []
    seen: set[EventType] = set()
    for x in filter:
        if x not in seen:
            uniq.append(x)
            seen.add(x)
    validate_events_filter(uniq, "timeline")
    return uniq


def validate_events_filter(
    filter: list[EventType] | None, param: str = "events"
) -> None:
    """Validate an event-type list.

    ``normalize_timeline_filter`` reuses this validator, so ``param`` names the
    caller's own argument and a timeline filter is not reported as an events one.
    """
    if filter is None:
        return
    # "all" is deliberately absent: it selects every event as a bare filter, but
    # inside a list it is matched against event types, where nothing carries it.
    # Derived from EventType rather than duplicated: the two lists drifted apart
    # once already, leaving the literal narrower than what this accepted.
    allowed: set[str] = set(get_args(EventType))
    if not filter:
        raise ValueError(f"{param}=[] is not allowed; provide at least one filter")
    bad = [x for x in filter if x not in allowed]
    if bad:
        raise ValueError(
            f"Invalid {param} filter(s): {bad}. Allowed: {sorted(allowed)}"
        )
