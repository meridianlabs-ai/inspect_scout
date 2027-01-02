"""Tests for ParquetTranscriptDB implementation."""

import contextlib
import json
import logging
import shutil
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Iterator, Literal

import duckdb
import psutil
import pyarrow as pa
import pytest
import pytest_asyncio
from inspect_ai.event._event import Event
from inspect_ai.model._chat_message import ChatMessage, ChatMessageUser
from inspect_scout import Transcripts, transcripts_db, transcripts_from
from inspect_scout import columns as c
from inspect_scout._query import Condition, Query
from inspect_scout._query.order_by import OrderBy
from inspect_scout._transcript.database.parquet import (
    PARQUET_TRANSCRIPTS_GLOB,
    ParquetTranscriptsDB,
)
from inspect_scout._transcript.database.parquet import (
    transcripts as transcripts_module,
)
from inspect_scout._transcript.database.parquet.page_reader import Cell
from inspect_scout._transcript.database.parquet.types import INDEX_DIR
from inspect_scout._transcript.database.reader import TranscriptsViewReader
from inspect_scout._transcript.types import (
    Transcript,
    TranscriptContent,
    TranscriptInfo,
    TranscriptMessagesAndEvents,
)
from pydantic import JsonValue


# Test data helpers
def create_sample_transcript(
    id: str = "test-001",
    source_id: str = "source-001",
    source_uri: str = "test://uri",
    model: str | None = None,
    task: str | None = None,
    score: JsonValue | None = None,
    score_explanation: str | None = None,
    metadata: dict[str, Any] | None = None,
    messages: list[ChatMessage] | None = None,
    events: list[Event] | None = None,
) -> Transcript:
    """Create a test transcript with customizable fields."""
    return Transcript(
        transcript_id=id,
        source_type="test",
        source_id=source_id,
        source_uri=source_uri,
        task_set=task,
        model=model,
        score=score,
        score_explanation=score_explanation,
        metadata=metadata or {},
        messages=messages or [ChatMessageUser(content="Test message")],
        events=events or [],
    )


def create_test_transcripts(count: int = 10) -> list[Transcript]:
    """Create multiple test transcripts with varied metadata."""
    transcripts = []
    models = ["gpt-4", "gpt-3.5-turbo", "claude-3-opus"]
    tasks = ["math", "coding", "qa"]

    for i in range(count):
        transcripts.append(
            create_sample_transcript(
                id=f"sample-{i:03d}",
                source_id=f"eval-{i // 5:02d}",  # Group into evals
                source_uri=f"test://log-{i:03d}.json",
                model=models[i % 3],
                task=tasks[i % 3],
                score=0.5 + (i % 10) * 0.05,
                score_explanation=f"answer {i} matched the target",
                metadata={
                    "temperature": 0.5 + (i % 5) * 0.1,
                    "index": i,
                    "mean": 0.8,  # Moved to metadata
                    "completeness": 0.9,  # Moved to metadata
                    "var_a": i,  # Moved to metadata
                    "var_b": f"value_{i}",  # Moved to metadata
                },
                messages=[
                    ChatMessageUser(content=f"Question {i}"),
                ],
                events=[],
            )
        )

    return transcripts


async def async_transcript_generator(count: int) -> AsyncIterator[Transcript]:
    """Generate transcripts asynchronously for streaming tests."""
    for i in range(count):
        yield create_sample_transcript(
            id=f"async-{i:03d}",
            source_id=f"async-source-{i}",
            metadata={"index": i, "async": True},
        )


# Fixtures
@pytest.fixture
def test_location(tmp_path: Path) -> Path:
    """Create temporary directory for Parquet files."""
    location = tmp_path / "transcript_db"
    location.mkdir(parents=True, exist_ok=True)
    return location


@pytest.fixture
def sample_transcripts() -> list[Transcript]:
    """Create sample transcripts for testing."""
    return create_test_transcripts(20)


