"""Cursor paging must not lose rows whose sort value is null.

Scans are listed from SQLite and transcripts from a parquet DB through DuckDB.
The engines place NULL differently by default; listings sort it as the lowest
value on both.
"""

import base64
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from inspect_ai.log import EvalSample, read_eval_log_async, write_eval_log_async
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_ai.model._model_config import ModelConfig
from inspect_ai.scorer import Score
from inspect_scout import transcripts_db
from inspect_scout._recorder.summary import Summary
from inspect_scout._scanspec import ScannerSpec, ScanSpec
from inspect_scout._transcript.database.factory import transcripts_view
from inspect_scout._transcript.types import Transcript
from inspect_scout._view._api_v2 import v2_api_app

SortDir = Literal["ASC", "DESC"]
PageDir = Literal["forward", "backward"]
# A limit of 1 puts every row, null or not, in the cursor once.
CASES = [
    (sort, page, limit)
    for sort in ("ASC", "DESC")
    for page in ("forward", "backward")
    for limit in (1, 3)
]


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def _walk(
    client: TestClient,
    url: str,
    id_col: str,
    body: dict[str, Any],
    direction: PageDir,
    limit: int,
) -> list[str]:
    """Follow next_cursor until it is null and return ids in sort order."""
    ids: list[str] = []
    cursor: dict[str, Any] | None = None
    for _ in range(50):
        resp = client.post(
            url,
            json=body
            | {
                "pagination": {"limit": limit, "cursor": cursor, "direction": direction}
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        page_ids = [item[id_col] for item in data["items"]]
        assert len(page_ids) <= limit
        ids = ids + page_ids if direction == "forward" else page_ids + ids
        cursor = data["next_cursor"]
        if cursor is None:
            return ids
    raise AssertionError(f"paging did not terminate: {ids}")


def _assert_nulls_lowest(ids: list[str], null_ids: set[str], sort: SortDir) -> None:
    edge = ids[: len(null_ids)] if sort == "ASC" else ids[-len(null_ids) :]
    assert set(edge) == null_ids, ids


def _unpaged(
    client: TestClient, url: str, id_col: str, body: dict[str, Any]
) -> list[str]:
    resp = client.post(url, json=body)
    assert resp.status_code == 200, resp.text
    return [item[id_col] for item in resp.json()["items"]]


@pytest.fixture
def scans_dir(tmp_path: Path) -> Path:
    """Eight scans, three of them with a null model."""
    models = ["m-a", None, "m-b", "m-a", None, "m-c", None, "m-b"]
    for i, model in enumerate(models):
        scan_dir = tmp_path / f"scan_id=scan-{i:03d}"
        scan_dir.mkdir(parents=True)
        spec = ScanSpec(
            scan_id=f"scan-{i:03d}",
            scan_name="job",
            scanners={"refusal": ScannerSpec(name="refusal")},
            timestamp=datetime(2025, 1, 1, i),
            model=None if model is None else ModelConfig(model=model),
        )
        (scan_dir / "_scan.json").write_text(spec.model_dump_json())
        (scan_dir / "_summary.json").write_text(
            Summary(scanners=["refusal"]).model_dump_json()
        )
    return tmp_path


@pytest_asyncio.fixture
async def transcripts_dir(tmp_path: Path) -> Path:
    """Eight transcripts, three of them with a null score."""
    scores = [0.3, None, 0.1, 0.3, None, 0.2, None, 0.1]
    async with transcripts_db(str(tmp_path)) as db:
        await db.insert(
            [
                Transcript(
                    transcript_id=f"t{i:03d}",
                    source_type="test",
                    source_id=f"src-{i}",
                    source_uri=f"test://uri/{i}",
                    score=score,
                    metadata={},
                    messages=[ChatMessageUser(content="Q")],
                    events=[],
                )
                for i, score in enumerate(scores)
            ]
        )
    return tmp_path


@pytest.mark.parametrize("sort,direction,limit", CASES)
def test_scans_paging_keeps_null_sort_values(
    scans_dir: Path, sort: SortDir, direction: PageDir, limit: int
) -> None:
    client = TestClient(v2_api_app())
    url = f"/scans/{_b64(str(scans_dir))}"
    body: dict[str, Any] = {
        "order_by": [
            {"column": "model", "direction": sort},
            {"column": "scan_id", "direction": "ASC"},
        ]
    }

    expected = _unpaged(client, url, "scan_id", body)
    assert len(expected) == 8
    _assert_nulls_lowest(expected, {"scan-001", "scan-004", "scan-006"}, sort)
    assert _walk(client, url, "scan_id", body, direction, limit) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("sort,direction,limit", CASES)
async def test_transcripts_paging_keeps_null_sort_values(
    transcripts_dir: Path, sort: SortDir, direction: PageDir, limit: int
) -> None:
    client = TestClient(v2_api_app())
    url = f"/transcripts/{_b64(str(transcripts_dir))}"
    body: dict[str, Any] = {
        "order_by": [
            {"column": "score", "direction": sort},
            {"column": "transcript_id", "direction": "ASC"},
        ]
    }

    expected = _unpaged(client, url, "transcript_id", body)
    assert len(expected) == 8
    _assert_nulls_lowest(expected, {"t001", "t004", "t006"}, sort)
    assert _walk(client, url, "transcript_id", body, direction, limit) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["parquet", "eval_log"])
@pytest.mark.parametrize("sort,expected", [("ASC", "dcab"), ("DESC", "abcd")])
@pytest.mark.parametrize("direction", ["forward", "backward"])
async def test_transcripts_paging_by_structured_score(
    tmp_path: Path, engine: str, sort: SortDir, expected: str, direction: PageDir
) -> None:
    scores = {"a": '{"k":"é"}', "b": '{"k":"é"}', "c": '{"k": "\\u00e9"}', "d": "[1,2]"}
    if engine == "parquet":
        data = {"transcript_id": list(scores), "score": list(scores.values())}
        pq.write_table(pa.table(data), tmp_path / "data.parquet")
    else:
        template = (
            Path(__file__).parents[1]
            / "recorder/logs/2025-11-07T10-59-47-05-00_websearch-addition-problem_LqPDntDnkk4h2fSqQ8i6CE.eval"
        )
        log = await read_eval_log_async(str(template), header_only=True)
        log.samples = [
            EvalSample(
                id=tid,
                uuid=tid,
                epoch=1,
                input="Q",
                target="A",
                scores={"test": Score(value=score, metadata={"success": True})},
            )
            for tid, score in scores.items()
        ]
        await write_eval_log_async(log, str(tmp_path / template.name))

    async with transcripts_view(str(tmp_path)) as view:
        infos = [info async for info in view.select()]
    assert len(infos) == len(scores)
    for info in infos:
        assert type(info).model_validate_json(info.model_dump_json()) == info

    client = TestClient(v2_api_app())
    url = f"/transcripts/{_b64(str(tmp_path))}"
    body = {"order_by": [{"column": "score", "direction": sort}]}
    assert _walk(client, url, "transcript_id", body, direction, 1) == list(expected)

    for limit in (2, 4):
        ids = expected[:limit] if direction == "forward" else expected[-limit:]
        edge = ids[-1] if direction == "forward" else ids[0]
        page = client.post(
            url,
            json=body
            | {"pagination": {"limit": limit, "cursor": None, "direction": direction}},
        ).json()
        assert page["next_cursor"] == {"score": scores[edge], "transcript_id": edge}
        assert [item["score"] for item in page["items"]] == [
            json.loads(scores[tid]) for tid in ids
        ]


@pytest.mark.parametrize("limit", [1, 3])
def test_backward_paging_with_cursor_returns_rows_just_before_it(
    scans_dir: Path, limit: int
) -> None:
    client = TestClient(v2_api_app())
    url = f"/scans/{_b64(str(scans_dir))}"
    body: dict[str, Any] = {"order_by": [{"column": "scan_id", "direction": "ASC"}]}

    expected = _unpaged(client, url, "scan_id", body)
    assert _walk(client, url, "scan_id", body, "backward", limit) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("sort", ["ASC", "DESC"])
@pytest.mark.parametrize("column", ["difficulty", "tags", "filename"])
async def test_transcripts_paging_by_column_outside_transcript_info(
    tmp_path: Path, sort: SortDir, column: str
) -> None:
    """Metadata keys (scalar or JSON) and parquet's `filename` column."""
    async with transcripts_db(str(tmp_path)) as db:
        await db.insert(
            [
                Transcript(
                    transcript_id=f"t{i:03d}",
                    source_type="test",
                    source_id=f"src-{i}",
                    source_uri=f"test://uri/{i}",
                    metadata={
                        "difficulty": difficulty,
                        "tags": None if difficulty is None else [difficulty],
                    },
                    messages=[ChatMessageUser(content="Q")],
                    events=[],
                )
                for i, difficulty in enumerate([30, None, 10, 20])
            ]
        )
    client = TestClient(v2_api_app())
    url = f"/transcripts/{_b64(str(tmp_path))}"
    body: dict[str, Any] = {
        "order_by": [
            {"column": column, "direction": sort},
            {"column": "transcript_id", "direction": "ASC"},
        ]
    }

    expected = _unpaged(client, url, "transcript_id", body)
    assert len(expected) == 4
    assert _walk(client, url, "transcript_id", body, "forward", 1) == expected

    # Building the cursor from the last row must not change how that row reads.
    page = client.post(
        url,
        json=body
        | {"pagination": {"limit": 4, "cursor": None, "direction": "forward"}},
    ).json()
    assert page["next_cursor"] is not None
    assert page["items"] == client.post(url, json=body).json()["items"]
