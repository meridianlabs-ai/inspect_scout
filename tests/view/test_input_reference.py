"""Tests for resolving reference-mode scan inputs in the viewer API."""

import asyncio
import functools
import gc
import http.server
import json
import threading
import tracemalloc
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from anyio.lowlevel import _run_vars
from inspect_ai._util._async import tg_collect
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.file import refuse_http_redirects
from inspect_ai.log import (
    read_eval_log_async,
    read_eval_log_sample_summaries,
    write_eval_log_async,
)
from inspect_scout._scanner.result import _serialize_input
from inspect_scout._transcript.eval_log import EvalLogTranscriptsView
from inspect_scout._transcript.reference import (
    InputReference,
    InputReferenceUnavailable,
    read_referenced_transcript,
)
from inspect_scout._transcript.types import Transcript, TranscriptContent
from inspect_scout._view import _input_reference
from inspect_scout._view._input_reference import (
    InputReferenceResolver,
    source_uri_locator,
)
from starlette.exceptions import HTTPException
from starlette.requests import Request

EVAL_LOG = (
    Path(__file__).parent.parent
    / "recorder"
    / "logs"
    / "2025-11-07T10-59-47-05-00_websearch-addition-problem_LqPDntDnkk4h2fSqQ8i6CE.eval"
)
SAMPLE_UUID = read_eval_log_sample_summaries(str(EVAL_LOG))[0].uuid
CONTENT = TranscriptContent(messages="all", events="all")
ROW: dict[str, Any] = {
    "input_storage": "reference",
    "transcript_id": SAMPLE_UUID,
    "transcript_source_uri": str(EVAL_LOG),
    "transcript_task_id": "1",
    "transcript_task_repeat": 1,
    "input_content": CONTENT.to_json(),
}


def _request() -> Request:
    return Request({"type": "http"})


def _resolve_refs(value: Any, attachments: dict[str, str]) -> Any:
    """Substitute `attachment://<id>` strings, as the viewer does."""
    if isinstance(value, str) and value.startswith("attachment://"):
        return attachments.get(value.removeprefix("attachment://"), value)
    if isinstance(value, list):
        return [_resolve_refs(v, attachments) for v in value]
    if isinstance(value, dict):
        return {k: _resolve_refs(v, attachments) for k, v in value.items()}
    return value


def _edit_sample(
    source: Path, path: Path, edit: Callable[[dict[str, Any]], None]
) -> Path:
    """Write the log `source` to `path` with its sample changed by `edit`."""
    with zipfile.ZipFile(source) as src:
        members = {item.filename: src.read(item) for item in src.infolist()}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as dst:
        for name, data in members.items():
            if name.startswith("samples/"):
                sample = json.loads(data)
                edit(sample)
                data = json.dumps(sample).encode()
            dst.writestr(name, data)
    return path


async def _pooled_log(tmp_path: Path) -> Path:
    """The fixture as inspect_ai writes a log today: inputs and calls pooled."""
    path = tmp_path / EVAL_LOG.name
    await write_eval_log_async(await read_eval_log_async(str(EVAL_LOG)), str(path))
    return path


def _legacy_pools(sample: dict[str, Any]) -> None:
    """Store the pools as inspect_ai first did, at the sample's top level."""
    data = sample.pop("events_data")
    sample.update(message_pool=data["messages"], call_pool=data["calls"])