@pytest_asyncio.fixture
async def parquet_db(test_location: Path) -> AsyncIterator[ParquetTranscriptsDB]:
    """Create and connect to a ParquetTranscriptDB."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()
    yield db
    await db.disconnect()


@pytest_asyncio.fixture
async def populated_db(
    parquet_db: ParquetTranscriptsDB, sample_transcripts: list[Transcript]
) -> ParquetTranscriptsDB:
    """Create a database with pre-inserted test data."""
    await parquet_db.insert(sample_transcripts)
    return parquet_db


# Basic Operations Tests
@pytest.mark.asyncio
async def test_connect_disconnect(test_location: Path) -> None:
    """Test database connection lifecycle."""
    db = ParquetTranscriptsDB(str(test_location))

    # Initially not connected
    assert db._conn is None

    # Connect
    await db.connect()
    assert db._conn is not None

    # Disconnect
    await db.disconnect()
    assert db._conn is None


@pytest.mark.asyncio
async def test_insert_single_batch(
    parquet_db: ParquetTranscriptsDB, test_location: Path
) -> None:
    """Test inserting a small batch of transcripts."""
    transcripts = create_test_transcripts(5)
    await parquet_db.insert(transcripts)

    # Verify Parquet file was created
    parquet_files = list(test_location.glob(PARQUET_TRANSCRIPTS_GLOB))
    assert len(parquet_files) == 1


@pytest.mark.asyncio
async def test_insert_multiple_batches(test_location: Path) -> None:
    """Test inserting large batch with size-based splitting.

    Transcripts are processed sequentially and split into batches
    based on target file size, regardless of source_id.
    """
    # Create database with very small target_file_size_mb to force batching
    # Use 0.01 MB (10KB) to ensure multiple batches with small test transcripts
    parquet_db = ParquetTranscriptsDB(str(test_location), target_file_size_mb=0.01)
    await parquet_db.connect()

    try:
        # Create 500 transcripts with source_id groups of 250
        # This will create 2 source_ids: eval-00 (transcripts 0-249), eval-01 (transcripts 250-499)
        transcripts = []
        for i in range(500):
            transcripts.append(
                create_sample_transcript(
                    id=f"sample-{i:03d}",
                    source_id=f"eval-{i // 250:02d}",  # Groups of 250 to test batch splitting
                    source_uri=f"test://log-{i:03d}.json",
                    model=["gpt-4", "gpt-3.5-turbo", "claude-3-opus"][i % 3],
                    task=["math", "coding", "qa"][i % 3],
                    score=0.5 + (i % 10) * 0.05,
                    metadata={
                        "temperature": 0.5 + (i % 5) * 0.1,
                        "index": i,
                        "mean": 0.8,
                        "completeness": 0.9,
                        "var_a": i,
                        "var_b": f"value_{i}",
                    },
                )
            )

        await parquet_db.insert(transcripts)

        # Expected file count:
        # - 500 transcripts total with target_file_size_mb=0.01
        # - Small test transcripts result in multiple files based on accumulated size
        # - Should create multiple parquet files (exact count depends on serialized size)
        parquet_files = list(test_location.glob(PARQUET_TRANSCRIPTS_GLOB))
        assert len(parquet_files) >= 2, (
            f"Expected multiple files, got {len(parquet_files)}"
        )
        assert len(parquet_files) <= 20, (
            f"Expected reasonable number of files, got {len(parquet_files)}"
        )

    finally:
        await parquet_db.disconnect()


@pytest.mark.asyncio
async def test_insert_async_iterator(
    parquet_db: ParquetTranscriptsDB, test_location: Path
) -> None:
    """Test inserting from async iterator."""
    await parquet_db.insert(async_transcript_generator(15))

    # Verify data was inserted
    transcript_ids = await parquet_db.transcript_ids(Query())
    assert len(transcript_ids) == 15


@pytest.mark.asyncio
async def test_count_all(populated_db: ParquetTranscriptsDB) -> None:
    """Test counting all transcripts."""
    transcript_ids = await populated_db.transcript_ids(Query())
    assert len(transcript_ids) == 20


@pytest.mark.asyncio
async def test_count_with_limit(populated_db: ParquetTranscriptsDB) -> None:
    """Test counting with limit parameter."""
    transcript_ids = await populated_db.transcript_ids(Query(limit=5))
    assert len(transcript_ids) == 5


# Query & Filtering Tests
@pytest.mark.asyncio
async def test_select_all(populated_db: ParquetTranscriptsDB) -> None:
    """Test selecting all transcripts."""
    results = [info async for info in populated_db.select(Query())]
    assert len(results) == 20

    # Verify TranscriptInfo structure
    first = results[0]
    assert isinstance(first, TranscriptInfo)
    assert first.transcript_id is not None
    assert first.source_id is not None
    assert first.source_uri is not None


@pytest.mark.asyncio
async def test_select_with_where(populated_db: ParquetTranscriptsDB) -> None:
    """Test filtering by metadata conditions."""
    # Filter by model (now a direct column, not nested in metadata JSON)
    condition = c.model == "gpt-4"
    results = [info async for info in populated_db.select(Query(where=[condition]))]

    # Should have ~7 results (20 total / 3 models)
    assert 6 <= len(results) <= 7

    # Verify all results match condition
    for info in results:
        assert info.model == "gpt-4"


@pytest.mark.asyncio
async def test_select_with_limit(populated_db: ParquetTranscriptsDB) -> None:
    """Test limiting results."""
    results = [info async for info in populated_db.select(Query(limit=5))]
    assert len(results) == 5


@pytest.mark.asyncio
async def test_count_method_all(populated_db: ParquetTranscriptsDB) -> None:
    """Test count() method with no filter."""
    count = await populated_db.count(Query())
    assert count == 20


@pytest.mark.asyncio
async def test_count_method_with_where(populated_db: ParquetTranscriptsDB) -> None:
    """Test count() method with filter condition."""
    count = await populated_db.count(Query(where=[c.model == "gpt-4"]))
    assert 6 <= count <= 7


@pytest.mark.asyncio
async def test_distinct_no_condition(populated_db: ParquetTranscriptsDB) -> None:
    """Test distinct() without condition."""
    values = await populated_db.distinct("model", None)
    assert set(values) == {"gpt-4", "gpt-3.5-turbo", "claude-3-opus"}
    # Verify sorted ascending
    str_values = [str(v) for v in values]
    assert str_values == sorted(str_values)


@pytest.mark.asyncio
async def test_distinct_with_condition(populated_db: ParquetTranscriptsDB) -> None:
    """Test distinct() with filter condition."""
    condition = c.task_set == "math"
    values = await populated_db.distinct("model", condition)
    # Should still have all 3 models (math task has all models in test data)
    assert len(values) <= 3
    str_values = [str(v) for v in values]
    assert str_values == sorted(str_values)


@pytest.mark.asyncio
async def test_distinct_empty_result(populated_db: ParquetTranscriptsDB) -> None:
    """Test distinct() with no matching results."""
    condition = c.model == "nonexistent"
    values = await populated_db.distinct("task_set", condition)
    assert values == []


@pytest.mark.asyncio
async def test_select_with_shuffle(populated_db: ParquetTranscriptsDB) -> None:
    """Test shuffle with deterministic seed."""
    # Get results with same seed twice
    results1 = [
        info.transcript_id async for info in populated_db.select(Query(shuffle=42))
    ]
    results2 = [
        info.transcript_id async for info in populated_db.select(Query(shuffle=42))
    ]

    # Should be same order
    assert results1 == results2

    # Get results with different seed
    results3 = [
        info.transcript_id async for info in populated_db.select(Query(shuffle=123))
    ]

    # Should be different order (very likely)
    assert results1 != results3


@pytest.mark.asyncio
async def test_shuffle_before_limit(populated_db: ParquetTranscriptsDB) -> None:
    """Verify limit applies to shuffled results (shuffle happens before limit)."""
    # Get all results with shuffle
    all_shuffled = [
        info.transcript_id async for info in populated_db.select(Query(shuffle=42))
    ]

    # Get limited results with same shuffle seed
    limited = [
        info.transcript_id
        async for info in populated_db.select(Query(shuffle=42, limit=5))
    ]

    # Limited should be prefix of full shuffled (proving limit applied AFTER shuffle)
    assert limited == all_shuffled[:5]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "column,direction,extractor,reverse",
    [
        (c.index.name, "ASC", lambda info: info.metadata.get("index"), False),
        (c.index.name, "DESC", lambda info: info.metadata.get("index"), True),
        (c.task_set.name, "ASC", lambda info: info.task_set, False),
        (c.task_set.name, "DESC", lambda info: info.task_set, True),
    ],
)
async def test_select_with_order_by_single_column(
    populated_db: ParquetTranscriptsDB,
    column: str,
    direction: Literal["ASC", "DESC"],
    extractor: Any,
    reverse: bool,
) -> None:
    """Test ordering by single column with various directions."""
    results = [
        info
        async for info in populated_db.select(
            Query(order_by=[OrderBy(column, direction)])
        )
    ]
    values = [extractor(info) for info in results if extractor(info) is not None]
    assert values == sorted(values, reverse=reverse)


@pytest.mark.asyncio
async def test_select_with_order_by_chaining(
    populated_db: ParquetTranscriptsDB,
) -> None:
    """Test ordering with multiple columns (tie-breaking)."""
    # Order by task_set ASC, then index DESC
    results = [
        info
        async for info in populated_db.select(
            Query(
                order_by=[
                    OrderBy(c.task_set.name, "ASC"),
                    OrderBy(c.index.name, "DESC"),
                ]
            )
        )
    ]

    # Group by task_set and verify indices are descending within each task_set
    from itertools import groupby
    from typing import cast

    for _task_set, group in groupby(results, key=lambda r: r.task_set):
        indices = [
            cast(int, r.metadata.get("index"))
            for r in group
            if r.metadata.get("index") is not None
        ]
        assert indices == sorted(indices, reverse=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "where_clause,limit,expected_results",
    [
        (
            [c.task_set == "math"],
            None,
            lambda results: all(r.task_set == "math" for r in results),
        ),
        ([], 5, lambda results: len(results) == 5),
    ],
)
async def test_order_by_with_where_and_limit(
    populated_db: ParquetTranscriptsDB,
    where_clause: list[Any],
    limit: int | None,
    expected_results: Any,
) -> None:
    """Test combining where clause and limit with order_by."""
    results = [
        info
        async for info in populated_db.select(
            Query(
                where=where_clause, limit=limit, order_by=[OrderBy(c.index.name, "ASC")]
            )
        )
    ]

    # Verify results match expectations
    assert expected_results(results)

    # Verify ordering
    from typing import cast

    indices = [
        cast(int, result.metadata.get("index"))
        for result in results
        if result.metadata.get("index") is not None
    ]
    assert indices == sorted(indices)


@pytest.mark.asyncio
async def test_shuffle_deterministic(populated_db: ParquetTranscriptsDB) -> None:
    """Test that shuffle with same seed produces deterministic order."""
    # Get results with shuffle
    results1 = [
        info.transcript_id
        async for info in populated_db.select(Query(limit=10, shuffle=42))
    ]

    # Get results with same shuffle seed - should be same order
    results2 = [
        info.transcript_id
        async for info in populated_db.select(Query(limit=10, shuffle=42))
    ]
    assert results1 == results2

    # Get results without shuffle - should be different
    results3 = [
        info.transcript_id
        async for info in populated_db.select(
            Query(limit=10, order_by=[OrderBy(c.index.name, "ASC")])
        )
    ]
    assert results1 != results3  # Shuffled vs ordered should differ


async def _count(db: ParquetTranscriptsDB, info: TranscriptInfo) -> None:
    await db.count()


async def _read(db: ParquetTranscriptsDB, info: TranscriptInfo) -> None:
    await db.read(info, TranscriptContent(messages="all"))


async def _read_messages_events(db: ParquetTranscriptsDB, info: TranscriptInfo) -> None:
    await db.read_messages_events(info)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", [_count, _read, _read_messages_events])
async def test_shuffle_after_single_row_read(
    populated_db: ParquetTranscriptsDB,
    operation: Callable[[ParquetTranscriptsDB, TranscriptInfo], Awaitable[None]],
) -> None:
    """A shuffled query works after a read that fetches one row."""
    info = [info async for info in populated_db.select(Query(limit=1))][0]
    await operation(populated_db, info)
    ids = await populated_db.transcript_ids(Query(shuffle=42))
    assert len(ids) == 20


@pytest.mark.asyncio
async def test_order_by_empty_results(populated_db: ParquetTranscriptsDB) -> None:
    """Test order_by on empty result set."""
    results = [
        info
        async for info in populated_db.select(
            Query(
                where=[c.task_set == "nonexistent"],
                order_by=[OrderBy(c.index.name, "ASC")],
            )
        )
    ]
    assert len(results) == 0


@pytest.mark.asyncio
async def test_metadata_dsl_queries(populated_db: ParquetTranscriptsDB) -> None:
    """Test various Condition operators."""
    # Greater than
    results = [info async for info in populated_db.select(Query(where=[c.index > 15]))]
    assert len(results) == 4  # indices 16, 17, 18, 19

    # Less than or equal
    results = [info async for info in populated_db.select(Query(where=[c.index <= 5]))]
    assert len(results) == 6  # indices 0-5

    # IN operator
    results = [
        info
        async for info in populated_db.select(
            Query(where=[c.task_set.in_(["math", "coding"])])
        )
    ]
    assert len(results) >= 10  # At least 2/3 of results


@pytest.mark.asyncio
async def test_json_path_queries(populated_db: ParquetTranscriptsDB) -> None:
    """Test querying metadata fields."""
    # Query by temperature value
    results = [
        info async for info in populated_db.select(Query(where=[c.temperature > 0.7]))
    ]
    assert len(results) > 0

    # Verify results
    for info in results:
        temp = info.metadata.get("temperature", 0.0)
        assert isinstance(temp, (int, float)) and temp > 0.7


@pytest.mark.asyncio
async def test_complex_conditions(populated_db: ParquetTranscriptsDB) -> None:
    """Test combining conditions with & and |."""
    # AND condition
    condition = (c.model == "gpt-4") & (c.index < 10)
    results = [info async for info in populated_db.select(Query(where=[condition]))]

    for info in results:
        assert info.model == "gpt-4"
        index = info.metadata.get("index", 100)
        assert isinstance(index, int) and index < 10

    # OR condition
    condition = (c.index == 0) | (c.index == 19)
    results = [info async for info in populated_db.select(Query(where=[condition]))]
    assert len(results) == 2


def _info_fields(t: TranscriptInfo) -> dict[str, object]:
    """Every `TranscriptInfo` field, so a read that drops one fails loudly."""
    return {name: getattr(t, name) for name in TranscriptInfo.model_fields}


# Content Loading Tests
@pytest.mark.asyncio
async def test_read_full_content(populated_db: ParquetTranscriptsDB) -> None:
    """Test loading full transcript content."""
    # Get a transcript info
    infos = [info async for info in populated_db.select(Query(limit=1))]
    assert len(infos) == 1

    # Read full content
    content = TranscriptContent(messages="all", events="all")
    transcript = await populated_db.read(infos[0], content)

    # Verify structure
    assert isinstance(transcript, Transcript)
    assert len(transcript.messages) > 0
    # Events are empty in our test data
    assert len(transcript.events) == 0

    assert _info_fields(transcript) == _info_fields(infos[0])


@pytest.mark.asyncio
async def test_read_filtered_messages(populated_db: ParquetTranscriptsDB) -> None:
    """Test filtering messages by type."""
    infos = [info async for info in populated_db.select(Query(limit=1))]

    # Read only user messages
    content = TranscriptContent(messages=["user"], events=None)
    transcript = await populated_db.read(infos[0], content)

    # Should have messages
    assert len(transcript.messages) > 0

    # Should not have events
    assert len(transcript.events) == 0


@pytest.mark.asyncio
async def test_read_no_content(populated_db: ParquetTranscriptsDB) -> None:
    """Test loading metadata only (no content)."""
    infos = [info async for info in populated_db.select(Query(limit=1))]

    # Read with no messages or events
    content = TranscriptContent(messages=None, events=None)
    transcript = await populated_db.read(infos[0], content)

    # Should have no content
    assert len(transcript.messages) == 0
    assert len(transcript.events) == 0

    assert infos[0].score_explanation is not None
    assert _info_fields(transcript) == _info_fields(infos[0])


# Schema & File Management Tests
@pytest.mark.asyncio
async def test_empty_database(parquet_db: ParquetTranscriptsDB) -> None:
    results = [info async for info in parquet_db.select(Query())]
    assert len(results) == 0


@pytest.mark.asyncio
async def test_arbitrary_metadata(parquet_db: ParquetTranscriptsDB) -> None:
    """Test with various metadata structures."""
    transcripts = [
        create_sample_transcript(
            id="complex-1",
            metadata={
                "nested": {"deep": {"value": 42}},
                "array": [1, 2, 3],
                "string": "test",
                "number": 3.14,
                "boolean": True,
                "null": None,
            },
        ),
        create_sample_transcript(
            id="minimal-1",
            metadata={},
        ),
    ]

    await parquet_db.insert(transcripts)

    # Query with nested metadata (use JSON path for nested dicts)
    results = [
        info
        async for info in parquet_db.select(Query(where=[c["nested.deep.value"] == 42]))
    ]
    assert len(results) == 1
    assert results[0].transcript_id == "complex-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition,expected",
    [
        pytest.param(c["scores.value"] < 1, {"0.4", "0.886"}, id="lt"),
        pytest.param(c["scores.value"] <= 1, {"0.4", "0.886", "1"}, id="le"),
        pytest.param(c["scores.value"] > 1, {"1.2"}, id="gt"),
        pytest.param(c["scores.value"] >= 1, {"1", "1.2"}, id="ge"),
        pytest.param(c["scores.value"] == 1, {"1"}, id="eq"),
        pytest.param(c["scores.value"] != 1, {"0.4", "0.886", "1.2"}, id="ne"),
        pytest.param(c["scores.value"].in_([0, 1]), {"1"}, id="in"),
        pytest.param(c["scores.value"].in_([1, 0.4]), {"0.4", "1"}, id="in-mixed"),
        pytest.param(
            c["scores.value"].not_in([0, 1]), {"0.4", "0.886", "1.2"}, id="not-in"
        ),
        pytest.param(
            c["scores.value"].between(0, 1), {"0.4", "0.886", "1"}, id="between"
        ),
        pytest.param(
            c["scores.value"].between(1, 1.5), {"1", "1.2"}, id="between-mixed"
        ),
        pytest.param(c["scores.value"].not_between(0, 1), {"1.2"}, id="not-between"),
        pytest.param(
            c["scores.value"].not_between(1, 1.5),
            {"0.4", "0.886"},
            id="not-between-mixed",
        ),
    ],
)
async def test_integer_filter_on_decimal_json_field(
    parquet_db: ParquetTranscriptsDB, condition: Condition, expected: set[str]
) -> None:
    """Whole-number filters compare with the stored decimal, not a rounded copy."""
    await parquet_db.insert(
        [
            create_sample_transcript(id=str(v), metadata={"scores": {"value": v}})
            for v in (0.4, 0.886, 1, 1.2)
        ]
    )

    results = [info async for info in parquet_db.select(Query(where=[condition]))]

    assert {info.transcript_id for info in results} == expected


@pytest.mark.asyncio
async def test_large_integer_json_filter_is_exact(
    parquet_db: ParquetTranscriptsDB,
) -> None:
    """Neighbouring integers beyond 2**53 share a DOUBLE and must stay distinct."""
    values = [2**53 - 1, 2**53, 2**53 + 1]
    await parquet_db.insert(
        [
            create_sample_transcript(id=str(v), metadata={"run": {"seed": v}})
            for v in values
        ]
    )

    async def ids(condition: Condition) -> set[str]:
        query = Query(where=[condition])
        return {info.transcript_id async for info in parquet_db.select(query)}

    for value in values:
        assert await ids(c["run.seed"] == value) == {str(value)}
    assert await ids(c["run.seed"] > 2**53) == {str(2**53 + 1)}
    assert await ids(c["run.seed"].in_([1, 2**53 + 1])) == {str(2**53 + 1)}


@pytest.mark.asyncio
async def test_null_handling(parquet_db: ParquetTranscriptsDB) -> None:
    """Test nullable metadata fields."""
    transcripts = [
        create_sample_transcript(
            id="with-data",
            score=0.95,
            metadata={"key": "value", "a": 1.0, "x": "y"},
        ),
        create_sample_transcript(
            id="without-data",
            metadata={},
        ),
    ]

    await parquet_db.insert(transcripts)

    transcript_ids = await parquet_db.transcript_ids(Query())
    assert len(transcript_ids) == 2


# Integration Tests - ParquetTranscripts
@pytest.mark.asyncio
async def test_factory_function(test_location: Path) -> None:
    """Test transcripts_from_parquet factory function."""
    transcripts = transcripts_from(str(test_location))
    assert transcripts is not None

    # Insert some data
    sample_data = create_test_transcripts(5)
    async with transcripts_db(str(test_location)) as db:
        await db.insert(sample_data)


@pytest.mark.asyncio
async def test_where_filtering(test_location: Path) -> None:
    """Test .where() method on ParquetTranscripts."""
    # Create and populate
    transcripts_obj = transcripts_from(str(test_location))
    async with transcripts_db(str(test_location)) as db:
        await db.insert(create_test_transcripts(20))

    # Filter
    filtered = transcripts_obj.where(c.model == "gpt-4")

    async with filtered.reader() as reader:
        index = [info async for info in reader.index()]
        # Should have fewer than 20
        assert len(index) < 20


@pytest.mark.asyncio
async def test_limit_method(test_location: Path) -> None:
    """Test .limit() method."""
    transcripts_obj = transcripts_from(str(test_location))
    async with transcripts_db(str(test_location)) as db:
        await db.insert(create_test_transcripts(20))

    # Limit
    limited = transcripts_obj.limit(5)

    async with limited.reader() as reader:
        index = [info async for info in reader.index()]
        assert len(index) == 5


@pytest.mark.asyncio
async def test_shuffle_method(test_location: Path) -> None:
    """Test .shuffle() method."""
    transcripts_obj = transcripts_from(str(test_location))
    async with transcripts_db(str(test_location)) as db:
        await db.insert(create_test_transcripts(10))

    # Shuffle with seed
    shuffled = transcripts_obj.shuffle(seed=42)

    async with shuffled.reader() as reader:
        results1 = [info.transcript_id async for info in reader.index()]

    # Shuffle again with same seed
    async with shuffled.reader() as reader:
        results2 = [info.transcript_id async for info in reader.index()]

    # Should be same order
    assert results1 == results2


@pytest.mark.asyncio
async def test_shuffle_method_seed_zero(test_location: Path) -> None:
    """Test .shuffle(0) gives the same order as .shuffle()."""
    async with transcripts_db(str(test_location)) as db:
        await db.insert(create_test_transcripts(10))
    transcripts = transcripts_from(str(test_location))

    async def ids(source: Transcripts) -> list[str]:
        async with source.reader() as reader:
            return [info.transcript_id async for info in reader.index()]

    unshuffled = await ids(transcripts)
    assert await ids(transcripts.shuffle(0)) == await ids(transcripts.shuffle())
    assert await ids(transcripts.shuffle(0)) != unshuffled
    assert await ids(transcripts.shuffle(False)) == unshuffled


# Edge Cases & Error Handling
@pytest.mark.asyncio
async def test_insert_empty_list(parquet_db: ParquetTranscriptsDB) -> None:
    """Test inserting empty iterable."""
    await parquet_db.insert([])

    transcript_ids = await parquet_db.transcript_ids(Query())
    assert len(transcript_ids) == 0


@pytest.mark.asyncio
async def test_query_no_matches(populated_db: ParquetTranscriptsDB) -> None:
    """Test query with no matching results."""
    # Query for non-existent value
    results = [
        info
        async for info in populated_db.select(
            Query(where=[c.model == "non-existent-model"])
        )
    ]
    assert len(results) == 0


@pytest.mark.asyncio
async def test_read_nonexistent_transcript(populated_db: ParquetTranscriptsDB) -> None:
    """Test reading missing transcript."""
    # Create a non-existent TranscriptInfo
    fake_info = TranscriptInfo(
        transcript_id="non-existent-id",
        source_type="test",
        source_id="fake",
        source_uri="fake://uri",
    )

    # Read should return transcript with no content
    content = TranscriptContent(messages="all", events="all")
    transcript = await populated_db.read(fake_info, content)

    # Should not raise error, just return empty
    assert transcript.transcript_id == "non-existent-id"
    assert len(transcript.messages) == 0


# New tests for flattened metadata implementation
@pytest.mark.asyncio
async def test_nested_metadata_stored_as_json(parquet_db: ParquetTranscriptsDB) -> None:
    """Test that nested dicts/arrays are stored as JSON and queryable."""
    transcripts = [
        create_sample_transcript(
            id="nested-1",
            model="gpt-4",
            metadata={
                "config": {
                    "temperature": 0.7,
                    "top_p": 0.9,
                },
                "tags": ["math", "reasoning"],
            },
        ),
        create_sample_transcript(
            id="nested-2",
            model="claude",
            metadata={
                "config": {
                    "temperature": 0.5,
                },
            },
        ),
    ]

    await parquet_db.insert(transcripts)

    # Query by direct field
    results = [
        info async for info in parquet_db.select(Query(where=[c.model == "gpt-4"]))
    ]
    assert len(results) == 1

    # Query by nested field (JSON path into config column)
    results = [
        info
        async for info in parquet_db.select(
            Query(where=[c["config.temperature"] > 0.6])
        )
    ]
    assert len(results) == 1
    assert results[0].transcript_id == "nested-1"

    # Verify nested structures are preserved
    assert results[0].metadata["config"] == {"temperature": 0.7, "top_p": 0.9}
    assert results[0].metadata["tags"] == ["math", "reasoning"]


@pytest.mark.asyncio
async def test_path_in_nested_metadata_stringified(
    parquet_db: ParquetTranscriptsDB,
) -> None:
    """pathlib.Path inside dict/list metadata round-trips as a path string.

    Regression: ``_transcript_to_row`` used bare ``json.dumps(value)`` for
    dict/list metadata values, which raises on a nested Path.
    """
    transcript = create_sample_transcript(
        id="path-meta-1",
        metadata={
            "config": {
                "eval_file_path": Path("/home/foo/eval.yaml"),
                "nested": {"inner_path": Path("/home/foo/inner.yaml")},
            },
            "paths": [Path("/home/foo/a.yaml"), Path("/home/foo/b.yaml")],
        },
    )

    await parquet_db.insert([transcript])

    results = [
        info
        async for info in parquet_db.select(
            Query(where=[c.transcript_id == "path-meta-1"])
        )
    ]
    assert len(results) == 1
    metadata = results[0].metadata
    assert metadata["config"] == {
        "eval_file_path": "/home/foo/eval.yaml",
        "nested": {"inner_path": "/home/foo/inner.yaml"},
    }
    assert metadata["paths"] == ["/home/foo/a.yaml", "/home/foo/b.yaml"]


@pytest.mark.asyncio
async def test_reserved_column_validation(parquet_db: ParquetTranscriptsDB) -> None:
    """Test that reserved column names in metadata raise error."""
    from inspect_scout._transcript.database.parquet.transcripts import (
        _validate_metadata_keys,
    )

    # Should raise error for reserved keys (actual Parquet columns)
    with pytest.raises(ValueError, match="reserved"):
        _validate_metadata_keys({"transcript_id": "bad"})

    with pytest.raises(ValueError, match="reserved"):
        _validate_metadata_keys({"source_id": "bad"})

    with pytest.raises(ValueError, match="reserved"):
        _validate_metadata_keys({"messages": "bad"})

    with pytest.raises(ValueError, match="reserved"):
        _validate_metadata_keys({"events": "bad"})

    # Should be fine for non-reserved keys
    _validate_metadata_keys({"foo": "gpt-4", "bar": "math"})  # No error
    _validate_metadata_keys({"content": "custom"})  # "content" is no longer reserved


@pytest.mark.asyncio
async def test_schema_evolution(
    parquet_db: ParquetTranscriptsDB, test_location: Path
) -> None:
    """Test that different metadata fields across batches work correctly."""
    # First batch: category, difficulty metadata
    batch1 = [
        create_sample_transcript(
            id=f"batch1-{i}",
            metadata={"category": "science", "difficulty": "hard"},
        )
        for i in range(5)
    ]
    await parquet_db.insert(batch1)

    # Second batch: category, temperature (different fields!)
    batch2 = [
        create_sample_transcript(
            id=f"batch2-{i}",
            metadata={"category": "math", "temperature": 0.7},
        )
        for i in range(5)
    ]
    await parquet_db.insert(batch2)

    # Query should work across both schemas (files may be compacted)
    all_results = [info async for info in parquet_db.select(Query())]
    assert len(all_results) == 10

    # First batch has NULL temperature
    batch1_results = [
        info async for info in parquet_db.select(Query(where=[c.category == "science"]))
    ]
    assert len(batch1_results) == 5
    for info in batch1_results:
        assert info.metadata.get("temperature") is None
        assert info.metadata.get("difficulty") == "hard"

    # Second batch has NULL difficulty
    batch2_results = [
        info async for info in parquet_db.select(Query(where=[c.category == "math"]))
    ]
    assert len(batch2_results) == 5
    for info in batch2_results:
        assert info.metadata.get("difficulty") is None
        assert info.metadata.get("temperature") == 0.7


@pytest.mark.asyncio
async def test_partitioning_file_and_row_group_levels(test_location: Path) -> None:
    """Test that transcripts are partitioned correctly at both file and row group levels."""
    import pyarrow.parquet as pq

    # Create database with specific size targets for predictable partitioning
    # Use very small sizes to ensure multiple files and row groups
    # (sizes account for compression-aware estimation in ParquetTranscriptsDB)
    target_file_size_mb = 0.002  # 2KB per file
    row_group_size = 5  # 5 rows per row group
    parquet_db = ParquetTranscriptsDB(
        str(test_location),
        target_file_size_mb=target_file_size_mb,
        row_group_size=row_group_size,
    )
    await parquet_db.connect()

    try:
        # Create 100 transcripts with substantial content to trigger partitioning
        transcripts = []
        for i in range(100):
            # Create messages with enough content to make transcripts ~2-3KB each
            messages: list[ChatMessage] = [
                ChatMessageUser(content=f"Question {i}: " + "x" * 1000),
                ChatMessageUser(content=f"Follow-up {i}: " + "y" * 500),
            ]
            transcripts.append(
                create_sample_transcript(
                    id=f"sample-{i:03d}",
                    source_id=f"eval-{i // 10:02d}",
                    source_uri=f"test://log-{i:03d}.json",
                    model="gpt-4",
                    metadata={
                        "index": i,
                        "description": "z" * 200,  # Add more bulk to metadata
                    },
                    messages=messages,
                )
            )

        await parquet_db.insert(transcripts)

        # Verify file-level partitioning
        parquet_files = sorted(test_location.glob(PARQUET_TRANSCRIPTS_GLOB))
        assert len(parquet_files) >= 3, (
            f"Expected at least 3 files with {target_file_size_mb}MB target, "
            f"got {len(parquet_files)}"
        )

        # Verify row group level partitioning by inspecting Parquet metadata
        total_row_groups = 0
        for parquet_file in parquet_files:
            metadata = pq.read_metadata(parquet_file)
            num_row_groups = metadata.num_row_groups

            # Each file should have multiple row groups given our small row_group_size
            assert num_row_groups >= 1, f"File {parquet_file.name} has no row groups"
            total_row_groups += num_row_groups

            # Verify row group row counts match configured size
            for rg_idx in range(num_row_groups):
                rg = metadata.row_group(rg_idx)
                rg_num_rows = rg.num_rows

                # Row groups should have at most row_group_size rows
                # Last row group in file may be smaller
                assert rg_num_rows <= row_group_size, (
                    f"Row group {rg_idx} in {parquet_file.name} has {rg_num_rows} rows, "
                    f"expected at most {row_group_size}"
                )

        # Should have multiple row groups across all files
        assert total_row_groups >= len(parquet_files), (
            f"Expected at least {len(parquet_files)} row groups total, "
            f"got {total_row_groups}"
        )

        # Verify data integrity - all transcripts should be queryable
        transcript_ids = await parquet_db.transcript_ids(Query())
        assert len(transcript_ids) == 100, (
            f"Expected 100 transcripts, got {len(transcript_ids)}"
        )

    finally:
        await parquet_db.disconnect()


@pytest.mark.asyncio
async def test_indexed_database_isolation(test_location: Path) -> None:
    """Test that indexed databases are isolated - each database only sees its own index.

    When multiple databases exist in a directory hierarchy, each with its own index,
    opening a database from a specific location only sees that database's transcripts.
    """
    # Create subdirectories for separate databases
    subdir1 = test_location / "batch1"
    subdir2 = test_location / "batch2" / "nested"
    subdir1.mkdir(parents=True)
    subdir2.mkdir(parents=True)

    # Create database and insert transcripts to root
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()
    root_transcripts = [
        create_sample_transcript(
            id=f"root-{i}", source_id="root-eval", metadata={"location": "root"}
        )
        for i in range(3)
    ]
    await db.insert(root_transcripts)
    await db.disconnect()

    # Create separate database in subdir1
    db1 = ParquetTranscriptsDB(str(subdir1))
    await db1.connect()
    subdir1_transcripts = [
        create_sample_transcript(
            id=f"sub1-{i}", source_id="sub1-eval", metadata={"location": "subdir1"}
        )
        for i in range(3)
    ]
    await db1.insert(subdir1_transcripts)
    await db1.disconnect()

    # Create separate database in subdir2
    db2 = ParquetTranscriptsDB(str(subdir2))
    await db2.connect()
    subdir2_transcripts = [
        create_sample_transcript(
            id=f"sub2-{i}", source_id="sub2-eval", metadata={"location": "subdir2"}
        )
        for i in range(3)
    ]
    await db2.insert(subdir2_transcripts)
    await db2.disconnect()

    # Open from root - should only see root's 3 transcripts (uses root's index)
    db_root = ParquetTranscriptsDB(str(test_location))
    await db_root.connect()
    root_ids = await db_root.transcript_ids(Query())
    assert len(root_ids) == 3
    root_results = [info async for info in db_root.select(Query())]
    assert all(info.metadata.get("location") == "root" for info in root_results)
    await db_root.disconnect()

    # Open from subdir1 - should only see subdir1's 3 transcripts
    db_sub1 = ParquetTranscriptsDB(str(subdir1))
    await db_sub1.connect()
    sub1_ids = await db_sub1.transcript_ids(Query())
    assert len(sub1_ids) == 3
    sub1_results = [info async for info in db_sub1.select(Query())]
    assert all(info.metadata.get("location") == "subdir1" for info in sub1_results)
    await db_sub1.disconnect()

    # Open from subdir2 - should only see subdir2's 3 transcripts
    db_sub2 = ParquetTranscriptsDB(str(subdir2))
    await db_sub2.connect()
    sub2_ids = await db_sub2.transcript_ids(Query())
    assert len(sub2_ids) == 3
    sub2_results = [info async for info in db_sub2.select(Query())]
    assert all(info.metadata.get("location") == "subdir2" for info in sub2_results)
    await db_sub2.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["file:///", "file:/", "~/"])
async def test_file_uri_discovery(
    test_location: Path,
    monkeypatch: pytest.MonkeyPatch,
    form: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Parquet files are discovered and read when the location is a URI or ~ path."""
    monkeypatch.setenv("HOME", str(test_location.parent))
    # A literal "~" directory left in the working tree can mask a failed lookup.
    monkeypatch.chdir(test_location.parent)
    # Create and populate database using regular path
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()
    transcripts = [
        create_sample_transcript(id=f"uri-{i}", metadata={"index": i}) for i in range(3)
    ]
    await db.insert(transcripts)
    await db.disconnect()

    location = {
        "file:///": test_location.as_uri(),
        "file:/": f"file:{test_location}",
        "~/": f"~/{test_location.name}",
    }[form]
    db_uri = ParquetTranscriptsDB(location, read_only=True)
    await db_uri.connect()

    try:
        assert not (test_location.parent / "~").exists()
        assert "Index is stale" not in caplog.text
        # Should discover and read all transcripts
        transcript_ids = await db_uri.transcript_ids(Query())
        assert len(transcript_ids) == 3
        [info, *_] = [item async for item in db_uri.select(Query(limit=1))]
        transcript = await db_uri.read(
            info,
            TranscriptContent(messages="all", events="all"),
        )
        assert transcript.messages
        content = await db_uri.read_messages_events(info)
        async with content.data as data:
            assert b"".join([chunk async for chunk in data])
    finally:
        await db_uri.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("arrow", [False, True])
