"""Tests for message extraction with compaction boundary handling."""

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Literal, Protocol

import pytest
from inspect_ai.event import CompactionEvent, Event, InfoEvent, ModelEvent, ToolEvent
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    ContentText,
    Model,
    ModelOutput,
    get_model,
)
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model_output import ChatCompletionChoice
from inspect_ai.tool import ToolInfo, ToolResult
from inspect_scout._scanner.extract import message_numbering
from inspect_scout._transcript.message_record import (
    MESSAGE_RECORD_SOURCE,
    message_record_event,
)
from inspect_scout._transcript.messages import (
    MessagesSegment,
    segment_messages,
    span_conversation,
    span_messages,
    span_tools,
    stream_segment_messages,
    transcript_messages,
)
from inspect_scout._transcript.timeline import (
    Timeline,
    TimelineEvent,
    TimelineMessages,
    TimelineSpan,
    timeline_filter,
    timeline_messages,
)
from inspect_scout._transcript.types import Transcript
from pydantic import ValidationError


def _make_model_event(
    input: Sequence[ChatMessage],
    output_content: str = "response",
    uuid: str | None = None,
    tools: list[ToolInfo] | None = None,
) -> ModelEvent:
    """Create a ModelEvent with the given input and output."""
    return ModelEvent(
        event="model",
        timestamp=datetime(2024, 1, 1),
        model="test-model",
        input=list(input),
        tools=tools or [],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(
            model="test-model",
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(content=output_content),
                    stop_reason="stop",
                )
            ],
        ),
        uuid=uuid,
    )


def _make_compaction_event(
    type: Literal["summary", "trim", "edit"] = "summary",
) -> CompactionEvent:
    """Create a CompactionEvent with the given type."""
    return CompactionEvent(
        event="compaction",
        timestamp=datetime(2024, 1, 1),
        type=type,
    )


def _make_tool_event(
    *,
    id: str = "tool-call-id",
    message_id: str | None = None,
    result: ToolResult = "result",
) -> ToolEvent:
    """Create a ToolEvent; `message_id` names the tool message that held its result."""
    return ToolEvent(
        event="tool",
        timestamp=datetime(2024, 1, 1),
        id=id,
        function="test_func",
        arguments={"arg": "value"},
        result=result,
        message_id=message_id,
    )


def _make_timeline_span(
    name: str,
    events: list[Event] | None = None,
    children: list[TimelineSpan] | None = None,
    *,
    utility: bool = False,
    span_id: str | None = None,
) -> TimelineSpan:
    """Helper to build a TimelineSpan with events and/or child spans."""
    content: list[TimelineEvent | TimelineSpan] = []
    if events:
        content.extend(TimelineEvent(event=e) for e in events)
    if children:
        content.extend(children)
    return TimelineSpan(
        id=span_id or f"span-{name}",
        name=name,
        span_type=None,
        content=content,
        utility=utility,
    )


# -- Shared messages for tests --

_sys = ChatMessageSystem(content="You are an assistant", id="sys-1")
_user1 = ChatMessageUser(content="Hello", id="u-1")
_user2 = ChatMessageUser(content="Continue", id="u-2")
_user3 = ChatMessageUser(content="Elaborate", id="u-3")
_asst1 = ChatMessageAssistant(content="Hi there", id="a-1")
_asst2 = ChatMessageAssistant(content="Here is more", id="a-2")


# -- span_messages tests --


def test_no_compaction() -> None:
    """Events with no compaction return messages from the last ModelEvent."""
    events: list[Event] = [
        _make_model_event(
            input=[_sys, _user1],
            output_content="First response",
        ),
        _make_model_event(
            input=[_sys, _user1, _asst1, _user2],
            output_content="Second response",
        ),
    ]

    result = span_messages(events)

    # Last ModelEvent's input + output
    assert len(result) == 5  # sys, user1, asst1, user2, output
    assert result[0].role == "system"
    assert result[1] is _user1
    assert result[3] is _user2
    assert result[4].role == "assistant"
    assert result[4].text == "Second response"


def test_summary_compaction() -> None:
    """Summary compaction grafts pre + post messages into one merged list."""
    _u_sum = ChatMessageUser(content="Summary of prior", id="u-sum")
    events: list[Event] = [
        _make_model_event(
            input=[_sys, _user1],
            output_content="Pre-compaction answer",
        ),
        _make_model_event(
            input=[_sys, _user1, _asst1, _user2],
            output_content="More pre-compaction",
        ),
        _make_compaction_event(type="summary"),
        _make_model_event(
            input=[_sys, _u_sum],
            output_content="Post-compaction answer",
        ),
    ]

    result = span_messages(events)

    # Pre-compaction (last pre-compaction ModelEvent's input + output)
    # + post-compaction (input + output), all merged
    assert result[0].role == "system"
    assert result[1] is _user1
    assert result[2] is _asst1
    assert result[3] is _user2
    assert result[4].text == "More pre-compaction"  # pre output
    # Post-compaction segment grafted on
    assert result[5].role == "system"
    assert result[6] is _u_sum
    assert result[-1].text == "Post-compaction answer"  # post output


def test_trim_compaction() -> None:
    """Trim compaction merges trimmed prefix + post-compaction messages."""
    # Pre-compaction: [sys, u1, a1, u2] — full conversation
    # Post-compaction: [a1, u2, u3] — sys and u1 were trimmed
    pre_msgs: list[ChatMessage] = [_sys, _user1, _asst1, _user2]
    post_msgs: list[ChatMessage] = [_asst1, _user2, _user3]

    events: list[Event] = [
        _make_model_event(input=pre_msgs, output_content="Before trim"),
        _make_compaction_event(type="trim"),
        _make_model_event(input=post_msgs, output_content="After trim"),
    ]

    result = span_messages(events)

    # Trimmed prefix [sys, u1] + post-compaction input [a1, u2, u3] + output
    assert result[0] is _sys
    assert result[1] is _user1
    assert result[2] is _asst1
    assert result[3] is _user2
    assert result[4] is _user3
    assert result[-1].text == "After trim"
    assert len(result) == 6  # prefix(2) + post input(3) + post output(1)


def test_edit_compaction() -> None:
    """Edit compaction is transparent — returns last ModelEvent's messages."""
    events: list[Event] = [
        _make_model_event(input=[_sys, _user1], output_content="Before edit"),
        _make_compaction_event(type="edit"),
        _make_model_event(
            input=[_sys, _user1, _asst1, _user2],
            output_content="After edit",
        ),
    ]

    result = span_messages(events)

    assert result[-1].text == "After edit"
    assert len(result) == 5  # sys, u1, a1, u2, output


