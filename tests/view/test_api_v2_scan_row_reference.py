"""Reference-mode rows through GET /scans/{dir}/{scan}/{scanner}/{uuid}."""

import base64
import shutil
import threading
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import anyio
import duckdb
import httpx
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from inspect_ai._util._async import tg_collect
from inspect_ai.log import read_eval_log_sample_summaries_async
from inspect_ai.model import ChatMessageUser
from inspect_scout import Result, Scanner, scan, scanner
from inspect_scout._recorder.recorder import ScanResultsArrow
from inspect_scout._scanresults import scan_results_arrow_async
from inspect_scout._scanspec import ScanTranscripts
from inspect_scout._transcript.database.factory import transcripts_db
from inspect_scout._transcript.eval_log import EvalLogTranscriptsView
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript
from inspect_scout._view import _api_v2_scans, _input_reference
from inspect_scout._view._api_v2 import v2_api_app
from inspect_scout._view._input_reference import (
    InputReferenceUnavailable,
    ResolvedInput,
    resolve_standalone_input,
)
from inspect_scout._view.network import resolve_viewer_network_policy
from inspect_scout._view.server import standalone_view_app
from starlette.requests import Request

LOGS = (
    Path(__file__).parent.parent
    / "recorder"
    / "logs"
    / "2025-11-07T10-59-47-05-00_websearch-addition-problem_LqPDntDnkk4h2fSqQ8i6CE.eval"
)
COLUMNS = ["input", "input_type", "input_data", "input_storage", "scan_events"]


@dataclass(frozen=True)
class ScanRow:
    scan_dir: Path
    scanner: str
    uuid: str

    def url(self, columns: list[str] = COLUMNS) -> str:
        def b64(s: str) -> str:
            return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")

        query = "&".join(f"column={c}" for c in columns)
        return (
            f"/scans/{b64(str(self.scan_dir.parent))}/{b64(self.scan_dir.name)}"
            f"/{self.scanner}/{self.uuid}?{query}"
        )

    @property
    def parquet(self) -> Path:
        return self.scan_dir / f"{self.scanner}.parquet"


@scanner(messages="all")
def probe() -> Scanner[Transcript]:
    async def scan_fn(transcript: Transcript) -> Result:
        return Result(value=len(transcript.messages))

    return scan_fn


def _scan(
    scans: Path, record_input: Literal["copy", "reference"], source: Path = LOGS
) -> ScanRow:
    status = scan(
        scanners=[probe()],
        transcripts=transcripts_from(source),
        scans=str(scans),
        max_processes=1,
        record_input=record_input,
        display="none",
    )
    assert status.complete and status.location
    scan_dir = Path(status.location)
    uuid = pq.read_table(
        scan_dir / "probe.parquet", columns=["uuid"], partitioning=None
    )["uuid"][0]
    return ScanRow(scan_dir, "probe", uuid.as_py())


@pytest.fixture(scope="module")
def reference_row(tmp_path_factory: pytest.TempPathFactory) -> ScanRow:
    return _scan(tmp_path_factory.mktemp("scans"), "reference")


@pytest.fixture(scope="module")
def legacy_inline_row(tmp_path_factory: pytest.TempPathFactory) -> ScanRow:
    """A copy-mode row in a parquet written before the reference columns existed."""
    row = _scan(tmp_path_factory.mktemp("scans"), "copy")
    table = pq.read_table(row.parquet, partitioning=None)
    pq.write_table(table.drop_columns(["input_storage", "input_content"]), row.parquet)
    return row


def _get(client: TestClient, url: str) -> dict[str, Any]:
    response = client.get(url)
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def _set_columns(row: ScanRow, **values: str | None) -> None:
    table = pq.read_table(row.parquet, partitioning=None)
    for name, value in values.items():
        index = table.schema.get_field_index(name)
        assert index >= 0
        table = table.set_column(index, name, pa.array([value], type=pa.string()))
    pq.write_table(table, row.parquet)


def test_scout_view_resolves_like_copy(reference_row: ScanRow, tmp_path: Path) -> None:
    copy = _scan(tmp_path / "scans", "copy")
    (tmp_path / "index.html").write_text("<html></html>")
    app = standalone_view_app(
        view_config=None,
        network_policy=resolve_viewer_network_policy(bind_host="127.0.0.1", port=7576),
        directory=tmp_path,
    )
    with TestClient(app, base_url="http://localhost:7576") as client:
        body = _get(client, "/api/v2" + reference_row.url())
        inline = _get(client, "/api/v2" + copy.url())

    assert set(body) == set(COLUMNS)
    assert body["input_storage"] == "reference"
    assert body["input_type"] == "transcript"
    assert len(body["input"]["messages"]) == 2
    assert body["input"]["events"] == []
    assert body["input"] == inline["input"]
    assert body["input_data"] == inline["input_data"]
    assert body["scan_events"] is not None