@pytest.mark.parametrize("read_only", [False, True])
async def test_session_id_with_double_colon(
    test_location: Path, arrow: bool, read_only: bool
) -> None:
    """A session id containing "::" is part of the file name, not a protocol."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()
    await db.insert(
        create_record_batch_reader(["t1"])
        if arrow
        else [create_sample_transcript(id="t1")],
        session_id="batch::draft::v2",
    )
    await db.disconnect()

    reopened = ParquetTranscriptsDB(str(test_location), read_only=read_only)
    await reopened.connect()
    try:
        [info] = [item async for item in reopened.select(Query())]
        await reopened.read(info, TranscriptContent(messages="all", events="all"))
        content = await reopened.read_messages_events(info)
        async with content.data as data:
            assert b"".join([chunk async for chunk in data])
    finally:
        await reopened.disconnect()


# RecordBatchReader Tests
def create_record_batch_reader(
    transcript_ids: list[str],
    include_source_fields: bool = True,
    include_content_fields: bool = True,
    metadata: dict[str, list[Any]] | None = None,
) -> pa.RecordBatchReader:
    """Create a RecordBatchReader for testing.

    Args:
        transcript_ids: List of transcript IDs.
        include_source_fields: Include source_type, source_id, source_uri.
        include_content_fields: Include messages and events columns.
        metadata: Additional metadata columns as {name: [values]}.

    Returns:
        PyArrow RecordBatchReader.
    """
    data: dict[str, list[Any] | pa.Array[Any]] = {"transcript_id": transcript_ids}

    if include_source_fields:
        data["source_type"] = ["test"] * len(transcript_ids)
        data["source_id"] = [f"source-{i}" for i in range(len(transcript_ids))]
        data["source_uri"] = [f"test://uri/{i}" for i in range(len(transcript_ids))]

    if include_content_fields:
        data["messages"] = ["[]"] * len(transcript_ids)
        data["events"] = ["[]"] * len(transcript_ids)

    if metadata:
        data.update(metadata)

    table = pa.table(data)
    return table.to_reader()


@pytest.mark.asyncio
async def test_insert_record_batch_reader_all_columns(test_location: Path) -> None:
    """Test inserting via RecordBatchReader with all columns."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Create RecordBatchReader with all columns
        reader = create_record_batch_reader(
            transcript_ids=["rb-001", "rb-002", "rb-003"],
            include_source_fields=True,
            include_content_fields=True,
            metadata={"model": ["gpt-4", "gpt-4", "gpt-4"]},
        )

        # Insert
        await db.insert(reader)

        # Verify count
        transcript_ids = await db.transcript_ids(Query())
        assert len(transcript_ids) == 3

        # Verify data is queryable
        results = [info async for info in db.select(Query())]
        assert len(results) == 3

        # Verify fields are populated
        info = results[0]
        assert info.transcript_id.startswith("rb-")
        assert info.source_type == "test"
        assert info.source_id is not None
        assert info.source_uri is not None
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_insert_record_batch_reader_minimal_schema(test_location: Path) -> None:
    """Test inserting via RecordBatchReader with only transcript_id."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Create RecordBatchReader with minimal schema
        reader = create_record_batch_reader(
            transcript_ids=["min-001", "min-002"],
            include_source_fields=False,
            include_content_fields=False,
        )

        # Insert
        await db.insert(reader)

        # Verify select() returns None for optional fields
        results = [info async for info in db.select(Query())]
        assert len(results) == 2

        info = results[0]
        assert info.transcript_id.startswith("min-")
        assert info.source_type is None
        assert info.source_id is None
        assert info.source_uri is None
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_insert_record_batch_reader_duplicate_filtering(
    test_location: Path,
) -> None:
    """Test that duplicate transcript_ids are filtered during RecordBatchReader insert."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # First insert some transcripts
        transcripts = [
            create_sample_transcript(id="dup-001"),
            create_sample_transcript(id="dup-002"),
        ]
        await db.insert(transcripts)

        # Create RecordBatchReader with mix of new and duplicate IDs
        reader = create_record_batch_reader(
            transcript_ids=["dup-001", "dup-002", "dup-003", "dup-004"],
            include_source_fields=True,
            include_content_fields=True,
        )

        # Insert - duplicates should be filtered
        await db.insert(reader)

    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_insert_record_batch_reader_batch_size_splitting(
    test_location: Path,
) -> None:
    """Test that large RecordBatchReader data is split into multiple files."""
    # Use very small target file size to force splitting
    db = ParquetTranscriptsDB(str(test_location), target_file_size_mb=0.001)
    await db.connect()

    try:
        # Create many transcripts with content to exceed file size
        transcript_ids = [f"split-{i:04d}" for i in range(100)]
        messages = ['[{"role": "user", "content": "' + "x" * 1000 + '"}]'] * 100
        events = ["[]"] * 100

        table = pa.table(
            {
                "transcript_id": transcript_ids,
                "source_type": ["test"] * 100,
                "source_id": [f"src-{i}" for i in range(100)],
                "source_uri": [f"uri-{i}" for i in range(100)],
                "messages": messages,
                "events": events,
            }
        )
        # Use small chunk size to create multiple batches for realistic testing
        batches = table.to_batches(max_chunksize=10)
        reader = pa.RecordBatchReader.from_batches(table.schema, batches)

        # Insert
        await db.insert(reader)

        # Verify multiple files were created
        parquet_files = list(test_location.glob(PARQUET_TRANSCRIPTS_GLOB))
        assert len(parquet_files) > 1

        # Verify all data is queryable
        assert len(await db.transcript_ids(Query())) == 100
    finally:
        await db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("other_type", [pa.null(), pa.string()], ids=["null", "string"])
