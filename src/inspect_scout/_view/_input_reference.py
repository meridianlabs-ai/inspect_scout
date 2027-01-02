"""Reference-mode scanner inputs for live result details."""

from collections.abc import Awaitable, Callable, Mapping
from logging import getLogger
from typing import Any, Literal, NamedTuple

import anyio
import duckdb
from inspect_ai._util._async import run_coroutine
from starlette.requests import Request

from .._scanner.result import _serialize_input
from .._scanresults import (
    _InputReferenceNotFound,
    _InvalidInputContent,
    _resolve_input_reference,
)
from .._scanspec import ScanTranscripts
from .._transcript.types import TranscriptTooLargeError

logger = getLogger(__name__)

MAX_INPUT_BYTES = 8 * 1024 * 1024
"""Source limit for standalone reads, which materialize the transcript in memory."""

InputReferenceReason = Literal[
    "not_resolved", "forbidden", "not_found", "too_large", "unavailable"
]


class InputReferenceUnavailable(Exception):
    """A refusal shown to users. Keep URIs, buckets and keys out of the message."""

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
"""Authorize the source before reading. Raise `InputReferenceUnavailable` for
user-visible refusals. Other exceptions propagate to the server.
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
                "not_resolved",
                "The viewer can only read references to .eval logs or transcript databases.",
            )

    try:
        content = row.get("input_content")
        if content is not None and (not isinstance(content, str) or not content):
            raise _InvalidInputContent("expected nonempty JSON in input_content")
        return await anyio.to_thread.run_sync(_read_input, row, location)
    except _InvalidInputContent as ex:
        raise InputReferenceUnavailable(
            "not_resolved", "The result row's content filters could not be read."
        ) from ex
    except (FileNotFoundError, _InputReferenceNotFound) as ex:
        raise InputReferenceUnavailable(
            "not_found", "The source transcript could not be found."
        ) from ex
    except TranscriptTooLargeError as ex:
        subject = (
            "stored database content" if location else "whole uncompressed .eval sample"
        )
        raise InputReferenceUnavailable(
            "too_large",
            f"The {subject} exceeds the viewer's {ex.max_size / (1024 * 1024):g} MiB "
            "limit before filtering.",
        ) from ex
    except Exception as ex:
        if _permission_denied(ex):
            raise InputReferenceUnavailable(
                "forbidden", "The viewer does not have permission to read this input."
            ) from ex
        logger.warning("Could not resolve a scan input", exc_info=True)
        raise InputReferenceUnavailable(
            "unavailable", "The referenced input could not be read."
        ) from ex


def _permission_denied(error: Exception) -> bool:
    if isinstance(error, (PermissionError, duckdb.PermissionException)):
        return True
    if isinstance(error, duckdb.HTTPException):
        return getattr(error, "status_code", None) in (401, 403)
    # S3 HeadObject can return just the HTTP code instead of AccessDenied.
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        return response.get("Error", {}).get("Code") in (
            "403",
            "AccessDenied",
            "Forbidden",
        )
    return False


def _read_input(row: Mapping[str, Any], location: str | None) -> ResolvedInput:
    """Read and serialize on this thread, in an event loop of its own."""
    transcript = run_coroutine(
        _resolve_input_reference(
            row,
            location,
            MAX_INPUT_BYTES,
            "database" if location else "eval_log",
            shared=False,
        )
    )
    value, data = _serialize_input(transcript, "transcript", pool_dedup=True)
    return ResolvedInput(
        input=value.decode("utf-8"),
        input_data=data.decode("utf-8") if data is not None else None,
    )
