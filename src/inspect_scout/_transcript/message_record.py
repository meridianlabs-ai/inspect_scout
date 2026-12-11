"""A chat message recorded as an event, for messages no model call carries.

A span's conversation is rebuilt from its model calls: the last call's input
and output, then the tool results that followed it (``ToolEvent.message_id``
names the message a result became). A message that entered the conversation
after the last call and is not a tool result -- a user turn that got no
reply, the text of an error fed back to the model -- would otherwise be in
no event, so a producer records it as an ``InfoEvent`` with ``source``
`MESSAGE_RECORD_SOURCE` whose ``data`` is the serialized message.

The event's ``span_id`` says which conversation the message belongs to, and
its position among the span's events says where it sits: extraction
(``span_messages``) appends the messages recorded after a span's last model
call in event order, interleaved with trailing tool results, and reads a
span that made no call -- a prompt that was never answered -- as its
recorded messages alone.

Extraction ignores a record that precedes the span's last model call: that
call's input already carries the message.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, TypeGuard

from inspect_ai.event import Event, InfoEvent
from inspect_ai.model import ChatMessage
from pydantic import TypeAdapter

MESSAGE_RECORD_SOURCE = "scout.message"
"""``InfoEvent.source`` of an event whose ``data`` is a serialized ``ChatMessage``."""

_MESSAGE_ADAPTER: TypeAdapter[ChatMessage] = TypeAdapter(ChatMessage)


def message_record_data(message: ChatMessage) -> dict[str, Any]:
    """Serialize ``message`` as a message-recording event's ``data``."""
    data: dict[str, Any] = _MESSAGE_ADAPTER.dump_python(message, mode="json")
    return data


def message_record_event(
    message: ChatMessage,
    *,
    timestamp: datetime,
    span_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> InfoEvent:
    """Build the event that records ``message`` (see module docstring).

    Args:
        message: The message to record.
        timestamp: When the message entered the conversation.
        span_id: The span whose conversation the message belongs to (None
            for the root).
        metadata: Producer-specific provenance, kept on the event.
    """
    return InfoEvent(
        source=MESSAGE_RECORD_SOURCE,
        data=message_record_data(message),
        span_id=span_id,
        metadata=metadata,
        timestamp=timestamp,
    )


def is_message_record(event: Event) -> TypeGuard[InfoEvent]:
    """Whether ``event`` records a message (without reading it)."""
    return isinstance(event, InfoEvent) and event.source == MESSAGE_RECORD_SOURCE


def recorded_message(event: Event) -> ChatMessage | None:
    """The message ``event`` records, or None for any other event.

    Raises:
        pydantic.ValidationError: If a message-recording event's ``data`` is
            not a serialized ``ChatMessage``.
    """
    if not is_message_record(event):
        return None
    return _MESSAGE_ADAPTER.validate_python(event.data)