async def test_commit_compacts_struct_column_stored_as_another_type(
    test_location: Path, other_type: pa.DataType
) -> None:
    """A column stored as struct and as null or string compacts on commit()."""
    async with transcripts_db(str(test_location)) as db:
        for i, extra in enumerate(
            [pa.array([{"a": 7}]), pa.array([None], type=other_type)]
        ):
            table = pa.table({"transcript_id": [f"t{i}"], "extra": extra})
            await db.insert(table.to_reader(), commit=False)
        await db.commit()

    index_dir = test_location / INDEX_DIR
    assert len(list(index_dir.glob("_manifest_*.idx"))) == 1
    assert not list(index_dir.glob("index_*.idx"))

    async with transcripts_db(str(test_location)) as db:
        assert await db.count() == 2
        extras = {
            info.transcript_id: info.metadata.get("extra") async for info in db.select()
        }
    assert extras == {"t0": {"a": 7}, "t1": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_id, same_second",
    [("3aTbcdefghij", False), ("s", True)],
    ids=["session-id-shaped-like-a-timestamp", "compacted-in-the-second-it-wrote"],
)
async def test_compacted_session_stays_readable(
    test_location: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    same_second: bool,
) -> None:
    """Transcripts stay readable after their session's files are compacted."""
    if same_second:
        # One timestamp for every data file; the compacted file's suffix sorts first.
        suffixes = iter(["ffffffff", "eeeeeeee", "00000000"])

        def same_second_name(
            self: ParquetTranscriptsDB, session_id: str | None = None
        ) -> str:
            session = f"{session_id}_" if session_id else ""
            return f"transcripts_{session}20250101T100000_{next(suffixes)}.parquet"

        monkeypatch.setattr(
            ParquetTranscriptsDB, "_generate_parquet_filename", same_second_name
        )

    async with transcripts_db(str(test_location)) as db:
        for i in range(2):
            await db.insert(
                [create_sample_transcript(id=f"t{i}")],
                session_id=session_id,
                commit=False,
            )
        await db.commit(session_id)
    assert len(list(test_location.glob("*.parquet"))) == 1

    async with transcripts_db(str(test_location)) as db:
        infos = [info async for info in db.select()]
        assert sorted(info.transcript_id for info in infos) == ["t0", "t1"]
        for info in infos:
            transcript = await db.read(info, TranscriptContent(messages="all"))
            assert transcript.messages