@pytest.mark.parametrize(
    ("column", "expected"), [("input", {"events": []}), ("input_data", {"calls": []})]
)
def test_only_requested_columns(
    reference_row: ScanRow, column: str, expected: dict[str, Any]
) -> None:
    calls = []

    async def resolve(
        request: Request, row: Mapping[str, Any], source: ScanTranscripts | None
    ) -> ResolvedInput:
        assert request.method == "GET"
        assert source is not None and source.type == "eval_log"
        assert set(row) == {
            "input_storage",
            "transcript_id",
            "transcript_source_uri",
            "transcript_task_id",
            "transcript_task_repeat",
            "input_content",
        }
        calls.append(row["input_storage"])
        return ResolvedInput('{"events":[]}', '{"calls":[]}')

    client = TestClient(v2_api_app(input_reference_resolver=resolve))
    assert _get(client, reference_row.url([column])) == {column: expected}
    assert calls == ["reference"]


def test_reference_row_is_not_resolved_by_default(reference_row: ScanRow) -> None:
    body = _get(TestClient(v2_api_app()), reference_row.url())

    assert body["input"] is None
    assert body["input_data"] is None
    assert body["input_storage"] == "reference"
    assert body["scan_events"] is not None
    assert body["input_error"] == {
        "reason": "not_resolved",
        "message": "This result's input is stored by reference, and this server "
        "does not resolve references.",
    }


def test_host_refusal_clears_input_and_keeps_other_columns(tmp_path: Path) -> None:
    async def forbid(
        request: Request, row: Mapping[str, Any], source: ScanTranscripts | None
    ) -> ResolvedInput:
        raise InputReferenceUnavailable("forbidden", "You can't see this sample.")

    ref = _scan(tmp_path, "reference")
    _set_columns(ref, input='{"stale":true}', input_data='{"stale":true}')
    body = _get(TestClient(v2_api_app(input_reference_resolver=forbid)), ref.url())
    assert body["input"] is None and body["input_data"] is None
    assert body["scan_events"] is not None
    assert body["input_error"] == {
        "reason": "forbidden",
        "message": "You can't see this sample.",
    }


def test_host_outage_propagates(reference_row: ScanRow) -> None:
    async def outage(
        request: Request, row: Mapping[str, Any], source: ScanTranscripts | None
    ) -> ResolvedInput:
        raise HTTPException(status_code=503)

    client = TestClient(v2_api_app(input_reference_resolver=outage))
    assert client.get(reference_row.url()).status_code == 503


def test_skip_resolution(
    reference_row: ScanRow, legacy_inline_row: ScanRow, tmp_path: Path
) -> None:
    async def fail(
        request: Request, row: Mapping[str, Any], source: ScanTranscripts | None
    ) -> ResolvedInput:
        pytest.fail("unexpected resolution")

    client = TestClient(v2_api_app(input_reference_resolver=fail))
    assert set(_get(client, reference_row.url(["scan_events"]))) == {"scan_events"}
    inline = _scan(tmp_path, "copy")
    for ref in (legacy_inline_row, inline):
        body = _get(client, ref.url())
        assert "input_error" not in body
        assert len(body["input"]["messages"]) == 2
    _set_columns(inline, input_storage="unavailable", input=None, input_data=None)
    body = _get(client, inline.url())
    assert body["input"] is None and "input_error" not in body


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"input_content": ""}, "not_resolved"),
        ({"input_content": "{"}, "not_resolved"),
        ({"input_content": "[1]"}, "not_resolved"),
        ({"input_content": '{"metadata":"false"}'}, "not_resolved"),
        ({"input_content": '{"messages":{"user":false}}'}, "not_resolved"),
        ({"input_content": '{"unknown":true}'}, "not_resolved"),
        ({"input_content": '{"messages":["user","unknown"]}'}, "not_resolved"),
        ({"input_content": '{"messages":["all"]}'}, "not_resolved"),
        ({"input_content": '{"events":[""]}'}, "not_resolved"),
        ({"input_content": '{"events":["all"]}'}, "not_resolved"),
        ({"input_content": '{"events":[false]}'}, "not_resolved"),
        ({"input_content": '{"events":[]}'}, "not_resolved"),
        ({"input_content": '{"timeline":["unknown"]}'}, "not_resolved"),
        ({"transcript_id": None}, "not_found"),
        ({"transcript_source_uri": None}, "not_found"),
        ({"transcript_source_uri": "private.json"}, "not_resolved"),
        ({"transcript_id": "unknown"}, "not_found"),
    ],
)
def test_standalone_unreadable_row(
    tmp_path: Path, values: dict[str, str | None], reason: str
) -> None:
    row = _scan(tmp_path, "reference")
    _set_columns(row, **values)
    body = _get(
        TestClient(v2_api_app(input_reference_resolver=resolve_standalone_input)),
        row.url(),
    )
    assert body["input"] is None and body["input_data"] is None
    assert body["scan_events"] is not None
    assert body["input_error"]["reason"] == reason
    assert "private" not in body["input_error"]["message"]


