"""Standalone adapter failure handling for reference inputs."""

from pathlib import Path
from unittest.mock import patch

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from inspect_ai.log import read_eval_log_sample_summaries_async
from inspect_scout import _scanresults
from inspect_scout._scanspec import ScanTranscripts
from inspect_scout._view._input_reference import (
    InputReferenceUnavailable,
    resolve_standalone_input,
)
from starlette.requests import Request

LOG = next(
    (Path(__file__).parents[1] / "recorder" / "logs").glob(
        "*websearch-addition-problem*.eval"
    )
)


@pytest.mark.asyncio
async def test_database_without_location_does_not_fall_back_to_log() -> None:
    sample = (await read_eval_log_sample_summaries_async(str(LOG)))[0]
    source = ScanTranscripts(type="database")
    with pytest.raises(InputReferenceUnavailable) as error:
        await resolve_standalone_input(
            Request({"type": "http"}),
            {
                "input_storage": "reference",
                "transcript_id": sample.uuid,
                "transcript_source_uri": str(LOG),
                "input_content": None,
            },
            source,
        )
    assert error.value.reason == "not_resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broken", "reason"), [(False, "not_found"), (True, "unavailable")]
)
async def test_missing_or_broken_log(tmp_path: Path, broken: bool, reason: str) -> None:
    path = tmp_path / LOG.name
    if broken:
        path.write_bytes(b"broken log")
    with pytest.raises(InputReferenceUnavailable) as error:
        await resolve_standalone_input(
            Request({"type": "http"}),
            {
                "input_storage": "reference",
                "transcript_id": "sample",
                "transcript_source_uri": str(path),
                "input_content": None,
            },
            None,
        )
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
        (TimeoutError("private"), "unavailable"),
        (ValueError("private"), "unavailable"),
        (TypeError("private"), "unavailable"),
    ],
)
async def test_source_read_failure(failure: Exception, reason: str) -> None:
    with (
        patch.object(_scanresults, "transcripts_view", side_effect=failure),
        pytest.raises(InputReferenceUnavailable) as error,
    ):
        await resolve_standalone_input(
            Request({"type": "http"}),
            {
                "input_storage": "reference",
                "transcript_id": "sample",
                "transcript_source_uri": "private.eval",
                "input_content": '{"messages":"user"}',
            },
            None,
        )
    assert error.value.reason == reason
    assert "private" not in error.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize("filters", ['{"messages":["assistant"]}', '{"metadata":true}'])
async def test_database_size_notice(tmp_path: Path, filters: str) -> None:
    messages = '[{"role":"user","content":"' + "x" * (8 * 1024 * 1024) + '"}]'
    pq.write_table(
        pa.table({"transcript_id": ["sample"], "messages": [messages]}),
        tmp_path / "samples.parquet",
    )
    with pytest.raises(InputReferenceUnavailable) as error:
        await resolve_standalone_input(
            Request({"type": "http"}),
            {
                "input_storage": "reference",
                "transcript_id": "sample",
                "input_content": filters,
            },
            ScanTranscripts(type="database", location=str(tmp_path)),
        )
    assert error.value.reason == "too_large"
    assert "stored database content" in error.value.message
    assert "8 MiB" in error.value.message
    assert "before filtering" in error.value.message