def test_multiple_compactions() -> None:
    """Two summary compactions graft all three segments together."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Seg 2"),
    ]

    result = span_messages(events)

    # All grafted: [u1, "Seg 0", u2, "Seg 1", u3, "Seg 2"]
    assert result[0] is _user1
    assert result[1].text == "Seg 0"
    assert result[2] is _user2
    assert result[3].text == "Seg 1"
    assert result[4] is _user3
    assert result[5].text == "Seg 2"
    assert len(result) == 6


def test_empty_segment_omitted() -> None:
    """No ModelEvents before a compaction boundary — nothing grafted."""
    events: list[Event] = [
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user1], output_content="Only segment"),
    ]

    result = span_messages(events)

    assert result[-1].text == "Only segment"
    assert len(result) == 2  # u1 + output


def test_non_model_events_ignored() -> None:
    """ToolEvents and other events are ignored."""
    events: list[Event] = [
        _make_tool_event(),
        _make_model_event(input=[_user1], output_content="Response"),
        _make_tool_event(),
    ]

    result = span_messages(events)

    assert result[-1].text == "Response"
    assert len(result) == 2


def test_trim_empty_prefix() -> None:
    """Trim where all messages survive — no prefix prepended."""
    msgs: list[ChatMessage] = [_sys, _user1]

    events: list[Event] = [
        _make_model_event(input=msgs, output_content="Before trim"),
        _make_compaction_event(type="trim"),
        _make_model_event(input=msgs + [_user2], output_content="After trim"),
    ]

    result = span_messages(events)

    # No prefix, just the post-compaction messages
    assert result[-1].text == "After trim"
    assert result[0] is _sys
    assert result[1] is _user1
    assert result[2] is _user2


def test_trim_prefix_id_matching() -> None:
    """Trim prefix is found via message id matching."""
    a = ChatMessageUser(content="Message A", id="id-a")
    b = ChatMessageUser(content="Message B", id="id-b")
    c = ChatMessageUser(content="Message C", id="id-c")
    d = ChatMessageUser(content="Message D", id="id-d")
    e = ChatMessageUser(content="Message E", id="id-e")

    # Pre: [a, b, c, d], Post: [c, d, e] — a and b were trimmed
    events: list[Event] = [
        _make_model_event(input=[a, b, c, d], output_content="Before"),
        _make_compaction_event(type="trim"),
        _make_model_event(input=[c, d, e], output_content="After"),
    ]

    result = span_messages(events)

    # prefix [a, b] + post [c, d, e] + output
    assert result[0] is a
    assert result[1] is b
    assert result[2] is c
    assert result[3] is d
    assert result[4] is e
    assert result[-1].text == "After"
    assert len(result) == 6


def test_no_events() -> None:
    """Empty event list produces empty result."""
    assert span_messages([]) == []


def test_no_model_events() -> None:
    """Only compaction events produce empty result."""
    events: list[Event] = [
        _make_compaction_event(type="summary"),
        _make_compaction_event(type="trim"),
    ]

    assert span_messages(events) == []


def test_span_messages_from_timeline_span() -> None:
    """Accepts TimelineSpan and extracts events from its content."""
    span = _make_timeline_span(
        "Agent",
        events=[
            _make_model_event(input=[_user1], output_content="From span"),
        ],
    )

    result = span_messages(span)

    assert result[0] is _user1
    assert result[-1].text == "From span"
    assert len(result) == 2


def test_span_messages_compaction_last() -> None:
    """compaction="last" returns only the last ModelEvent's messages."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Final"),
    ]

    result = span_messages(events, compaction="last")

    # Only the last ModelEvent's input + output
    assert result[0] is _user3
    assert result[-1].text == "Final"
    assert len(result) == 2


def test_span_messages_compaction_int_1_same_as_last() -> None:
    """compaction=1 behaves identically to compaction="last"."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Final"),
    ]

    result = span_messages(events, compaction=1)

    assert result[0] is _user3
    assert result[-1].text == "Final"
    assert len(result) == 2


def test_span_messages_compaction_last_2_regions() -> None:
    """compaction=2 keeps the last two compaction regions."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Seg 2"),
    ]

    result = span_messages(events, compaction=2)

    # Should include regions 1 and 2 (the last two), merged via summary graft.
    # Region 1: [u2, "Seg 1"], Region 2: [u3, "Seg 2"]
    assert result[0] is _user2
    assert result[1].text == "Seg 1"
    assert result[2] is _user3
    assert result[3].text == "Seg 2"
    assert len(result) == 4


def test_span_messages_compaction_int_exceeds_regions() -> None:
    """compaction=N where N >= number of regions returns everything (like "all")."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
    ]

    result_int = span_messages(events, compaction=10)
    result_all = span_messages(events, compaction="all")

    assert len(result_int) == len(result_all)
    assert [m.text for m in result_int] == [m.text for m in result_all]


def test_span_messages_compaction_int_with_trim() -> None:
    """compaction=2 with a trim boundary correctly merges the last 2 regions."""
    pre_msgs: list[ChatMessage] = [_sys, _user1, _asst1, _user2]
    post_msgs: list[ChatMessage] = [_asst1, _user2, _user3]

    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Region 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=pre_msgs, output_content="Region 1"),
        _make_compaction_event(type="trim"),
        _make_model_event(input=post_msgs, output_content="Region 2"),
    ]

    # Last 2 regions: region 1 and region 2, joined by a trim boundary
    result = span_messages(events, compaction=2)

    # Should have trim prefix [sys, u1] + post input [a1, u2, u3] + output
    assert result[0] is _sys
    assert result[1] is _user1
    assert result[2] is _asst1
    assert result[-1].text == "Region 2"


def test_span_messages_compaction_int_no_compaction_events() -> None:
    """compaction=N with no CompactionEvents returns all messages (single region)."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Only response"),
    ]

    result = span_messages(events, compaction=1)

    assert result[0] is _user1
    assert result[-1].text == "Only response"
    assert len(result) == 2


def test_span_messages_compaction_last_with_trim() -> None:
    """compaction="last" ignores trim boundaries too."""
    pre_msgs: list[ChatMessage] = [_sys, _user1, _asst1, _user2]
    post_msgs: list[ChatMessage] = [_asst1, _user2, _user3]

    events: list[Event] = [
        _make_model_event(input=pre_msgs, output_content="Before"),
        _make_compaction_event(type="trim"),
        _make_model_event(input=post_msgs, output_content="After"),
    ]

    result = span_messages(events, compaction="last")

    # Only the last ModelEvent: post input + output
    assert result[0] is _asst1
    assert result[-1].text == "After"
    assert len(result) == 4  # a1, u2, u3, output