def test_standalone_legacy_filters(tmp_path: Path) -> None:
    row = _scan(tmp_path, "reference")
    _set_columns(
        row,
        input_content='{"messages":"user","events":["score_edit"],"timeline":true}',
    )
    body = _get(
        TestClient(v2_api_app(input_reference_resolver=resolve_standalone_input)),
        row.url(),
    )
    assert [message["role"] for message in body["input"]["messages"]] == ["user"]


def test_standalone_source_limit(
    reference_row: ScanRow, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = TestClient(v2_api_app(input_reference_resolver=resolve_standalone_input))
    with zipfile.ZipFile(LOGS) as z:
        size = z.getinfo("samples/1_epoch_1.json").file_size
    monkeypatch.setattr(_input_reference, "MAX_INPUT_BYTES", size)
    assert len(_get(client, reference_row.url())["input"]["messages"]) == 2
    monkeypatch.setattr(_input_reference, "MAX_INPUT_BYTES", size - 1)
    body = _get(client, reference_row.url())
    assert body["input"] is None and body["input_data"] is None
    assert body["input_error"]["reason"] == "too_large"
    assert "whole uncompressed .eval sample" in body["input_error"]["message"]
    assert "before filtering" in body["input_error"]["message"]
    assert body["scan_events"] is not None


@pytest.mark.asyncio
async def test_standalone_database_source(tmp_path: Path) -> None:
    log = Path(shutil.copy(LOGS, tmp_path))
    sample = (await read_eval_log_sample_summaries_async(str(log)))[0]
    assert sample.uuid is not None
    location = tmp_path / "database"
    async with transcripts_db(str(location)) as db:
        await db.insert(
            [
                Transcript(
                    transcript_id=sample.uuid,
                    source_uri=str(log),
                    messages=[ChatMessageUser(content="from the database")],
                )
            ]
        )

    row = await anyio.to_thread.run_sync(
        _scan, tmp_path / "scans", "reference", location
    )
    client = TestClient(v2_api_app(input_reference_resolver=resolve_standalone_input))

    def contents() -> str:
        body = _get(client, row.url())
        assert body["input"] is not None, body.get("input_error")
        return str(body["input"]["messages"][0]["content"])

    assert contents() == "from the database"
    # Adding the original log below the database must not change the source.
    log.rename(location / log.name)
    assert contents() == "from the database"
    (location / log.name).unlink()
    assert contents() == "from the database"


def test_row_lookup_runs_off_the_server_loop(
    reference_row: ScanRow, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: dict[str, int] = {}

    async def results(scan_location: str) -> ScanResultsArrow:
        threads["loop"] = threading.get_ident()
        result = await scan_results_arrow_async(scan_location)
        get_fields = result.get_fields

        def spy(*args: Any) -> dict[str, Any]:
            threads["lookup"] = threading.get_ident()
            return get_fields(*args)

        monkeypatch.setattr(result, "get_fields", spy)
        return result

    monkeypatch.setattr(_api_v2_scans, "scan_results_arrow_async", results)

    _get(TestClient(v2_api_app()), reference_row.url())

    # The parquet read blocks, and the endpoint awaits (design/fastapi-async.md).
    assert threads["lookup"] != threads["loop"]


@pytest.mark.asyncio
@pytest.mark.parametrize("database", [False, True])
async def test_another_request_can_finish_during_lookup(
    tmp_path: Path, database: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hold a cold database read until a second request returns on the same loop."""
    if database:
        source = tmp_path / "db"
        async with transcripts_db(str(source)) as db:
            await db.insert(
                [
                    Transcript(
                        transcript_id="sample", messages=[ChatMessageUser(content="hi")]
                    )
                ]
            )
    else:
        source = Path(shutil.copy(LOGS, tmp_path))

    row = await anyio.to_thread.run_sync(_scan, tmp_path / "scans", "reference", source)
    EvalLogTranscriptsView.clear_cache()
    started = threading.Event()
    resume = threading.Event()
    operation = duckdb.connect if database else pd.DataFrame.to_sql

    def slow_lookup(*args: Any, **kwargs: Any) -> Any:
        started.set()
        if not resume.wait(timeout=10):
            raise TimeoutError("second request could not make progress")
        return operation(*args, **kwargs)

    if database:
        monkeypatch.setattr(duckdb, "connect", slow_lookup)
    else:
        monkeypatch.setattr(pd.DataFrame, "to_sql", slow_lookup)

    app = v2_api_app(input_reference_resolver=resolve_standalone_input)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:

        async def read_input() -> None:
            response = await client.get(row.url())
            body = response.json()
            assert body["input"] is not None, body.get("input_error")
            assert body["input"]["messages"]

        async def read_uuid() -> None:
            try:
                assert await anyio.to_thread.run_sync(started.wait, 10)
                response = await client.get(row.url(["uuid"]))
                assert response.json() == {"uuid": row.uuid}
            finally:
                resume.set()

        await tg_collect([read_input, read_uuid])
