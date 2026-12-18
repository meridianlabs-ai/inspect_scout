"""Standalone adapter failure handling for reference inputs."""

import io
import json
import uuid
import zipfile
from pathlib import Path
from unittest.mock import patch

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from inspect_ai._util._async import tg_collect
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai.log import read_eval_log_sample_summaries_async
from inspect_scout._scanspec import ScanTranscripts
from inspect_scout._transcript.eval_log import EvalLogTranscriptsView
from inspect_scout._view import _input_reference
from inspect_scout._view._input_reference import (
    InputReferenceUnavailable,
    ResolvedInput,
    resolve_standalone_input,
)
from starlette.requests import Request
from upath import UPath

LOG = next(
    (Path(__file__).parents[1] / "recorder" / "logs").glob(
        "*websearch-addition-problem*.eval"
    )
)


async def _resolve(
    source: ScanTranscripts | None = None, /, **fields: str | None
) -> ResolvedInput:
    row = {
        "input_storage": "reference",
        "transcript_id": "sample",
        "transcript_source_uri": str(LOG),
        **fields,
    }
    return await resolve_standalone_input(Request({"type": "http"}), row, source)


@pytest.mark.asyncio
async def test_database_without_location_does_not_fall_back_to_log() -> None:
    sample = (await read_eval_log_sample_summaries_async(str(LOG)))[0]
    with pytest.raises(InputReferenceUnavailable) as error:
        await _resolve(ScanTranscripts(type="database"), transcript_id=sample.uuid)
    assert error.value.reason == "not_resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"input_content": ""}, "not_resolved"),
        ({"input_content": "{"}, "not_resolved"),
        ({"input_content": '{"metadata":"false"}'}, "not_resolved"),
        ({"input_content": '{"messages":["user","unknown"]}'}, "not_resolved"),
        ({"input_content": '{"events":["all"]}'}, "not_resolved"),
        ({"input_content": '{"timeline":["unknown"]}'}, "not_resolved"),
        ({"transcript_source_uri": "private.json"}, "not_resolved"),
        ({"transcript_id": "unknown"}, "not_found"),
    ],
)
async def test_standalone_unreadable_row(fields: dict[str, str], reason: str) -> None:
    with pytest.raises(InputReferenceUnavailable) as error:
        await _resolve(**fields)
    assert error.value.reason == reason
    assert "private" not in error.value.message


@pytest.mark.asyncio
async def test_standalone_legacy_filters() -> None:
    sample = (await read_eval_log_sample_summaries_async(str(LOG)))[0]
    result = await _resolve(
        transcript_id=sample.uuid,
        input_content='{"messages":"user","events":["score_edit"],"timeline":true}',
    )
    assert [m["role"] for m in json.loads(result.input)["messages"]] == ["user"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broken", "reason"), [(False, "not_found"), (True, "unavailable")]
)
async def test_missing_or_broken_log(tmp_path: Path, broken: bool, reason: str) -> None:
    path = tmp_path / LOG.name
    if broken:
        path.write_bytes(b"broken log")
    with pytest.raises(InputReferenceUnavailable) as error:
        await _resolve(transcript_source_uri=str(path))
    assert error.value.reason == reason
    assert str(path) not in error.value.message


class _S3Error(Exception):
    def __init__(self, code: str) -> None:
        super().__init__("private")
        self.response = {"Error": {"Code": code}}


class _DatabaseError(duckdb.HTTPException):
    def __init__(self, status: int) -> None:
        super().__init__("private")
        self.status_code = status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (PermissionError("private"), "forbidden"),
        (_S3Error("403"), "forbidden"),
        (_S3Error("AccessDenied"), "forbidden"),
        (_S3Error("SlowDown"), "unavailable"),
        (duckdb.PermissionException("private"), "forbidden"),
        (_DatabaseError(403), "forbidden"),
        (_DatabaseError(503), "unavailable"),
    ],
)
async def test_source_read_failure(failure: Exception, reason: str) -> None:
    with (
        patch.object(
            _input_reference, "resolve_input_reference_async", side_effect=failure
        ),
        pytest.raises(InputReferenceUnavailable) as error,
    ):
        await _resolve()
    assert error.value.reason == reason
    assert "private" not in error.value.message


@pytest.mark.asyncio
async def test_database_size_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_input_reference, "MAX_INPUT_BYTES", 16)
    messages = '[{"role":"user","content":"hello"}]'
    pq.write_table(
        pa.table({"transcript_id": ["sample"], "messages": [messages]}),
        tmp_path / "samples.parquet",
    )
    with pytest.raises(InputReferenceUnavailable) as error:
        await _resolve(
            ScanTranscripts(type="database", location=str(tmp_path)),
            input_content='{"metadata":true}',
        )
    assert error.value.reason == "too_large"
    assert "stored database content" in error.value.message
    assert "before filtering" in error.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize("oversized", [False, True])
async def test_remote_reference_does_not_download_log(
    monkeypatch: pytest.MonkeyPatch, oversized: bool
) -> None:
    sample = (await read_eval_log_sample_summaries_async(str(LOG)))[0]
    remote = UPath(f"memory://{uuid.uuid4().hex}") / LOG.name
    remote.write_bytes(LOG.read_bytes())
    monkeypatch.delenv("SCOUT_DISABLE_REMOTE_FILE_CACHE", raising=False)
    if oversized:
        monkeypatch.setattr(_input_reference, "MAX_INPUT_BYTES", 1)
    row = {
        "input_storage": "reference",
        "transcript_id": sample.uuid,
        "transcript_source_uri": remote.as_posix(),
    }
    try:
        with patch.object(
            AsyncFilesystem, "get_file", side_effect=AssertionError
        ) as copy:
            if oversized:
                with pytest.raises(InputReferenceUnavailable) as error:
                    await resolve_standalone_input(Request({"type": "http"}), row, None)
                assert error.value.reason == "too_large"
            else:
                assert (
                    await resolve_standalone_input(Request({"type": "http"}), row, None)
                ).input
            copy.assert_not_called()
    finally:
        remote.parent.rmdir(recursive=True)


@pytest.mark.asyncio
async def test_replaced_log_uses_current_member() -> None:
    sample = (await read_eval_log_sample_summaries_async(str(LOG)))[0]
    remote = UPath(f"memory://{uuid.uuid4().hex}") / LOG.name
    row = {
        "input_storage": "reference",
        "transcript_id": sample.uuid,
        "transcript_source_uri": remote.as_posix(),
    }

    async def read() -> str:
        EvalLogTranscriptsView.clear_cache()
        result = await resolve_standalone_input(Request({"type": "http"}), row, None)
        return str(json.loads(result.input)["messages"][0]["content"])

    try:
        remote.write_bytes(LOG.read_bytes())
        original = await read()
        # Rewrite the same URI with the sample at a different ZIP offset.
        updated = io.BytesIO()
        with zipfile.ZipFile(LOG) as src, zipfile.ZipFile(updated, "w") as dest:
            dest.writestr("padding", b"x" * 65536)
            for name in src.namelist():
                data = src.read(name)
                if name == f"samples/{sample.id}_epoch_{sample.epoch}.json":
                    payload = json.loads(data)
                    payload["messages"][0]["content"] = "replacement"
                    data = json.dumps(payload).encode()
                dest.writestr(name, data)
        remote.write_bytes(updated.getvalue())
        assert original != "replacement"
        assert await tg_collect([read] * 4) == ["replacement"] * 4
    finally:
        remote.parent.rmdir(recursive=True)