# -- trailing tool results --


@pytest.mark.parametrize("compaction", ["all", "last"])
def test_span_messages_appends_trailing_tool_result(
    compaction: Literal["all", "last"],
) -> None:
    """A tool result after the last call is rebuilt from its ToolEvent, in every mode."""
    events: list[Event] = [
        _make_model_event([_user1], output_content="Seg 0"),
        _make_compaction_event(),
        _make_model_event([_user2], output_content="Calling"),
        _make_tool_event(id="call-1", message_id="t-1", result="42"),
    ]

    result = span_messages(events, compaction=compaction)

    assert result[-2].text == "Calling"
    tail = result[-1]
    assert isinstance(tail, ChatMessageTool)
    assert (tail.id, tail.tool_call_id, tail.function, tail.content) == (
        "t-1",
        "call-1",
        "test_func",
        "42",
    )


@pytest.mark.parametrize(
    "events,expected",
    [
        pytest.param(
            [_make_model_event([_user1]), _make_tool_event(id="call-1")],
            ["user", "assistant"],
            id="no-message-id",
        ),
        pytest.param(
            [
                _make_tool_event(id="call-1", message_id="t-1"),
                _make_model_event([_user1]),
            ],
            ["user", "assistant"],
            id="before-the-last-call",
        ),
        pytest.param(
            [
                _make_model_event(
                    [
                        _user1,
                        ChatMessageTool(content="1", tool_call_id="call-1", id="t-0"),
                    ]
                ),
                _make_tool_event(id="call-1", message_id="t-1"),
            ],
            ["user", "tool", "assistant"],
            id="already-answered",
        ),
        pytest.param(
            [_make_tool_event(id="call-1", message_id="t-1")],
            [],
            id="no-model-call",
        ),
    ],
)
def test_span_messages_leaves_out_other_tool_events(
    events: list[Event], expected: list[str]
) -> None:
    """Only a trailing ToolEvent that names its message adds a tool message."""
    assert [m.role for m in span_messages(events)] == expected


@pytest.mark.parametrize(
    "result,expected",
    [
        ("text", "text"),
        (3, "3"),
        (True, "True"),
        (ContentText(text="x"), [ContentText(text="x")]),
        ([ContentText(text="x")], [ContentText(text="x")]),
    ],
)
def test_trailing_tool_result_content(
    result: ToolResult, expected: str | list[ContentText]
) -> None:
    """The result becomes tool message content as inspect_ai would send it."""
    events: list[Event] = [
        _make_model_event([_user1]),
        _make_tool_event(id="call-1", message_id="t-1", result=result),
    ]

    assert span_messages(events)[-1].content == expected


def test_span_conversation_trailing_tool_result_has_no_source_event() -> None:
    """The rebuilt message is in `messages` but comes from no model event."""
    events: list[Event] = [
        _make_model_event([_user1], uuid="m1"),
        _make_tool_event(id="call-1", message_id="t-1"),
    ]

    result = span_conversation(events)

    assert [m.role for m in result.messages] == ["user", "assistant", "tool"]
    assert [e.uuid for e in result.model_events] == ["m1"]


def test_span_messages_split_compactions_trailing_tool_result_in_last_region() -> None:
    events: list[Event] = [
        _make_model_event([_user1]),
        _make_compaction_event(),
        _make_model_event([_user2]),
        _make_tool_event(id="call-1", message_id="t-1"),
    ]

    regions = span_messages(events, split_compactions=True)

    assert [[m.role for m in r] for r in regions] == [
        ["user", "assistant"],
        ["user", "assistant", "tool"],
    ]


def test_span_messages_trailing_tool_result_from_timeline_span() -> None:
    span = _make_timeline_span(
        "Agent",
        events=[
            _make_model_event([_user1]),
            _make_tool_event(id="call-1", message_id="t-1"),
        ],
    )

    assert [m.role for m in span_messages(span)] == ["user", "assistant", "tool"]


# -- recorded messages --

_trailing_user = ChatMessageUser(content="Any update?", id="u-9")
_trailing_error = ChatMessageSystem(content="stream interrupted", id="s-9")


def _make_message_record(message: ChatMessage) -> InfoEvent:
    return message_record_event(message, timestamp=datetime(2024, 1, 1))


@pytest.mark.parametrize("compaction", ["all", "last"])
def test_span_messages_appends_recorded_messages_after_last_call(
    compaction: Literal["all", "last"],
) -> None:
    """Messages recorded after the last call follow it, in event order, in every mode."""
    events: list[Event] = [
        _make_model_event([_user1], output_content="Seg 0"),
        _make_compaction_event(),
        _make_model_event([_user2], output_content="Calling"),
        _make_tool_event(id="call-1", message_id="t-1", result="42"),
        _make_message_record(_trailing_error),
        _make_message_record(_trailing_user),
    ]

    result = span_messages(events, compaction=compaction)

    assert result[-4].text == "Calling"
    assert isinstance(result[-3], ChatMessageTool)
    assert result[-2:] == [_trailing_error, _trailing_user]


@pytest.mark.parametrize(
    "events,expected",
    [
        pytest.param(
            [_make_message_record(_trailing_user), _make_model_event([_user1])],
            ["user", "assistant"],
            id="before-the-last-call",
        ),
        pytest.param(
            [_make_message_record(_trailing_user)],
            ["user"],
            id="no-model-call",
        ),
        pytest.param(
            [
                _make_tool_event(id="call-1", message_id="t-1"),
                _make_message_record(_trailing_user),
            ],
            ["user"],
            id="no-model-call-for-a-tool-result-to-answer",
        ),
        pytest.param(
            [
                _make_model_event([_user1]),
                InfoEvent(timestamp=datetime(2024, 1, 1), source="x", data="note"),
            ],
            ["user", "assistant"],
            id="other-info-event",
        ),
    ],
)
def test_span_messages_reads_records_after_the_last_call_or_alone(
    events: list[Event], expected: list[str]
) -> None:
    """A record before the last call is in that call's input; alone, it is the conversation."""
    assert [m.role for m in span_messages(events)] == expected


def test_span_conversation_recorded_message_has_no_source_event() -> None:
    events: list[Event] = [
        _make_model_event([_user1], uuid="m1"),
        _make_message_record(_trailing_user),
    ]

    result = span_conversation(events)

    assert [m.role for m in result.messages] == ["user", "assistant", "user"]
    assert [e.uuid for e in result.model_events] == ["m1"]