# Schema Validation Tests
@pytest.mark.asyncio
async def test_insert_record_batch_reader_missing_transcript_id(
    test_location: Path,
) -> None:
    """Test that missing transcript_id raises ValueError."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Create table without transcript_id
        table = pa.table({"source_type": ["test", "test"]})
        reader = table.to_reader()

        # Verify ValueError is raised
        with pytest.raises(ValueError, match="transcript_id"):
            await db.insert(reader)
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_insert_record_batch_reader_invalid_transcript_id_type(
    test_location: Path,
) -> None:
    """Test that non-string transcript_id raises ValueError."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Create table with int64 transcript_id
        table = pa.table({"transcript_id": [1, 2, 3]})
        reader = table.to_reader()

        # Verify ValueError is raised
        with pytest.raises(ValueError, match="string type"):
            await db.insert(reader)
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_insert_record_batch_reader_invalid_optional_column_type(
    test_location: Path,
) -> None:
    """Test that non-string optional columns raise ValueError."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Create table with int64 source_type
        table = pa.table({"transcript_id": ["t1", "t2"], "source_type": [1, 2]})
        reader = table.to_reader()

        # Verify ValueError is raised
        with pytest.raises(ValueError, match="string type"):
            await db.insert(reader)
    finally:
        await db.disconnect()


# Select with Missing Columns Tests
@pytest.mark.asyncio
async def test_select_missing_optional_columns(test_location: Path) -> None:
    """Test that select() returns None for missing optional columns."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Insert via RecordBatchReader with minimal schema
        reader = create_record_batch_reader(
            transcript_ids=["sel-001", "sel-002"],
            include_source_fields=False,
            include_content_fields=False,
        )
        await db.insert(reader)

        # Verify select() returns TranscriptInfo with None for optional fields
        results = [info async for info in db.select(Query())]
        assert len(results) == 2

        for info in results:
            assert info.transcript_id.startswith("sel-")
            assert info.source_type is None
            assert info.source_id is None
            assert info.source_uri is None
    finally:
        await db.disconnect()