@pytest.mark.parametrize(
    "pools", [None, "events_data", "legacy"], ids=["inline", "events_data", "legacy"]
)
@pytest.mark.asyncio
async def test_resolves_the_same_messages_and_events_as_copy_mode(
    tmp_path: Path, pools: str | None
) -> None:
    log = EVAL_LOG if pools is None else await _pooled_log(tmp_path)
    if pools == "legacy":
        log = _edit_sample(log, tmp_path / "legacy.eval", _legacy_pools)
    async with EvalLogTranscriptsView(str(log)) as view:
        info = [i async for i in view.select()][0]
        expected = await view.read(info, CONTENT)
    expected_input, expected_data = _serialize_input(
        expected, "transcript", pool_dedup=True
    )

    resolved = await InputReferenceResolver(source_uri_locator).resolve(
        _request(), ROW | {"transcript_source_uri": str(log)}
    )

    # Attachments stay referenced, resolved from `input_data` as the viewer does.
    assert resolved.input_data is not None
    data = json.loads(resolved.input_data)
    attachments = data.pop("attachments")
    assert attachments
    actual = _resolve_refs(json.loads(resolved.input), attachments)
    copied = json.loads(expected_input)
    assert actual["transcript_id"] == SAMPLE_UUID
    assert actual["messages"] == copied["messages"]
    assert actual["events"] == copied["events"]
    assert expected_data is not None
    assert _resolve_refs(data, attachments) == json.loads(expected_data)
    if pools is not None:
        # The log's own pools, which its events still reference.
        model = next(e for e in actual["events"] if e["event"] == "model")
        assert model["input_refs"] and model["call"]["call_refs"]
        assert data["messages"] and data["calls"]