@pytest.mark.parametrize(
    "events,expected",
    [
        pytest.param(
            [
                _make_model_event([_user1]),
                _make_compaction_event(),
                _make_model_event([_user2]),
                _make_message_record(_trailing_user),
            ],
            [["user", "assistant"], ["user", "assistant", "user"]],
            id="joins-the-last-region",
        ),
        pytest.param(
            [_make_message_record(_trailing_user)],
            [["user"]],
            id="a-region-of-its-own-with-no-call",
        ),
    ],
)
def test_span_messages_split_compactions_recorded_message(
    events: list[Event], expected: list[list[str]]
) -> None:
    regions = span_messages(events, split_compactions=True)

    assert [[m.role for m in r] for r in regions] == expected


def test_span_messages_rejects_malformed_record() -> None:
    malformed = InfoEvent(
        timestamp=datetime(2024, 1, 1),
        source=MESSAGE_RECORD_SOURCE,
        data={"text": "Any update?"},
    )

    with pytest.raises(ValidationError):
        span_messages([_make_model_event([_user1]), malformed])


# -- span_tools tests --


@pytest.mark.parametrize(
    "events,compaction,expected",
    [
        pytest.param(
            [
                _make_model_event([_sys, _user1], uuid="m1"),
                _make_model_event([_sys, _user1, _asst1, _user2], uuid="m2"),
            ],
            "all",
            ["m2"],
            id="no_compaction",
        ),
        pytest.param(
            [
                _make_model_event([_sys, _user1], uuid="m1"),
                _make_compaction_event("summary"),
                _make_model_event([_sys, _user2], uuid="m2"),
            ],
            "all",
            ["m1", "m2"],
            id="summary",
        ),
        pytest.param(
            [
                _make_model_event([_sys, _user1, _asst1, _user2], uuid="m1"),
                _make_compaction_event("trim"),
                _make_model_event([_asst1, _user2, _user3], uuid="m2"),
            ],
            "all",
            ["m1", "m2"],
            id="trim",
        ),
        pytest.param(
            [
                _make_model_event([_sys, _user1], uuid="m1"),
                _make_compaction_event("trim"),
                _make_model_event([_sys, _user1, _user2], uuid="m2"),
            ],
            "all",
            ["m2"],
            id="trim_nothing_trimmed",
        ),
        pytest.param(
            [
                _make_model_event([_sys, _user1], uuid="m1"),
                _make_compaction_event("summary"),
                _make_model_event([_sys, _user2], uuid="m2"),
            ],
            "last",
            ["m2"],
            id="last",
        ),
        pytest.param([], "all", [], id="no_events"),
    ],
)
def test_span_conversation_records_source_events(
    events: list[Event],
    compaction: Literal["all", "last"],
    expected: list[str],
) -> None:
    result = span_conversation(events, compaction=compaction)

    assert [e.uuid for e in result.model_events] == expected


def _tool(name: str, description: str = "") -> ToolInfo:
    return ToolInfo(name=name, description=description or f"{name} tool")


def test_span_tools_dedup_last_wins() -> None:
    """Tools are deduped by name across ModelEvents, last definition wins."""
    t_search_v1 = _tool("search", "v1")
    t_search_v2 = _tool("search", "v2")
    t_write = _tool("write")
    events: list[Event] = [
        _make_model_event(input=[_user1], tools=[t_search_v1]),
        _make_tool_event(),  # ignored
        _make_model_event(input=[_user2], tools=[t_search_v2, t_write]),
    ]

    result = span_tools(events)

    assert [t.name for t in result] == ["search", "write"]
    assert result[0].description == "v2"  # last-seen wins
    assert result[1] is t_write


def test_span_tools_from_timeline_span() -> None:
    """Accepts TimelineSpan and extracts tools from its ModelEvents."""
    t_bash = _tool("bash")
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], tools=[t_bash])],
    )

    result = span_tools(span)

    assert result == [t_bash]


def test_span_tools_empty() -> None:
    """No ModelEvents (or none with tools) → empty list."""
    assert span_tools([]) == []
    assert span_tools([_make_model_event(input=[_user1])]) == []


# -- segment_messages / stream_segment_messages tests --
#
# The two segmenters share a behavioral contract, so most tests are
# parametrized over a `segmenter` axis: "batch" runs `segment_messages` on a
# list, "stream" runs `stream_segment_messages` on an async iterator.


async def _make_source(
    msgs: list[ChatMessage],
) -> AsyncIterator[ChatMessage]:
    """Turn a plain list into an async iterator."""
    for msg in msgs:
        yield msg


class _Segmenter(Protocol):
    """Runs one of the two message segmenters over a message list."""

    async def __call__(
        self,
        msgs: list[ChatMessage],
        *,
        model: Model | None = None,
        context_window: int | None = None,
    ) -> list[MessagesSegment]: ...


async def _segment_batch(
    msgs: list[ChatMessage] | list[Event],
    *,
    model: Model | None = None,
    context_window: int | None = None,
) -> list[MessagesSegment]:
    """Collect all MessagesSegment from segment_messages (list input)."""
    model = model or get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    return [
        seg
        async for seg in segment_messages(
            msgs,
            messages_as_str=msgs_as_str,
            model=model,
            context_window=context_window,
        )
    ]


async def _segment_stream(
    msgs: list[ChatMessage],
    *,
    model: Model | None = None,
    context_window: int | None = None,
) -> list[MessagesSegment]:
    """Collect all MessagesSegment from stream_segment_messages (async input)."""
    model = model or get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    return [
        seg
        async for seg in stream_segment_messages(
            _make_source(msgs),
            messages_as_str=msgs_as_str,
            model=model,
            context_window=context_window,
        )
    ]


segmenter_axis = pytest.mark.parametrize(
    "segmenter",
    [
        pytest.param(_segment_batch, id="batch"),
        pytest.param(_segment_stream, id="stream"),
    ],
)


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_single_segment(segmenter: _Segmenter) -> None:
    """Small message list fits in budget → single MessagesSegment."""
    msgs: list[ChatMessage] = [_user1, _asst1, _user2]
    results = await segmenter(msgs, context_window=10_000)

    assert len(results) == 1
    assert results[0].segment == 0
    assert len(results[0].messages) == 3
    assert results[0].messages[0] is _user1
    assert results[0].messages[1] is _asst1
    assert results[0].messages[2] is _user2