# Read with Missing Content Columns Tests
@pytest.mark.asyncio
async def test_read_missing_messages_column(test_location: Path) -> None:
    """Test that read() handles missing messages column gracefully."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Insert via RecordBatchReader without messages column (but with events)
        table = pa.table(
            {
                "transcript_id": ["rm-001", "rm-002"],
                "source_type": ["test", "test"],
                "source_id": ["src-1", "src-2"],
                "source_uri": ["uri-1", "uri-2"],
                "events": ["[]", "[]"],
            }
        )
        reader = table.to_reader()
        await db.insert(reader)

        # Get transcript info
        results = [info async for info in db.select(Query())]
        assert len(results) == 2

        # Read with messages requested - should return empty
        content = TranscriptContent(messages="all", events=None)
        transcript = await db.read(results[0], content)
        assert transcript.messages == []
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_read_missing_events_column(test_location: Path) -> None:
    """Test that read() handles missing events column gracefully."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Insert via RecordBatchReader without events column (but with messages)
        table = pa.table(
            {
                "transcript_id": ["re-001", "re-002"],
                "source_type": ["test", "test"],
                "source_id": ["src-1", "src-2"],
                "source_uri": ["uri-1", "uri-2"],
                "messages": ["[]", "[]"],
            }
        )
        reader = table.to_reader()
        await db.insert(reader)

        # Get transcript info
        results = [info async for info in db.select(Query())]
        assert len(results) == 2

        # Read with events requested - should return empty
        content = TranscriptContent(messages=None, events="all")
        transcript = await db.read(results[0], content)
        assert transcript.events == []
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_read_missing_both_content_columns(test_location: Path) -> None:
    """Test that read() handles missing messages and events columns."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Insert via RecordBatchReader with only transcript_id
        reader = create_record_batch_reader(
            transcript_ids=["rb-001", "rb-002"],
            include_source_fields=False,
            include_content_fields=False,
        )
        await db.insert(reader)

        # Get transcript info
        results = [info async for info in db.select(Query())]
        assert len(results) == 2

        # Read with both messages and events requested - should return empty
        content = TranscriptContent(messages="all", events="all")
        transcript = await db.read(results[0], content)
        assert transcript.messages == []
        assert transcript.events == []
    finally:
        await db.disconnect()


# File Columns Cache Tests
@pytest.mark.asyncio
async def test_file_columns_cache_populated(test_location: Path) -> None:
    """Test that _file_columns_cache is populated after read() with missing columns."""
    import pyarrow.parquet as pq

    # Write a parquet file directly (simulating external data lake without messages)
    table = pa.table(
        {
            "transcript_id": ["cache-001", "cache-002"],
            "source_type": ["test", "test"],
            "source_id": ["src-1", "src-2"],
            "source_uri": ["uri-1", "uri-2"],
            "events": ["[]", "[]"],
        }
    )
    parquet_path = test_location / "transcripts_external_001.parquet"
    pq.write_table(table, str(parquet_path))

    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Cache should be empty initially
        assert len(db._file_columns_cache) == 0

        # Get transcript info
        results = [info async for info in db.select(Query())]
        assert len(results) == 2

        # Read a transcript (triggers cache population on BinderException)
        content = TranscriptContent(messages="all", events="all")
        await db.read(results[0], content)

        # Verify _file_columns_cache is now populated
        assert len(db._file_columns_cache) == 1

        # Verify the cached columns include expected columns
        cached_columns = list(db._file_columns_cache.values())[0]
        assert "transcript_id" in cached_columns
        assert "events" in cached_columns
        assert "messages" not in cached_columns  # This was missing
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_file_columns_cache_reused(test_location: Path) -> None:
    """Test that cached column info is reused on subsequent reads."""
    import pyarrow.parquet as pq

    # Write a parquet file directly (simulating external data lake without messages)
    table = pa.table(
        {
            "transcript_id": ["reuse-001", "reuse-002", "reuse-003"],
            "source_type": ["test", "test", "test"],
            "source_id": ["src-1", "src-2", "src-3"],
            "source_uri": ["uri-1", "uri-2", "uri-3"],
            "events": ["[]", "[]", "[]"],
        }
    )
    parquet_path = test_location / "transcripts_external_002.parquet"
    pq.write_table(table, str(parquet_path))

    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Get transcript info
        results = [info async for info in db.select(Query())]
        assert len(results) == 3

        # Read first transcript (populates cache)
        content = TranscriptContent(messages="all", events="all")
        await db.read(results[0], content)

        # Verify cache has one entry
        assert len(db._file_columns_cache) == 1

        # Read second and third transcripts from same file
        await db.read(results[1], content)
        await db.read(results[2], content)

        # Cache should still have just one entry (reused, not re-populated)
        assert len(db._file_columns_cache) == 1
    finally:
        await db.disconnect()


# Schema Inference Fallback Tests
@pytest.mark.asyncio
async def test_exclude_clause_fallback_mixed_schemas(test_location: Path) -> None:
    """Test fallback when first file has different content columns than others.

    The schema inference optimization reads schema from the first file only.
    If that schema differs from other files (e.g., first file lacks messages/events
    but later files have them), the fallback should scan all file schemas.
    """
    import pyarrow.parquet as pq

    # First file: NO messages/events columns (sorted first alphabetically)
    table1 = pa.table(
        {
            "transcript_id": ["a-001", "a-002"],
            "source_type": ["test", "test"],
            "custom_field": ["val1", "val2"],
        }
    )
    pq.write_table(table1, str(test_location / "transcripts_aaa_first.parquet"))

    # Second file: HAS messages/events columns (sorted second alphabetically)
    table2 = pa.table(
        {
            "transcript_id": ["b-001", "b-002"],
            "source_type": ["test", "test"],
            "messages": ['[{"role": "user", "content": "hello"}]', "[]"],
            "events": ["[]", "[]"],
        }
    )
    pq.write_table(table2, str(test_location / "transcripts_bbb_second.parquet"))

    # Connect - should handle mixed schemas via fallback
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Should be able to query all transcripts
        results = [info async for info in db.select(Query())]
        assert len(results) == 4

        # Verify we got transcripts from both files
        ids = {r.transcript_id for r in results}
        assert "a-001" in ids
        assert "b-001" in ids

        # Read from second file should return messages
        b_info = next(r for r in results if r.transcript_id == "b-001")
        content = TranscriptContent(messages="all", events=None)
        transcript = await db.read(b_info, content)
        assert len(transcript.messages) == 1
        assert transcript.messages[0].content == "hello"
    finally:
        await db.disconnect()


# Snapshot Tests
@pytest.mark.asyncio
async def test_snapshot_returns_transcript_ids(test_location: Path) -> None:
    """Test that snapshot() returns correct ScanTranscripts with transcript IDs."""
    from inspect_scout._util.constants import TRANSCRIPT_SOURCE_DATABASE

    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Insert test transcripts
        transcripts = [
            create_sample_transcript(id=f"snap-{i:03d}", metadata={"index": i})
            for i in range(5)
        ]
        await db.insert(transcripts)

        # Create reader and get snapshot
        reader = TranscriptsViewReader(db, str(test_location), None)
        scan_transcripts = await reader.snapshot()

        # Verify ScanTranscripts structure
        assert scan_transcripts.type == TRANSCRIPT_SOURCE_DATABASE
        assert scan_transcripts.location == str(test_location)

        assert len(scan_transcripts.transcript_ids) == 5
        assert set(scan_transcripts.transcript_ids.keys()) == {
            f"snap-{i:03d}" for i in range(5)
        }

    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_snapshot_empty_database(test_location: Path) -> None:
    """Test that snapshot() works correctly with empty database."""
    from inspect_scout._util.constants import TRANSCRIPT_SOURCE_DATABASE

    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        reader = TranscriptsViewReader(db, str(test_location), None)
        scan_transcripts = await reader.snapshot()

        # Verify empty results
        assert scan_transcripts.type == TRANSCRIPT_SOURCE_DATABASE
        assert len(scan_transcripts.transcript_ids) == 0
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_snapshot_legacy_format_restoration(test_location: Path) -> None:
    """Test that legacy snapshot format (with CSV data) is correctly restored."""
    from inspect_scout._scanspec import ScanTranscripts
    from inspect_scout._transcript.database.factory import transcripts_from_db_snapshot
    from inspect_scout._util.constants import TRANSCRIPT_SOURCE_DATABASE

    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Insert test transcripts
        transcripts = [
            create_sample_transcript(id=f"legacy-{i:03d}", metadata={"index": i})
            for i in range(3)
        ]
        await db.insert(transcripts)

        # Create a legacy-format snapshot (simulating old saved snapshot)
        legacy_snapshot = ScanTranscripts(
            type=TRANSCRIPT_SOURCE_DATABASE,
            location=str(test_location),
            count=3,
            fields=[{"name": "transcript_id", "type": "string"}],
            data="transcript_id\nlegacy-000\nlegacy-001\nlegacy-002\n",
        )

        # Restore transcripts from legacy snapshot
        restored = transcripts_from_db_snapshot(legacy_snapshot)

        # Verify restoration works - should get exactly those 3 transcripts
        async with restored.reader() as reader:
            restored_ids = [info.transcript_id async for info in reader.index()]

        assert set(restored_ids) == {"legacy-000", "legacy-001", "legacy-002"}
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_snapshot_based_index_creation(test_location: Path) -> None:
    """Test that snapshot can be used to create index without parquet crawl."""
    from inspect_scout._scanspec import ScanTranscripts
    from inspect_scout._util.constants import TRANSCRIPT_SOURCE_DATABASE

    # First, create a database with some transcripts
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        transcripts = [
            create_sample_transcript(id=f"snap-{i:03d}", metadata={"index": i})
            for i in range(3)
        ]
        await db.insert(transcripts)

        # Get transcript_ids with filenames
        transcript_ids = await db.transcript_ids(Query())
        assert len(transcript_ids) == 3

        # All should have filenames
        for filename in transcript_ids.values():
            assert filename is not None
            assert filename.endswith(".parquet")
    finally:
        await db.disconnect()

    # Now create a new DB instance with the snapshot - this should use the fast path
    snapshot = ScanTranscripts(
        type=TRANSCRIPT_SOURCE_DATABASE,
        location=str(test_location),
        transcript_ids=transcript_ids,
    )

    db2 = ParquetTranscriptsDB(str(test_location), snapshot=snapshot)
    await db2.connect()

    try:
        # Should be able to read transcripts using snapshot-based index
        for tid in transcript_ids:
            info = TranscriptInfo(
                transcript_id=tid,
                source_type="test",
                source_id="source-001",
                source_uri="test://uri",
                metadata={},
            )
            content = TranscriptContent(messages="all", events=None)
            transcript = await db2.read(info, content)
            assert transcript.transcript_id == tid
            assert len(transcript.messages) > 0
    finally:
        await db2.disconnect()


@pytest.mark.asyncio
async def test_exclude_clause_first_file_has_content(test_location: Path) -> None:
    """Test that exclude clause works when first file HAS content columns.

    This is the fast path - schema from first file matches all files.
    """
    import pyarrow.parquet as pq

    # First file: HAS messages/events (sorted first)
    table1 = pa.table(
        {
            "transcript_id": ["a-001"],
            "source_type": ["test"],
            "messages": ['[{"role": "user", "content": "first"}]'],
            "events": ["[]"],
        }
    )
    pq.write_table(table1, str(test_location / "transcripts_aaa.parquet"))

    # Second file: also HAS messages/events (sorted second)
    table2 = pa.table(
        {
            "transcript_id": ["b-001"],
            "source_type": ["test"],
            "messages": ['[{"role": "user", "content": "second"}]'],
            "events": ["[]"],
        }
    )
    pq.write_table(table2, str(test_location / "transcripts_bbb.parquet"))

    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()

    try:
        # Both transcripts should be queryable
        results = [info async for info in db.select(Query())]
        assert len(results) == 2

        # Messages should NOT appear in metadata (excluded from VIEW)
        for info in results:
            assert "messages" not in info.metadata
            assert "events" not in info.metadata

        # But reading content should work
        content = TranscriptContent(messages="all", events=None)
        for info in results:
            transcript = await db.read(info, content)
            assert len(transcript.messages) == 1
    finally:
        await db.disconnect()


# --- Pool dedup tests ---


def _make_model_event(
    input: list[ChatMessage],
    output_content: str = "response",
    call_messages: JsonValue | None = None,
) -> Event:
    """Create a ModelEvent with the given input messages and optional raw call."""
    from datetime import datetime

    from inspect_ai.event import ModelEvent
    from inspect_ai.model import ChatMessageAssistant, ModelOutput
    from inspect_ai.model._generate_config import GenerateConfig
    from inspect_ai.model._model_call import ModelCall
    from inspect_ai.model._model_output import ChatCompletionChoice

    call = (
        ModelCall(
            request={"messages": call_messages, "model": "test-model"},
            response={"choices": []},
        )
        if call_messages is not None
        else None
    )

    return ModelEvent(
        event="model",
        timestamp=datetime(2024, 1, 1),
        model="test-model",
        input=input,
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(
            model="test-model",
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(content=output_content),
                    stop_reason="stop",
                )
            ],
        ),
        call=call,
    )


def _transcript_with_repeated_inputs() -> Transcript:
    """Create transcript with multi-turn ModelEvents sharing input/call prefixes."""
    msg_a = ChatMessageUser(content="Hello")
    msg_b = ChatMessageUser(content="Follow-up")
    msg_c = ChatMessageUser(content="Third turn")

    raw_a: dict[str, JsonValue] = {"role": "user", "content": "Hello"}
    raw_b: dict[str, JsonValue] = {"role": "user", "content": "Follow-up"}
    raw_c: dict[str, JsonValue] = {"role": "user", "content": "Third turn"}

    # Each successive event carries the full conversation history
    events: list[Event] = [
        _make_model_event([msg_a], "resp1", [raw_a]),
        _make_model_event([msg_a, msg_b], "resp2", [raw_a, raw_b]),
        _make_model_event([msg_a, msg_b, msg_c], "resp3", [raw_a, raw_b, raw_c]),
    ]
    return create_sample_transcript(id="pool-test", events=events)


@pytest.mark.asyncio
async def test_pool_dedup_read_roundtrip(test_location: Path) -> None:
    """Insert with pool_dedup → read() → inputs and calls fully resolved."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()
    try:
        await db.insert([_transcript_with_repeated_inputs()])

        infos = [info async for info in db.select(Query(limit=1))]
        assert len(infos) == 1

        content = TranscriptContent(messages="all", events="all")
        transcript = await db.read(infos[0], content)

        from inspect_ai.event import ModelEvent

        model_events = [e for e in transcript.events if isinstance(e, ModelEvent)]
        assert len(model_events) == 3

        # Message pool resolved: 1, 2, 3 messages per event
        assert len(model_events[0].input) == 1
        assert len(model_events[1].input) == 2
        assert len(model_events[2].input) == 3
        for me in model_events:
            assert me.input_refs is None

        # Verify message content
        assert model_events[0].input[0].content == "Hello"
        assert model_events[2].input[1].content == "Follow-up"
        assert model_events[2].input[2].content == "Third turn"

        # Call pool resolved: request["messages"] restored
        for i, me in enumerate(model_events):
            assert me.call is not None
            assert me.call.call_refs is None
            call_msgs = me.call.request["messages"]
            assert isinstance(call_msgs, list)
            assert len(call_msgs) == i + 1
        last_call = model_events[2].call
        assert last_call is not None
        last_msgs = last_call.request["messages"]
        assert isinstance(last_msgs, list)
        assert isinstance(last_msgs[0], dict)
        assert last_msgs[0]["content"] == "Hello"
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_pool_dedup_read_content_equality(test_location: Path) -> None:
    """Pool-dedup round-trip produces identical event content as non-dedup round-trip."""
    original = _transcript_with_repeated_inputs()

    # Insert without pools
    no_pool_dir = test_location / "no_pool"
    no_pool_dir.mkdir()
    db_no_pool = ParquetTranscriptsDB(str(no_pool_dir), pool_dedup=False)
    await db_no_pool.connect()
    try:
        await db_no_pool.insert([original])
        infos = [info async for info in db_no_pool.select(Query(limit=1))]
        content = TranscriptContent(messages="all", events="all")
        transcript_no_pool = await db_no_pool.read(infos[0], content)
    finally:
        await db_no_pool.disconnect()

    # Insert with pools
    pool_dir = test_location / "pool"
    pool_dir.mkdir()
    db_pool = ParquetTranscriptsDB(str(pool_dir))
    await db_pool.connect()
    try:
        await db_pool.insert([original])
        infos = [info async for info in db_pool.select(Query(limit=1))]
        transcript_pool = await db_pool.read(infos[0], content)
    finally:
        await db_pool.disconnect()

    from inspect_ai.event import ModelEvent

    events_no_pool = [e for e in transcript_no_pool.events if isinstance(e, ModelEvent)]
    events_pool = [e for e in transcript_pool.events if isinstance(e, ModelEvent)]

    for e_np, e_p in zip(events_no_pool, events_pool, strict=True):
        # Message inputs match
        assert len(e_np.input) == len(e_p.input)
        for m_np, m_p in zip(e_np.input, e_p.input, strict=True):
            assert m_np.content == m_p.content
            assert m_np.role == m_p.role
        # Raw call messages match
        assert e_np.call is not None
        assert e_p.call is not None
        assert e_np.call.request["messages"] == e_p.call.request["messages"]