@pytest.mark.asyncio
async def test_pooled_inputs_are_not_expanded(tmp_path: Path) -> None:
    # One model event whose input is 2,000 ranges, each over a pool of 2,000
    # messages: about 100 KiB as stored, four million messages when expanded.
    count = 2_000

    def edit(sample: dict[str, Any]) -> None:
        model = next(e for e in sample["events"] if e["event"] == "model")
        model.pop("call", None)
        model.update(input=[], input_refs=[[0, count]] * count)
        sample["events"] = [model]
        sample["events_data"] = {
            "messages": [
                {"id": f"m{i}", "role": "user", "content": "a"} for i in range(count)
            ],
            "calls": [],
        }

    log = _edit_sample(EVAL_LOG, tmp_path / EVAL_LOG.name, edit)
    resolver = InputReferenceResolver(source_uri_locator, max_bytes=16 * 2**20)
    # Imports and caches a first resolve fills are not part of the measurement.
    await resolver.resolve(_request(), ROW)

    tracemalloc.start()
    try:
        resolved = await resolver.resolve(
            _request(), ROW | {"transcript_source_uri": str(log)}
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    (model,) = json.loads(resolved.input)["events"]
    assert model["input_refs"] == [[0, count]] * count
    # Measured at 3 MiB; expanding the ranges first took 98 MiB.
    assert peak < 16 * 2**20, f"peak {peak} bytes"


@pytest.mark.asyncio
async def test_pool_entries_no_event_references_are_not_sent(tmp_path: Path) -> None:
    pooled = await _pooled_log(tmp_path)

    def pad_pools(sample: dict[str, Any]) -> None:
        model = next(e for e in sample["events"] if e["event"] == "model")
        data = sample["events_data"]
        unreferenced = {"id": "unreferenced", "role": "user", "content": "unreferenced"}
        data["messages"] = [unreferenced, *data["messages"], unreferenced]
        data["calls"] = [unreferenced, *data["calls"], unreferenced]
        for refs in (model["input_refs"], model["call"]["call_refs"]):
            refs[:] = [[start + 1, end + 1] for start, end in refs]

    padded = _edit_sample(pooled, tmp_path / "padded.eval", pad_pools)
    resolver = InputReferenceResolver(source_uri_locator)
    expected = await resolver.resolve(
        _request(), ROW | {"transcript_source_uri": str(pooled)}
    )

    resolved = await resolver.resolve(
        _request(), ROW | {"transcript_source_uri": str(padded)}
    )

    # Exactly what the log without the padding resolves to.
    assert resolved.input_data is not None
    assert "unreferenced" not in resolved.input + resolved.input_data
    assert resolved.input_data == expected.input_data
    assert json.loads(resolved.input)["events"] == json.loads(expected.input)["events"]


@pytest.mark.asyncio
async def test_pools_are_not_sent_when_the_filter_keeps_no_model_event(
    tmp_path: Path,
) -> None:
    log = await _pooled_log(tmp_path)
    # The timeline is built from every event, the model events included.
    content = TranscriptContent(messages=None, events=["score"], timeline="all")
    row = ROW | {"transcript_source_uri": str(log), "input_content": content.to_json()}

    resolved = await InputReferenceResolver(source_uri_locator).resolve(_request(), row)

    transcript = json.loads(resolved.input)
    assert {e["event"] for e in transcript["events"]} == {"score"}
    assert transcript["timelines"]
    assert resolved.input_data is not None
    data = json.loads(resolved.input_data)
    assert data["messages"] == [] and data["calls"] == []


@pytest.mark.asyncio
async def test_reads_off_the_server_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def spy(location: str, ref: InputReference, **kwargs: Any) -> Transcript:
        seen["thread"] = threading.get_ident()
        seen["loop"] = asyncio.get_running_loop()
        async with AsyncFilesystem() as fs:
            seen["fs"] = fs
        return await read_referenced_transcript(location, ref, **kwargs)

    monkeypatch.setattr(_input_reference, "read_referenced_transcript", spy)

    # A host may share one filesystem per request (bound to the server loop);
    # the private loop must not pick it up.
    async with AsyncFilesystem() as server_fs:
        await InputReferenceResolver(source_uri_locator).resolve(_request(), ROW)

    assert seen["thread"] != threading.get_ident()
    assert seen["loop"] is not asyncio.get_running_loop()
    assert seen["fs"] is not server_fs


@pytest.fixture
def redirecting_url() -> Iterator[tuple[str, list[str]]]:
    """A loopback URL that redirects to `/target.eval`, and the paths requested."""
    requested: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requested.append(self.path)
            redirect = self.path == "/source.eval"
            self.send_response(302 if redirect else 404)
            if redirect:
                self.send_header("Location", "/target.eval")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/source.eval", requested
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.asyncio
async def test_hosts_redirect_policy_applies_to_the_read(
    redirecting_url: tuple[str, list[str]],
) -> None:
    url, requested = redirecting_url
    row = ROW | {"transcript_source_uri": url}

    # The policy is a context variable, and the read runs in a context of its own.
    with refuse_http_redirects():
        with pytest.raises(InputReferenceUnavailable) as ex:
            await InputReferenceResolver(source_uri_locator).resolve(_request(), row)

    assert set(requested) == {"/source.eval"}
    # fsspec reports a failed HTTP lookup, here the refused redirect, as a
    # missing file.
    assert ex.value.reason == "not_found"


@pytest.mark.asyncio
async def test_redirect_is_followed_without_the_hosts_policy(
    redirecting_url: tuple[str, list[str]],
) -> None:
    url, requested = redirecting_url
    row = ROW | {"transcript_source_uri": url}

    with pytest.raises(InputReferenceUnavailable) as ex:
        await InputReferenceResolver(source_uri_locator).resolve(_request(), row)

    assert ex.value.reason == "not_found"
    assert "/target.eval" in requested


@pytest.mark.asyncio
async def test_resolves_release_their_private_loops() -> None:
    # anyio keeps per-loop state in `_run_vars`. A run that used its threadpool
    # (local reads do) pins its loop, task and result there for the life of
    # the process unless the entry is released.
    await anyio.to_thread.run_sync(lambda: None)  # this test loop's own entry
    gc.collect()
    before = len(_run_vars)

    resolver = InputReferenceResolver(source_uri_locator)
    for _ in range(3):
        await resolver.resolve(_request(), ROW)
    gc.collect()

    assert len(_run_vars) <= before


@pytest.mark.asyncio
async def test_concurrency_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = threading.Lock()
    active = 0
    peak = 0

    async def slow(location: str, ref: InputReference, **kwargs: Any) -> Transcript:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        await asyncio.sleep(0.05)
        with lock:
            active -= 1
        return Transcript(transcript_id=ref.transcript_id)

    monkeypatch.setattr(_input_reference, "read_referenced_transcript", slow)
    resolver = InputReferenceResolver(source_uri_locator, concurrency=1)

    await tg_collect(
        [functools.partial(resolver.resolve, _request(), ROW) for _ in range(3)]
    )

    assert peak == 1


@pytest.mark.asyncio
async def test_passes_max_bytes_to_the_reader() -> None:
    resolver = InputReferenceResolver(source_uri_locator, max_bytes=100)
    with pytest.raises(InputReferenceUnavailable) as ex:
        await resolver.resolve(_request(), ROW)
    assert ex.value.reason == "too_large"


@pytest.mark.asyncio
async def test_locator_errors_propagate() -> None:
    row = ROW | {"transcript_source_uri": None}
    with pytest.raises(InputReferenceUnavailable) as ex:
        await InputReferenceResolver(source_uri_locator).resolve(_request(), row)
    assert ex.value.reason == "not_found"


@pytest.mark.asyncio
async def test_other_locator_errors_propagate() -> None:
    # Hosts rely on this: an authorization outage must not read as `unavailable`.
    async def outage(request: Request, ref: InputReference) -> str:
        raise HTTPException(status_code=503, detail="policy outage")

    with pytest.raises(HTTPException):
        await InputReferenceResolver(outage).resolve(_request(), ROW)


@pytest.mark.asyncio
async def test_unexpected_errors_are_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(location: str, ref: InputReference, **kwargs: Any) -> Transcript:
        raise RuntimeError(f"secret detail about {location}")

    monkeypatch.setattr(_input_reference, "read_referenced_transcript", boom)

    with pytest.raises(InputReferenceUnavailable) as ex:
        await InputReferenceResolver(source_uri_locator).resolve(_request(), ROW)
    assert ex.value.reason == "unavailable"
    assert str(EVAL_LOG) not in ex.value.message


@pytest.mark.asyncio
async def test_repeated_attachments_are_sent_once(tmp_path: Path) -> None:
    # One stored attachment that each of 200 messages references, written
    # into the sample member directly (inspect's writer inlines messages).
    attachment_id = "0" * 32
    log_path = tmp_path / EVAL_LOG.name
    with (
        zipfile.ZipFile(EVAL_LOG) as src,
        zipfile.ZipFile(log_path, "w", zipfile.ZIP_DEFLATED) as dst,
    ):
        for item in src.infolist():
            data = src.read(item)
            if item.filename.startswith("samples/"):
                sample = json.loads(data)
                sample["messages"] = [
                    {"role": "user", "content": f"attachment://{attachment_id}"}
                ] * 200
                sample["attachments"] = {attachment_id: "x" * 5_000}
                data = json.dumps(sample).encode()
            dst.writestr(item, data)
    row = {**ROW, "transcript_source_uri": str(log_path)}

    # Written out per reference, the input would be about 1 MB.
    resolved = await InputReferenceResolver(
        source_uri_locator, max_bytes=100_000
    ).resolve(_request(), row)

    assert resolved.input_data is not None
    attachments = json.loads(resolved.input_data)["attachments"]
    messages = json.loads(resolved.input)["messages"]
    assert len(messages) == 200
    assert _resolve_refs(messages[0]["content"], attachments) == "x" * 5_000


@pytest.mark.asyncio
async def test_only_referenced_attachments_are_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai.model import ChatMessageUser

    used, unused = "a" * 32, "b" * 32

    async def read(
        location: str,
        ref: InputReference,
        *,
        attachments: dict[str, str],
        **kwargs: Any,
    ) -> Transcript:
        # As the reader hands over a pooled log's whole attachments table.
        attachments.update({used: "used", unused: "unused"})
        return Transcript(
            transcript_id=ref.transcript_id,
            messages=[ChatMessageUser(content=f"attachment://{used}")],
            events=[],
        )

    monkeypatch.setattr(_input_reference, "read_referenced_transcript", read)

    resolved = await InputReferenceResolver(source_uri_locator).resolve(_request(), ROW)

    assert resolved.input_data is not None
    assert json.loads(resolved.input_data)["attachments"] == {used: "used"}


@pytest.mark.asyncio
async def test_input_serialized_past_max_bytes_is_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai.model import ChatMessageUser

    async def large(location: str, ref: InputReference, **kwargs: Any) -> Transcript:
        return Transcript(
            transcript_id=ref.transcript_id,
            messages=[ChatMessageUser(content="x" * 10_000)],
            events=[],
        )

    monkeypatch.setattr(_input_reference, "read_referenced_transcript", large)

    with pytest.raises(InputReferenceUnavailable) as ex:
        await InputReferenceResolver(source_uri_locator, max_bytes=5_000).resolve(
            _request(), ROW
        )
    assert ex.value.reason == "too_large"
