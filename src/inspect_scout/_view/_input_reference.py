"""Reference-mode scanner inputs for live result details."""

from collections.abc import Awaitable, Callable, Mapping
from logging import getLogger
from typing import Any, Literal, NamedTuple

import anyio
from starlette.requests import Request

from .._scanner.result import _serialize_input
from .._scanresults import _InputReferenceNotFound, _read_input_reference
from .._scanspec import ScanTranscripts
from .._transcript.types import Transcript, TranscriptTooLargeError

logger = getLogger(__name__)

MAX_INPUT_BYTES = 8 * 1024 * 1024
"""Source limit for standalone reads, which materialize the transcript in memory."""

InputReferenceReason = Literal[
    "not_resolved", "forbidden", "not_found", "too_large", "unavailable"
]
"""Why a reference row's input could not be shown."""


class InputReferenceUnavailable(Exception):
    """A reference row's input can't be resolved.

    `message` is shown to the viewer's user, so it must not name URIs,
    buckets or keys.
    """

    def __init__(self, reason: InputReferenceReason, message: str) -> None:
        super().__init__(message)
        self.reason: InputReferenceReason = reason
        self.message = message


class ResolvedInput(NamedTuple):
    """The two input columns as pre-serialized JSON, as stored in copy mode."""

    input: str
    input_data: str | None


InputReferenceResolver = Callable[
    [Request, Mapping[str, Any], ScanTranscripts | None], Awaitable[ResolvedInput]
]
"""Resolve the reference columns of a result row using the scan's transcript source.

The host must authorize the source before reading it. Raise
`InputReferenceUnavailable` for a user-visible refusal. Other exceptions
propagate to the server's error handling.
"""


async def resolve_standalone_input(
    request: Request, row: Mapping[str, Any], source: ScanTranscripts | None
) -> ResolvedInput:
    """Read a trusted scan's reference with the standalone viewer's credentials."""
    if not row.get("transcript_id"):
        raise InputReferenceUnavailable(
            "not_found", "The result row does not identify its transcript."
        )
    location = None
    if source is not None and source.type == "database":
        location = source.location
        if not location:
            raise InputReferenceUnavailable(
                "not_resolved", "The scan does not specify its transcript database."
            )
    else:
        uri = row.get("transcript_source_uri")
        if not uri:
            raise InputReferenceUnavailable(
                "not_found", "The result row does not name its source log."
            )
        # The JSON log reader loads the sample before checking its size.
        if not isinstance(uri, str) or not uri.endswith(".eval"):
            raise InputReferenceUnavailable(
                "unavailable",
                "The viewer can only read references to .eval logs or transcript databases.",
            )

    content = row.get("input_content")
    if content is not None and (not isinstance(content, str) or not content):
        raise InputReferenceUnavailable(
            "unavailable", "The result row's content filters could not be read."
        )
    try:
        transcript = await _read_input_reference(
            row,
            transcripts=location,
            max_bytes=MAX_INPUT_BYTES,
            source_type=source.type if source else None,
        )
        return await anyio.to_thread.run_sync(_serialize_transcript, transcript)
    except (FileNotFoundError, _InputReferenceNotFound) as ex:
        raise InputReferenceUnavailable(
            "not_found", "The source transcript could not be found."
        ) from ex
    except TranscriptTooLargeError as ex:
        raise InputReferenceUnavailable(
            "too_large", "The source transcript exceeds the viewer's size limit."
        ) from ex
    except Exception as ex:
        logger.warning("Could not resolve a scan input", exc_info=True)
        raise InputReferenceUnavailable(
            "unavailable", "The referenced input could not be read."
        ) from ex


def _serialize_transcript(transcript: Transcript) -> ResolvedInput:
    value, data = _serialize_input(transcript, "transcript", pool_dedup=True)
    return ResolvedInput(
        input=value.decode("utf-8"),
        input_data=data.decode("utf-8") if data is not None else None,
    )
