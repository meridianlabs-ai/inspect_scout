"""Checks shared by the importer tests for message IDs and `messages_from`."""

from typing import Any

from inspect_ai.event import ModelEvent, ToolEvent
from inspect_ai.model import ChatMessage, ChatMessageTool
from inspect_scout import Transcript


def conversation(event: ModelEvent) -> list[ChatMessage]:
    """A model call's input followed by its output message."""
    if event.output.choices:
        return [*event.input, event.output.message]
    return list(event.input)


def assert_message_ids_consistent(transcript: Transcript) -> None:
    """Check that message IDs and `messages_from` agree with the events.

    - `messages_from` names model events in the transcript, and the last
      one's conversation is in `messages`.
    - Every message has an ID, unique within its conversation.
    - An ID names the same message wherever it appears, in any model call
      or in `messages`, and a tool event's `message_id` names its result.
    """
    model_events = [e for e in transcript.events if isinstance(e, ModelEvent)]
    by_uuid = {e.uuid: e for e in model_events}
    assert transcript.messages_from, "messages_from is not set"
    for uuid in transcript.messages_from:
        assert uuid in by_uuid, f"messages_from names no model event: {uuid}"
    last_call = by_uuid[transcript.messages_from[-1]]
    last = ids(conversation(last_call))
    message_ids = ids(transcript.messages)
    end = len(message_ids) - message_ids[::-1].index(last[-1])
    assert message_ids[end - len(last) : end] == last
    if len(transcript.messages_from) == 1:
        # Messages added after the call may follow it.
        assert end == len(last)
    else:
        # Earlier segments are spliced in front of it, and only the results of
        # its tool calls may follow it.
        unanswered = {call.id for call in last_call.output.message.tool_calls or []}
        for message in transcript.messages[end:]:
            assert isinstance(message, ChatMessageTool)
            assert message.tool_call_id in unanswered
            unanswered.remove(message.tool_call_id)

    content_by_id: dict[str, dict[str, Any]] = {}
    for messages in [transcript.messages, *map(conversation, model_events)]:
        message_ids = ids(messages)
        assert None not in message_ids
        assert len(set(message_ids)) == len(message_ids), (
            f"repeated ID in a conversation: {message_ids}"
        )
        for message in messages:
            assert message.id is not None
            content = message.model_dump(
                exclude={"id", "source", "model", "metadata"}, exclude_none=True
            )
            assert content_by_id.setdefault(message.id, content) == content, (
                f"ID {message.id} names two different messages"
            )

    answers: dict[str | None, set[str | None]] = {}
    for messages in [transcript.messages, *map(conversation, model_events)]:
        for message in messages:
            if message.role == "tool":
                answers.setdefault(message.tool_call_id, set()).add(message.id)
    for event in transcript.events:
        if isinstance(event, ToolEvent) and event.message_id and event.id in answers:
            assert event.message_id in answers[event.id]


def ids(messages: list[ChatMessage]) -> list[str | None]:
    """The messages' IDs."""
    return [m.id for m in messages]