@pytest.mark.asyncio
async def test_pool_dedup_events_json_is_compact(test_location: Path) -> None:
    """Pool-dedup events/events_data columns are stored as compact JSON.

    Regression guard: the serializer must use indent=None so that on-disk
    (and the streamed-to-viewer) representation is not bloated by pretty-print
    whitespace. Indented JSON would contain newlines.
    """
    import pyarrow.parquet as pq

    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()
    try:
        await db.insert([_transcript_with_repeated_inputs()])
    finally:
        await db.disconnect()

    parquet_files = list(test_location.glob(PARQUET_TRANSCRIPTS_GLOB))
    assert len(parquet_files) == 1

    table = pq.read_table(str(parquet_files[0]))
    events_json = table.column("events").to_pylist()[0]
    events_data_json = table.column("events_data").to_pylist()[0]

    # Compact serialization: no pretty-print whitespace (indent=2 adds newlines).
    assert isinstance(events_json, str)
    assert isinstance(events_data_json, str)
    assert "\n" not in events_json
    assert "\n" not in events_data_json

    events = json.loads(events_json)
    events_data = json.loads(events_data_json)

    # Pooling actually populated both columns for this poolable fixture
    # (not just an empty "[]"/"{}" that would still be truthy as a string).
    assert isinstance(events, list) and events
    assert isinstance(events_data, dict) and events_data


# --- Phase 3: read_messages_events() pool resolution tests ---


async def _consume_messages_events(
    result: TranscriptMessagesAndEvents,
) -> dict[str, Any]:
    """Consume streaming TranscriptMessagesAndEvents into parsed JSON dict."""
    import json

    chunks: list[bytes] = []
    async with result.data as stream:
        async for chunk in stream:
            chunks.append(chunk)
    parsed: dict[str, Any] = json.loads(b"".join(chunks))
    return parsed