@pytest.mark.anyio
async def test_segment_messages_renders_text() -> None:
    """Rendered text contains [M1], [M2] etc. from message_numbering()."""
    msgs: list[ChatMessage] = [_user1, _asst1]
    results = await _segment_batch(msgs, context_window=10_000)

    assert len(results) == 1
    text = results[0].messages_str
    assert "[M1]" in text
    assert "[M2]" in text


@pytest.mark.anyio
async def test_segment_messages_with_events() -> None:
    """Events with compaction → merged via span_messages, then chunked."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
    ]
    results = await _segment_batch(events, context_window=10_000)

    # Now produces a single merged segment (not two separate segments)
    assert len(results) == 1
    assert results[0].segment == 0
    # Contains messages from both pre and post compaction
    texts = [m.text for m in results[0].messages]
    assert "Hello" in texts  # _user1
    assert "Continue" in texts  # _user2


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_chunking(segmenter: _Segmenter) -> None:
    """Large messages exceeding budget → multiple chunks, numbered continuously."""
    long_text = "word " * 100  # ~100 tokens
    msgs: list[ChatMessage] = [
        ChatMessageUser(content=long_text, id="long-1"),
        ChatMessageUser(content=long_text, id="long-2"),
        ChatMessageUser(content=long_text, id="long-3"),
    ]
    # Set budget so each message is its own segment (budget < single message tokens)
    # 80% of 50 = 40 tokens, each message is ~100+ tokens
    results = await segmenter(msgs, context_window=50)

    assert len(results) == 3
    assert results[0].segment == 0
    assert results[1].segment == 1
    assert results[2].segment == 2
    assert len(results[0].messages) == 1
    assert len(results[1].messages) == 1
    assert len(results[2].messages) == 1
    # Message numbering is continuous across chunks.
    assert "[M1]" in results[0].messages_str
    assert "[M2]" in results[1].messages_str
    assert "[M3]" in results[2].messages_str


@pytest.mark.anyio
async def test_segment_messages_events_with_chunking() -> None:
    """Events with compaction merged then chunked by token budget."""
    long_text = "word " * 100
    events: list[Event] = [
        _make_model_event(
            input=[ChatMessageUser(content=long_text, id="a")],
            output_content=long_text,
        ),
        _make_compaction_event(type="summary"),
        _make_model_event(
            input=[ChatMessageUser(content=long_text, id="b")],
            output_content=long_text,
        ),
    ]
    results = await _segment_batch(events, context_window=50)

    # Messages are merged then chunked — segment counter should be
    # monotonically increasing
    segments = [r.segment for r in results]
    assert segments == sorted(segments)
    assert len(set(segments)) == len(segments)  # All unique
    assert len(results) >= 2  # Merged messages should still exceed budget


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_counts_in_chunks(
    segmenter: _Segmenter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Token counting batches messages into chunks, not one call per message."""
    model = get_model("mockllm/model")
    count_calls: list[str] = []
    original_count = model.count_tokens

    async def spy_count_tokens(
        input: str | list[ChatMessage],
        config: GenerateConfig | None = None,
    ) -> int:
        assert isinstance(input, str)
        count_calls.append(input)
        return await original_count(input, config)

    monkeypatch.setattr(model, "count_tokens", spy_count_tokens)

    msgs: list[ChatMessage] = [
        ChatMessageUser(content=f"Message number {i}", id=f"m-{i}") for i in range(50)
    ]
    results = await segmenter(msgs, model=model, context_window=100_000)

    # All 50 messages fit in a single chunk → a single count_tokens call
    assert len(count_calls) == 1
    assert len(results) == 1
    assert len(results[0].messages) == 50


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_empty_input(segmenter: _Segmenter) -> None:
    """Empty input yields nothing."""
    results = await segmenter([], context_window=10_000)
    assert results == []


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_skips_empty_renders(segmenter: _Segmenter) -> None:
    """System messages excluded by default preprocessor are skipped."""
    msgs: list[ChatMessage] = [_sys, _user1]
    results = await segmenter(msgs, context_window=10_000)

    assert len(results) == 1
    assert len(results[0].messages) == 1
    assert results[0].messages[0] is _user1
    assert "[M1]" in results[0].messages_str


# -- stream_segment_messages-only tests --


@pytest.mark.anyio
async def test_stream_segment_messages_releases_early() -> None:
    """First segment is yielded before the source iterator is exhausted."""
    long_text = "word " * 100  # ~100 tokens, forces one message per segment
    total_messages = 6
    read = 0

    async def source() -> AsyncIterator[ChatMessage]:
        nonlocal read
        for i in range(total_messages):
            read += 1
            yield ChatMessageUser(content=long_text, id=f"long-{i}")

    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()

    segments_seen = 0
    async for _seg in stream_segment_messages(
        source(),
        messages_as_str=msgs_as_str,
        model=model,
        context_window=50,
    ):
        segments_seen += 1
        if segments_seen == 1:
            # Segment 0 holds the first message; the third is what closed
            # the chunk that overflowed it. Nothing beyond that is read.
            assert read == 3
            break

    assert segments_seen == 1


@pytest.mark.anyio
async def test_stream_segment_messages_equivalence() -> None:
    """Streamed segmentation matches batch segmentation on the same input."""
    msgs: list[ChatMessage] = [
        ChatMessageUser(content=f"Message number {i} " * 10, id=f"m-{i}")
        for i in range(20)
    ]

    batch_results = await _segment_batch(msgs, context_window=500)
    stream_results = await _segment_stream(msgs, context_window=500)

    # Budget should be small enough to force multiple segments.
    assert len(batch_results) >= 3

    # Streamed output equals batch output: same segment indices, same
    # rendered text, same messages.
    assert [seg.segment for seg in stream_results] == [
        seg.segment for seg in batch_results
    ]
    assert [seg.messages_str for seg in stream_results] == [
        seg.messages_str for seg in batch_results
    ]
    assert [seg.messages for seg in stream_results] == [
        seg.messages for seg in batch_results
    ]


# -- timeline_messages tests --


async def _collect_timeline(
    timeline: Timeline | TimelineSpan,
    *,
    context_window: int = 10_000,
    depth: int | None = None,
    include_utility: bool = False,
) -> list[TimelineMessages]:
    """Helper to collect all TimelineMessages from timeline_messages."""
    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    results: list[TimelineMessages] = []
    async for seg in timeline_messages(
        timeline,
        messages_as_str=msgs_as_str,
        model=model,
        context_window=context_window,
        depth=depth,
        include_utility=include_utility,
    ):
        results.append(seg)
    return results


