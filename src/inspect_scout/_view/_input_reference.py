"""Resolving reference-mode scan inputs for the viewer API."""

import contextlib
import contextvars
import functools
from logging import getLogger
from typing import Any, Awaitable, Callable, Mapping, NamedTuple

import anyio
from inspect_ai._util._async import _anyio_run_released
from inspect_ai._util.file import http_redirects_refused, refuse_http_redirects
from inspect_ai.event import Event, ModelEvent
from inspect_ai.log import EventsData, condense_events
from starlette.requests import Request

from .._transcript.json.reducer import ATTACHMENT_REF_JSON_BYTES
from .._transcript.reference import (
    InputReference,
    InputReferenceUnavailable,
    input_too_large,
    read_referenced_transcript,
)
from .._util._json import to_json_bytes_compact

logger = getLogger(__name__)

InputReferenceLocator = Callable[[Request, InputReference], Awaitable[str]]
"""Returns the location to read a reference from, or raises `InputReferenceUnavailable`.

Row values are untrusted when a server shows scans other users wrote, so a
multi-user host's locator must decide what the requesting user may read and
return a location it has checked, never the row's URI as given.

Only `.eval` locations can be read; any other is reported as `unavailable`.
Raise `InputReferenceUnavailable` for row-level refusals; it is shown to the
user with a 200. Any other exception propagates to the server's error handling
(an `HTTPException` gives its own status, an exception the app registers a
handler for gets that handler's response, anything else a 500), deliberately,
so an outage does not read as a refusal.
"""


async def source_uri_locator(request: Request, ref: InputReference) -> str:
    """Locate a reference at the row's own `transcript_source_uri`.

    For single-user servers such as `scout view` only: the row's URI is read
    with the server's credentials.
    """
    if not ref.transcript_source_uri:
        raise InputReferenceUnavailable(
            "not_found", "The result row does not name its source transcript."
        )
    return ref.transcript_source_uri


class ResolvedInput(NamedTuple):
    """A resolved row's `input` and `input_data`.

    Messages, events and ids match copy mode; top-level info carries identity
    fields and, unless the row's recorded `metadata` flag is false, the
    sample body's metadata, target and scores.
    """

    input: str
    input_data: str | None


class InputReferenceResolver:
    """Rebuilds the input of reference-mode result rows for the viewer.

    Reads run in worker threads, each on a private event loop with a fresh
    context, at most `concurrency` at a time, so a large parse neither blocks
    the server's loop nor touches objects bound to it (it may be uvloop). Of
    the caller's context only inspect_ai's `refuse_http_redirects()` policy
    applies to the read.

    Args:
        locator: Where to read a reference from (see `InputReferenceLocator`).
        max_bytes: Largest sample, and largest resolved input, to serve
            (see `v2_api_app`).
        concurrency: Most references resolved at once. A read is never
            interrupted. A request cancelled through an AnyIO cancel scope
            keeps its slot until its read ends; one whose task is cancelled
            directly (`asyncio.timeout`, `Task.cancel`) frees the slot while
            the read runs on, so more reads than this can then be running.
    """

    def __init__(
        self,
        locator: InputReferenceLocator,
        *,
        max_bytes: int | None = None,
        concurrency: int = 2,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        self._locator = locator
        self._max_bytes = max_bytes
        self._limiter = anyio.CapacityLimiter(concurrency)

    async def resolve(self, request: Request, row: Mapping[str, Any]) -> ResolvedInput:
        """Resolve a reference row's input.

        Raises:
            InputReferenceUnavailable: The input can't be shown.
        """
        ref = InputReference.from_row(row)
        location = await self._locator(request, ref)
        try:
            return await anyio.to_thread.run_sync(
                self._read, location, ref, limiter=self._limiter
            )
        except InputReferenceUnavailable:
            raise
        except Exception as ex:
            logger.exception(
                "Unable to resolve the input of transcript %s", ref.transcript_id
            )
            raise InputReferenceUnavailable(
                "unavailable", "The referenced input could not be read."
            ) from ex

    def _read(self, location: str, ref: InputReference) -> ResolvedInput:
        # A fresh context: the request's copied context can hold the host's
        # shared AsyncFilesystem, whose S3 client is bound to the server loop.
        # Only the host's `refuse_http_redirects()` policy is carried into it,
        # so that the read's own filesystem is created under that policy.
        refuse = http_redirects_refused()

        def run() -> ResolvedInput:
            # `_anyio_run_released` drops anyio's per-loop state after the run,
            # which would otherwise keep the loop and its result alive forever.
            with refuse_http_redirects() if refuse else contextlib.nullcontext():
                return _anyio_run_released(
                    functools.partial(self._read_async, location, ref)
                )

        return contextvars.Context().run(run)

    async def _read_async(self, location: str, ref: InputReference) -> ResolvedInput:
        attachments: dict[str, str] = {}
        pools: list[EventsData] = []
        transcript = await read_referenced_transcript(
            location,
            ref,
            max_bytes=self._max_bytes,
            attachments=attachments,
            pools=pools,
        )
        # Serialized as copy mode records a transcript. A log that pools its
        # model inputs is sent as it stores them, events and pools, as
        # `pooled_passthrough` records one: expanding them to condense them
        # again takes memory quadratic in the sample, which `max_bytes` does
        # not bound. The pools are the sample's whole pools, so they are sent
        # only while an event the filters kept references them. Inputs stored
        # inline are condensed (`_serialize_input`).
        # Attachments stay referenced and travel once in `input_data`, as
        # copy mode records a streamed transcript: written out per reference,
        # an attachment used many times could dwarf the sample.
        if pools and any(_has_pool_refs(event) for event in transcript.events):
            condensed, events_data = transcript, pools[0]
        else:
            condensed_events, events_data = condense_events(transcript.events)
            condensed = transcript.model_copy(update={"events": condensed_events})
        input_bytes = to_json_bytes_compact(condensed)
        data: dict[str, Any] = dict(events_data)
        # Only those the output references, as `pooled_passthrough` prunes them.
        referenced = {
            match.decode("ascii")
            for value in (input_bytes, to_json_bytes_compact(data))
            for match in ATTACHMENT_REF_JSON_BYTES.findall(value)
        }
        if pruned := {k: v for k, v in attachments.items() if k in referenced}:
            data["attachments"] = pruned
        data_bytes = to_json_bytes_compact(data)
        if (
            self._max_bytes is not None
            and len(input_bytes) + len(data_bytes) > self._max_bytes
        ):
            raise input_too_large(self._max_bytes)
        return ResolvedInput(input_bytes.decode("utf-8"), data_bytes.decode("utf-8"))


def _has_pool_refs(event: Event) -> bool:
    # What `expand_events` would expand against non-empty pools.
    return isinstance(event, ModelEvent) and (
        event.input_refs is not None
        or (event.call is not None and bool(event.call.call_refs))
    )