@pytest.mark.asyncio
async def test_pool_dedup_read_messages_events_streams_condensed(
    test_location: Path,
) -> None:
    """read_messages_events streams condensed events + events_data for client expansion."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()
    try:
        await db.insert([_transcript_with_repeated_inputs()])
        infos = [info async for info in db.select(Query(limit=1))]

        result = await db.read_messages_events(infos[0])
        data = await _consume_messages_events(result)

        # events_data present with pool content
        assert data["events_data"] is not None
        assert len(data["events_data"]["messages"]) > 0
        assert len(data["events_data"]["calls"]) > 0

        model_events = [e for e in data["events"] if e.get("event") == "model"]
        assert len(model_events) == 3

        # Events are condensed — input_refs present, input empty
        for me in model_events:
            assert me.get("input_refs") is not None
            assert me["input"] == []

        # Expanding via pool restores correct content
        from inspect_ai.log import expand_events as expand_events_from_json

        resolved = expand_events_from_json(
            json.dumps(data["events"]), json.dumps(data["events_data"])
        )
        model_resolved = [e for e in resolved if e.event == "model"]
        assert len(model_resolved[0].input) == 1
        assert len(model_resolved[1].input) == 2
        assert len(model_resolved[2].input) == 3
        assert model_resolved[0].input[0].content == "Hello"
        assert model_resolved[2].input[2].content == "Third turn"
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_pool_dedup_read_messages_events_content_equality(
    test_location: Path,
) -> None:
    """Expanding pool-dedup stream matches non-dedup stream content."""
    original = _transcript_with_repeated_inputs()

    # Insert without pools
    no_pool_dir = test_location / "no_pool"
    no_pool_dir.mkdir()
    db_no = ParquetTranscriptsDB(str(no_pool_dir), pool_dedup=False)
    await db_no.connect()
    try:
        await db_no.insert([original])
        infos = [info async for info in db_no.select(Query(limit=1))]
        data_no = await _consume_messages_events(
            await db_no.read_messages_events(infos[0])
        )
    finally:
        await db_no.disconnect()

    # Insert with pools
    pool_dir = test_location / "pool"
    pool_dir.mkdir()
    db_pool = ParquetTranscriptsDB(str(pool_dir))
    await db_pool.connect()
    try:
        await db_pool.insert([original])
        infos = [info async for info in db_pool.select(Query(limit=1))]
        data_pool = await _consume_messages_events(
            await db_pool.read_messages_events(infos[0])
        )
    finally:
        await db_pool.disconnect()

    # Expand the condensed pool stream before comparing
    from inspect_ai.log import expand_events as expand_events_from_json

    resolved = expand_events_from_json(
        json.dumps(data_pool["events"]), json.dumps(data_pool["events_data"])
    )
    events_pool = [
        json.loads(e.model_dump_json()) for e in resolved if e.event == "model"
    ]

    events_no = [e for e in data_no["events"] if e.get("event") == "model"]

    for e_n, e_p in zip(events_no, events_pool, strict=True):
        assert e_n["input"] == e_p["input"]
        assert e_n["call"]["request"]["messages"] == e_p["call"]["request"]["messages"]


# --- Phase 4: content size includes pool columns ---


@pytest.mark.asyncio
async def test_pool_dedup_content_size_includes_pools(
    test_location: Path,
) -> None:
    """Content size from pool-dedup file accounts for pool columns, not just shrunken events."""
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()
    try:
        await db.insert([_transcript_with_repeated_inputs()])
        infos = [info async for info in db.select(Query(limit=1))]
        result = await db.read_messages_events(infos[0])
        size = result.uncompressed_size

        chunks: list[bytes] = []
        async with result.data as stream:
            async for chunk in stream:
                chunks.append(chunk)
        streamed_size = len(b"".join(chunks))
    finally:
        await db.disconnect()

    # Reported size must account for everything streamed — including the
    # events_data pool column, not just the shrunken events. The stream adds
    # a small amount of JSON framing on top of the raw column contents.
    assert size is not None
    assert size <= streamed_size
    assert size >= streamed_size * 0.9, (
        f"Content size {size} omits pool data (streamed {streamed_size} bytes)"
    )


@pytest.mark.asyncio
async def test_stream_external_messages_only(tmp_path: Path) -> None:
    import pyarrow.parquet as pq

    messages = '[{"role":"user","content":"こんにちは"}]'
    pq.write_table(
        pa.table({"transcript_id": ["one"], "messages": [messages]}),
        tmp_path / "external.parquet",
    )
    async with ParquetTranscriptsDB(str(tmp_path), read_only=True) as db:
        [info] = [item async for item in db.select()]
        content = await db.read_messages_events(info)
    assert content.uncompressed_size == len(messages.encode())
    result = await _consume_messages_events(content)
    assert result["messages"] == json.loads(messages)
    assert result["events"] == []


# --- Page reader tests ---


def _require_page_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any content read that the page reader does not serve."""
    page_reader_cells = transcripts_module._page_reader_cells

    @contextlib.contextmanager
    def checked(
        path: str, transcript_id: str, row: int | None, columns: Iterable[str]
    ) -> Iterator[dict[str, Cell | None] | None]:
        with page_reader_cells(path, transcript_id, row, columns) as cells:
            assert cells is not None, f"the page reader did not serve {path}"
            yield cells

    monkeypatch.setattr(transcripts_module, "_page_reader_cells", checked)


def _disable_page_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Send every content read to DuckDB."""

    @contextlib.contextmanager
    def unavailable(
        path: str, transcript_id: str, row: int | None, columns: Iterable[str]
    ) -> Iterator[dict[str, Cell | None] | None]:
        yield None

    monkeypatch.setattr(transcripts_module, "_page_reader_cells", unavailable)


@pytest.mark.asyncio
async def test_page_reader_serves_the_same_content_as_duckdb(
    test_location: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """read(), its size check and the stream do not depend on the read path."""
    from inspect_ai.event import timeline_build

    large = create_sample_transcript(
        id="large",
        messages=[ChatMessageUser(content="héllo→世界😀 " + "x" * 3_000_000)],
    )
    with_pools = _transcript_with_repeated_inputs()
    with_pools.timelines = [timeline_build(with_pools.events)]
    db = ParquetTranscriptsDB(str(test_location))
    await db.connect()
    try:
        # more than one row group, with the large and the pooled one in the first
        await db.insert([large, with_pools, *create_test_transcripts(30)])
        infos = [info async for info in db.select()]

        async def read_everything() -> list[Any]:
            results: list[Any] = []
            for info in infos:
                for content in (
                    TranscriptContent(messages="all", events="all"),
                    TranscriptContent(events="all", timeline="all"),
                    TranscriptContent(),
                ):
                    transcript = await db.read(info, content, max_bytes=10**9)
                    results.append(transcript.model_dump())
                stream = await db.read_messages_events(info)
                async with stream.data as chunks:
                    data = b"".join([chunk async for chunk in chunks])
                results.append((stream.uncompressed_size, data))
            return results

        _require_page_reader(monkeypatch)
        through_page_reader = await read_everything()
        _disable_page_reader(monkeypatch)
        through_duckdb = await read_everything()
    finally:
        await db.disconnect()

    assert len(infos) == 32
    assert through_page_reader == through_duckdb


@pytest.mark.asyncio
async def test_unsupported_file_is_read_through_duckdb_with_one_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import pyarrow.parquet as pq

    monkeypatch.setattr(transcripts_module, "_page_reader_fallback_warned", False)
    messages = '[{"role":"user","content":"hello"}]'
    pq.write_table(
        pa.table({"transcript_id": ["one", "two"], "messages": [messages, messages]}),
        tmp_path / "external.parquet",
        compression="snappy",
    )

    with caplog.at_level(logging.WARNING):
        async with ParquetTranscriptsDB(str(tmp_path), read_only=True) as db:
            infos = [item async for item in db.select()]
            transcripts = [
                await db.read(info, TranscriptContent(messages="all")) for info in infos
            ]

    assert [len(transcript.messages) for transcript in transcripts] == [1, 1]
    warnings = [r.getMessage() for r in caplog.records if "page reader" in r.message]
    assert len(warnings) == 1
    assert "codec SNAPPY" in warnings[0]


@pytest.mark.asyncio
async def test_stream_survives_its_file_being_replaced(tmp_path: Path) -> None:
    """The row is looked up before the view closes, the file read after it."""
    import pyarrow.parquet as pq

    def write(ids: list[str]) -> None:
        messages = [f'[{{"role":"user","content":"{id}"}}]' for id in ids]
        pq.write_table(
            pa.table({"transcript_id": ids, "messages": messages}),
            tmp_path / "external.parquet",
            compression="zstd",
        )

    write(["first", "second"])
    async with ParquetTranscriptsDB(str(tmp_path), read_only=True) as db:
        [info, _] = [item async for item in db.select()]
        content = await db.read_messages_events(info)
    write(["second", "first"])

    result = await _consume_messages_events(content)
    assert result["messages"][0]["content"] == info.transcript_id


@pytest.mark.asyncio
async def test_content_column_in_another_case_is_read(tmp_path: Path) -> None:
    import pyarrow.parquet as pq

    messages = '[{"role":"user","content":"hello"}]'
    pq.write_table(
        pa.table({"transcript_id": ["one"], "Messages": [messages]}),
        tmp_path / "external.parquet",
        compression="zstd",
    )
    async with ParquetTranscriptsDB(str(tmp_path), read_only=True) as db:
        [info] = [item async for item in db.select()]
        transcript = await db.read(info, TranscriptContent(messages="all"))

    assert len(transcript.messages) == 1


@pytest.mark.asyncio
async def test_abandoned_stream_closes_its_file(test_location: Path) -> None:
    async with ParquetTranscriptsDB(str(test_location)) as db:
        await db.insert([create_sample_transcript()])
        [info] = [item async for item in db.select()]
        stream = await db.read_messages_events(info)
        [parquet_file] = test_location.glob(PARQUET_TRANSCRIPTS_GLOB)

        def is_open() -> bool:
            return str(parquet_file) in {f.path for f in psutil.Process().open_files()}

        async with stream.data as chunks:
            await anext(aiter(chunks))
            assert is_open()
        assert not is_open()


@pytest.mark.asyncio
async def test_read_only_store_does_not_read_content_outside_it(
    tmp_path: Path,
) -> None:
    """An index entry that names a file outside a read-only store is refused."""
    store = tmp_path / "store"
    store.mkdir()
    async with ParquetTranscriptsDB(str(store)) as writable:
        await writable.insert([create_sample_transcript()])
    [parquet_file] = store.glob(PARQUET_TRANSCRIPTS_GLOB)
    outside = tmp_path / "outside"
    outside.mkdir()
    shutil.copy(parquet_file, outside / parquet_file.name)

    async with ParquetTranscriptsDB(str(store), read_only=True) as db:
        [info] = [item async for item in db.select()]
        assert db._conn is not None
        db._conn.execute(
            "UPDATE transcript_index SET filename = ?",
            [f"../outside/{parquet_file.name}"],
        )

        with pytest.raises(duckdb.PermissionException):
            await db.read(info, TranscriptContent(messages="all"))
        with pytest.raises(duckdb.PermissionException):
            await db.read_messages_events(info)