@pytest.mark.anyio
async def test_timeline_messages_single_span() -> None:
    """Single span with events → yields TimelineMessages with correct span."""
    span = _make_timeline_span(
        "Agent",
        events=[
            _make_model_event(input=[_user1], output_content="Response"),
        ],
    )
    results = await _collect_timeline(span)

    assert len(results) == 1
    assert isinstance(results[0], TimelineMessages)
    assert results[0].span is span
    assert "[M1]" in results[0].messages_str


@pytest.mark.anyio
async def test_timeline_messages_nested_spans() -> None:
    """Child spans visited recursively in depth-first order."""
    child1 = _make_timeline_span(
        "Child1",
        events=[_make_model_event(input=[_user1], output_content="From child1")],
    )
    child2 = _make_timeline_span(
        "Child2",
        events=[_make_model_event(input=[_user2], output_content="From child2")],
    )
    root = _make_timeline_span("Root", children=[child1, child2])

    results = await _collect_timeline(root)

    assert len(results) == 2
    assert results[0].span is child1
    assert results[1].span is child2


@pytest.mark.anyio
async def test_timeline_messages_include_none_skips_utility() -> None:
    """Default filter skips utility spans."""
    utility_span = _make_timeline_span(
        "Helper",
        events=[_make_model_event(input=[_user1], output_content="Utility response")],
        utility=True,
    )
    normal_span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user2], output_content="Normal response")],
    )
    root = _make_timeline_span("Root", children=[utility_span, normal_span])

    results = await _collect_timeline(root)

    assert len(results) == 1
    assert results[0].span is normal_span

    with_utility = await _collect_timeline(root, include_utility=True)

    assert [seg.span for seg in with_utility] == [utility_span, normal_span]
    assert "Utility response" in with_utility[0].messages_str


@pytest.mark.anyio
async def test_timeline_messages_include_none_skips_empty() -> None:
    """Default filter skips container spans with no direct ModelEvents."""
    child = _make_timeline_span(
        "Child",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )
    container = _make_timeline_span("Container", children=[child])

    results = await _collect_timeline(container)

    assert len(results) == 1
    assert results[0].span is child


@pytest.mark.anyio
async def test_timeline_messages_scans_span_of_recorded_messages_alone() -> None:
    """A span with a recorded message but no model call is scannable.

    It is a conversation of its own (a prompt that was never answered) and
    consumes a depth level like any other scannable span.
    """
    child = _make_timeline_span("Child", events=[_make_message_record(_trailing_user)])
    parent = _make_timeline_span(
        "Parent", events=[_make_model_event([_user1])], children=[child]
    )

    results = await _collect_timeline(parent)
    assert [(r.span, r.messages) for r in results] == [
        (parent, [_user1, results[0].messages[1]]),
        (child, [_trailing_user]),
    ]
    assert [r.span for r in await _collect_timeline(parent, depth=1)] == [parent]


@pytest.mark.anyio
async def test_filter_timeline_by_name() -> None:
    """filter_timeline prunes spans not matching the predicate."""
    build_span = _make_timeline_span(
        "Build",
        events=[_make_model_event(input=[_user1], output_content="Building")],
    )
    test_span = _make_timeline_span(
        "Test",
        events=[_make_model_event(input=[_user2], output_content="Testing")],
    )
    root = _make_timeline_span("Root", children=[build_span, test_span])
    tl = Timeline(name="t", description="", root=root)

    filtered = timeline_filter(tl, lambda s: s.name.lower() == "build")
    results = await _collect_timeline(filtered)

    assert len(results) == 1
    assert results[0].span.name == "build"


@pytest.mark.anyio
async def test_filter_timeline_by_span_type() -> None:
    """filter_timeline with span_type predicate."""
    agent_span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Agent response")],
    )
    agent_span.span_type = "agent"
    other_span = _make_timeline_span(
        "Other",
        events=[_make_model_event(input=[_user2], output_content="Other response")],
    )
    root = _make_timeline_span("Root", children=[agent_span, other_span])
    tl = Timeline(name="t", description="", root=root)

    filtered = timeline_filter(tl, lambda s: s.span_type == "agent")
    results = await _collect_timeline(filtered)

    assert len(results) == 1
    assert results[0].span.name == "agent"


def test_filter_timeline_prunes_subtrees() -> None:
    """Non-matching spans and their children are removed."""
    grandchild = _make_timeline_span(
        "Grandchild",
        events=[_make_model_event(input=[_user1], output_content="Deep")],
    )
    parent = _make_timeline_span("Parent", children=[grandchild])
    sibling = _make_timeline_span(
        "Sibling",
        events=[_make_model_event(input=[_user2], output_content="Sibling")],
    )
    root = _make_timeline_span("Root", children=[parent, sibling])
    tl = Timeline(name="t", description="", root=root)

    # Prune "Parent" — grandchild should also be gone
    filtered = timeline_filter(tl, lambda s: s.name != "parent")
    child_spans = [
        item for item in filtered.root.content if isinstance(item, TimelineSpan)
    ]
    assert len(child_spans) == 1
    assert child_spans[0].name == "sibling"


def test_filter_timeline_preserves_events() -> None:
    """TimelineEvent items in parent content are kept after filtering."""
    child = _make_timeline_span(
        "Child",
        events=[_make_model_event(input=[_user1], output_content="Child")],
    )
    root = _make_timeline_span(
        "Root",
        events=[_make_model_event(input=[_user2], output_content="Root event")],
        children=[child],
    )
    tl = Timeline(name="t", description="", root=root)

    # Remove child span — root's own events should remain
    filtered = timeline_filter(tl, lambda s: s.name != "Child")
    events = [item for item in filtered.root.content if isinstance(item, TimelineEvent)]
    assert len(events) >= 1


@pytest.mark.anyio
async def test_timeline_messages_from_timeline_object() -> None:
    """Accepts Timeline (extracts .root)."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )
    tl = Timeline(name="Default", description="", root=span)

    results = await _collect_timeline(tl)

    assert len(results) == 1
    assert results[0].span is span


@pytest.mark.anyio
async def test_timeline_messages_depth_1_skips_synthetic_root() -> None:
    """depth=1 yields the outermost scannable spans, not the synthetic root.

    The synthetic root from ``timeline_build`` has no direct ModelEvents
    (events live in agent children). depth=1 must reach the first
    scannable level under that root rather than yielding nothing.
    """
    a = _make_timeline_span(
        "A",
        events=[_make_model_event(input=[_user1], output_content="From A")],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user2], output_content="From B")],
    )
    root = _make_timeline_span("Root", children=[a, b])  # no direct events

    results = await _collect_timeline(root, depth=1)

    assert len(results) == 2
    assert results[0].span is a
    assert results[1].span is b


@pytest.mark.anyio
async def test_timeline_messages_depth_2_with_synthetic_root() -> None:
    """depth=2 reaches scannable grandchildren under a synthetic root."""
    e = _make_timeline_span(
        "E",
        events=[_make_model_event(input=[_user1], output_content="From E")],
    )
    c = _make_timeline_span(
        "C",
        events=[_make_model_event(input=[_user2], output_content="From C")],
    )
    d = _make_timeline_span(
        "D",
        events=[_make_model_event(input=[_user3], output_content="From D")],
        children=[e],
    )
    a = _make_timeline_span(
        "A",
        events=[_make_model_event(input=[_user1], output_content="From A")],
        children=[c],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user2], output_content="From B")],
        children=[d],
    )
    root = _make_timeline_span("Root", children=[a, b])  # no direct events

    results = await _collect_timeline(root, depth=2)
    assert [r.span.name for r in results] == ["a", "c", "b", "d"]

    results_d1 = await _collect_timeline(root, depth=1)
    assert [r.span.name for r in results_d1] == ["a", "b"]


@pytest.mark.anyio
async def test_timeline_messages_depth_skips_pure_container() -> None:
    """A non-scannable container span does not consume a depth level."""
    agent = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="From agent")],
    )
    container = _make_timeline_span("Container", children=[agent])  # no events
    root = _make_timeline_span("Root", children=[container])  # no events

    results = await _collect_timeline(root, depth=1)

    assert len(results) == 1
    assert results[0].span is agent


@pytest.mark.anyio
async def test_timeline_messages_depth_with_utility_in_chain() -> None:
    """Utility spans are transparent for depth counting (and yielding)."""
    agent = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user2], output_content="From agent")],
    )
    util = _make_timeline_span(
        "Util",
        events=[_make_model_event(input=[_user1], output_content="From util")],
        children=[agent],
        utility=True,
    )
    root = _make_timeline_span("Root", children=[util])  # no events

    results = await _collect_timeline(root, depth=1)

    assert len(results) == 1
    assert results[0].span is agent

    # a scanned utility span consumes a depth level
    with_utility = await _collect_timeline(root, depth=1, include_utility=True)

    assert [seg.span for seg in with_utility] == [util]


@pytest.mark.anyio
async def test_timeline_messages_depth_zero_yields_nothing() -> None:
    """depth=0 yields nothing even when scannable spans exist."""
    agent = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="From agent")],
    )
    root = _make_timeline_span("Root", children=[agent])

    results = await _collect_timeline(root, depth=0)

    assert results == []


@pytest.mark.anyio
async def test_timeline_messages_depth_unlimited_matches_none() -> None:
    """A sufficiently large explicit depth matches depth=None."""
    e = _make_timeline_span(
        "E",
        events=[_make_model_event(input=[_user1], output_content="From E")],
    )
    d = _make_timeline_span(
        "D",
        events=[_make_model_event(input=[_user3], output_content="From D")],
        children=[e],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user2], output_content="From B")],
        children=[d],
    )
    root = _make_timeline_span("Root", children=[b])

    none_results = await _collect_timeline(root, depth=None)
    big_results = await _collect_timeline(root, depth=99)

    assert [r.span.name for r in none_results] == [r.span.name for r in big_results]
    assert [r.span.name for r in none_results] == ["b", "d", "e"]


@pytest.mark.anyio
async def test_timeline_messages_depth_nested_agents() -> None:
    """Three-level realistic nesting (top → sub → tool agent)."""
    tool_agent = _make_timeline_span(
        "ToolAgent",
        events=[_make_model_event(input=[_user1], output_content="From tool")],
    )
    sub_agent = _make_timeline_span(
        "SubAgent",
        events=[_make_model_event(input=[_user2], output_content="From sub")],
        children=[tool_agent],
    )
    top_agent = _make_timeline_span(
        "TopAgent",
        events=[_make_model_event(input=[_user3], output_content="From top")],
        children=[sub_agent],
    )
    root = _make_timeline_span("Root", children=[top_agent])  # no events

    d1 = await _collect_timeline(root, depth=1)
    d2 = await _collect_timeline(root, depth=2)
    d3 = await _collect_timeline(root, depth=3)

    assert [r.span.name for r in d1] == ["topagent"]
    assert [r.span.name for r in d2] == ["topagent", "subagent"]
    assert [r.span.name for r in d3] == ["topagent", "subagent", "toolagent"]


@pytest.mark.anyio
async def test_timeline_messages_depth_does_not_descend_below_yielded_span() -> None:
    """When a span is yielded at the depth limit, its subtree is not walked."""
    c = _make_timeline_span(
        "C",
        events=[_make_model_event(input=[_user1], output_content="From C")],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user2], output_content="From B")],
        children=[c],
    )
    a = _make_timeline_span(
        "A",
        events=[_make_model_event(input=[_user3], output_content="From A")],
        children=[b],
    )
    root = _make_timeline_span("Root", children=[a])

    results = await _collect_timeline(root, depth=1)

    assert [r.span.name for r in results] == ["a"]


@pytest.mark.anyio
async def test_timeline_messages_depth_branches_independent() -> None:
    """Depth applies per-branch, not as a global count."""
    a1 = _make_timeline_span(
        "A1",
        events=[_make_model_event(input=[_user1], output_content="From A1")],
    )
    b1 = _make_timeline_span(
        "B1",
        events=[_make_model_event(input=[_user2], output_content="From B1")],
    )
    a = _make_timeline_span(
        "A",
        events=[_make_model_event(input=[_user3], output_content="From A")],
        children=[a1],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user1], output_content="From B")],
        children=[b1],
    )
    root = _make_timeline_span("Root", children=[a, b])

    d1 = await _collect_timeline(root, depth=1)
    d2 = await _collect_timeline(root, depth=2)

    assert [r.span.name for r in d1] == ["a", "b"]
    assert [r.span.name for r in d2] == ["a", "a1", "b", "b1"]


# -- transcript_messages tests --


@pytest.mark.anyio
async def test_transcript_messages_with_timelines() -> None:
    """Dispatches to timeline_messages when timelines present."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )
    tl = Timeline(name="Default", description="", root=span)
    transcript = Transcript(
        transcript_id="t1",
        messages=[_user1],
        timelines=[tl],
    )

    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    results: list[MessagesSegment] = []
    async for seg in transcript_messages(
        transcript,
        messages_as_str=msgs_as_str,
        model=model,
        context_window=10_000,
    ):
        results.append(seg)

    assert len(results) == 1
    assert isinstance(results[0], TimelineMessages)


@pytest.mark.anyio
async def test_transcript_messages_with_events() -> None:
    """Dispatches to timeline_messages when events are present."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Response"),
    ]
    transcript = Transcript(
        transcript_id="t2",
        messages=[_user1],
        events=events,
    )

    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    results: list[MessagesSegment] = []
    async for seg in transcript_messages(
        transcript,
        messages_as_str=msgs_as_str,
        model=model,
        context_window=10_000,
    ):
        results.append(seg)

    assert len(results) == 1
    assert isinstance(results[0], TimelineMessages)


@pytest.mark.anyio
async def test_transcript_messages_with_messages_only() -> None:
    """Dispatches to segment_messages with messages."""
    transcript = Transcript(
        transcript_id="t3",
        messages=[_user1, _asst1],
    )

    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    results: list[MessagesSegment] = []
    async for seg in transcript_messages(
        transcript,
        messages_as_str=msgs_as_str,
        model=model,
        context_window=10_000,
    ):
        results.append(seg)

    assert len(results) == 1
    assert not isinstance(results[0], TimelineMessages)


async def _collect_transcript(
    transcript: Transcript, *, timeline: str | None = None
) -> list[MessagesSegment]:
    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    return [
        seg
        async for seg in transcript_messages(
            transcript,
            messages_as_str=msgs_as_str,
            model=model,
            context_window=10_000,
            timeline=timeline,
        )
    ]


def _two_timeline_transcript() -> Transcript:
    first = Timeline(
        name="First",
        description="",
        root=_make_timeline_span(
            "Agent",
            events=[_make_model_event(input=[_user1], output_content="From first")],
        ),
    )
    second = Timeline(
        name="Second",
        description="",
        root=_make_timeline_span(
            "Agent",
            events=[_make_model_event(input=[_user1], output_content="From second")],
        ),
    )
    return Transcript(
        transcript_id="t4",
        messages=[_user1],
        timelines=[first, second],
    )


@pytest.mark.anyio
async def test_transcript_messages_timeline_by_name() -> None:
    """Selects the named timeline; None still uses the first."""
    transcript = _two_timeline_transcript()

    named = await _collect_transcript(transcript, timeline="Second")
    assert len(named) == 1
    assert "From second" in named[0].messages_str

    default = await _collect_transcript(transcript)
    assert len(default) == 1
    assert "From first" in default[0].messages_str


@pytest.mark.anyio
async def test_transcript_messages_timeline_not_found() -> None:
    """Unknown timeline name raises ValueError listing available names."""
    transcript = _two_timeline_transcript()

    with pytest.raises(ValueError, match=r"'Missing' not found.*First.*Second"):
        await _collect_transcript(transcript, timeline="Missing")


@pytest.mark.anyio
async def test_transcript_messages_timeline_with_events() -> None:
    """Events-only transcripts match against the synthetic timeline's name."""
    transcript = Transcript(
        transcript_id="t5",
        messages=[_user1],
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )

    results = await _collect_transcript(transcript, timeline="Default")
    assert len(results) == 1

    with pytest.raises(ValueError, match="'Missing' not found"):
        await _collect_transcript(transcript, timeline="Missing")


@pytest.mark.anyio
async def test_transcript_messages_timeline_with_messages_only() -> None:
    """Naming a timeline on a messages-only transcript raises ValueError."""
    transcript = Transcript(
        transcript_id="t6",
        messages=[_user1, _asst1],
    )

    with pytest.raises(ValueError, match="no timelines"):
        await _collect_transcript(transcript, timeline="Default")


# -- span_messages split_compactions tests --


def test_split_compactions_no_compaction() -> None:
    """No CompactionEvents → single region with last ModelEvent's messages."""
    span = _make_timeline_span(
        "Agent",
        events=[
            _make_model_event(input=[_sys, _user1], output_content="First"),
            _make_model_event(
                input=[_sys, _user1, _asst1, _user2], output_content="Second"
            ),
        ],
    )

    regions = span_messages(span, split_compactions=True)

    assert len(regions) == 1
    assert regions[0][0] is _sys
    assert regions[0][1] is _user1
    assert regions[0][2] is _asst1
    assert regions[0][3] is _user2
    assert regions[0][-1].text == "Second"
    assert len(regions[0]) == 5


def test_split_compactions_summary() -> None:
    """Two summary compactions → three regions."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Seg 2"),
    ]
    span = _make_timeline_span("Agent", events=events)

    regions = span_messages(span, split_compactions=True)

    assert len(regions) == 3
    assert regions[0][0] is _user1
    assert regions[0][-1].text == "Seg 0"
    assert regions[1][0] is _user2
    assert regions[1][-1].text == "Seg 1"
    assert regions[2][0] is _user3
    assert regions[2][-1].text == "Seg 2"


def test_split_compactions_empty() -> None:
    """No ModelEvents → empty list."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_compaction_event(type="summary")],
    )

    regions = span_messages(span, split_compactions=True)

    assert regions == []


def test_split_compactions_timeline_span() -> None:
    """Accepts TimelineSpan directly."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )

    regions = span_messages(span, split_compactions=True)

    assert len(regions) == 1
    assert regions[0][0] is _user1
    assert regions[0][-1].text == "Response"


def test_split_compactions_timeline() -> None:
    """Accepts Timeline (extracts .root)."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )
    tl = Timeline(name="Default", description="", root=span)

    regions = span_messages(tl, split_compactions=True)

    assert len(regions) == 1
    assert regions[0][0] is _user1
    assert regions[0][-1].text == "Response"


def test_split_compactions_mixed_types() -> None:
    """Mix of summary/trim/edit compactions all create region boundaries."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Region 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Region 1"),
        _make_compaction_event(type="trim"),
        _make_model_event(input=[_user3], output_content="Region 2"),
        _make_compaction_event(type="edit"),
        _make_model_event(input=[_sys], output_content="Region 3"),
    ]
    span = _make_timeline_span("Agent", events=events)

    regions = span_messages(span, split_compactions=True)

    assert len(regions) == 4
    assert regions[0][-1].text == "Region 0"
    assert regions[1][-1].text == "Region 1"
    assert regions[2][-1].text == "Region 2"
    assert regions[3][-1].text == "Region 3"
