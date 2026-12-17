from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from inspect_ai.model import ChatMessageUser
from inspect_scout._query import Query
from inspect_scout._query.order_by import OrderBy
from inspect_scout._transcript.database.parquet import ParquetTranscriptsDB
from inspect_scout._transcript.types import Transcript, TranscriptContent


def _minimal_transcript_table(transcript_id: str) -> pa.Table:
    return pa.table(
        {
            "transcript_id": [transcript_id],
            "messages": ["[]"],
            "events": ["[]"],
        }
    )


@pytest.mark.asyncio
async def test_malicious_transcript_filename_is_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    location = tmp_path / "transcripts"
    location.mkdir()
    # A relative marker keeps the filename short however long tmp_path is.
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / "transcript-marker.txt"

    pq.write_table(_minimal_transcript_table("normal"), location / "a.parquet")
    pq.write_table(_minimal_transcript_table("companion"), location / "z")

    malicious_name = (
        f"z']); COPY (SELECT 'INJECTED') TO '{marker.name}' (HEADER false); --.parquet"
    )
    pq.write_table(
        _minimal_transcript_table("malicious-name"),
        location / malicious_name,
    )

    db = ParquetTranscriptsDB(str(location), read_only=True)
    await db.connect()
    try:
        assert await db.count(Query()) == 2
        assert {item.transcript_id async for item in db.select()} == {
            "normal",
            "malicious-name",
        }
        assert len([item async for item in db.select(Query(shuffle=7))]) == 2
        assert db._conn is not None
        with pytest.raises(duckdb.PermissionException):
            db._conn.execute("COPY (SELECT 1) TO ?", [str(marker)])
    finally:
        await db.disconnect()

    assert not marker.exists()


@pytest.mark.asyncio
async def test_metacharacter_database_path_and_index_round_trip(
    tmp_path: Path,
) -> None:
    location = tmp_path / "db'; --"
    db = ParquetTranscriptsDB(str(location))
    await db.connect()
    await db.insert(
        [
            Transcript(
                transcript_id="indexed",
                source_type="test",
                source_id="source",
                source_uri="test://source",
                metadata={'custom"; column': "value"},
                messages=[ChatMessageUser(content="fixture")],
                events=[],
            )
        ]
    )
    await db.disconnect()

    read_db = ParquetTranscriptsDB(str(location), read_only=True)
    await read_db.connect()
    try:
        assert await read_db.count(Query()) == 1
        assert await read_db.distinct('custom"; column', None) == ["value"]
        assert (
            len(
                [
                    item
                    async for item in read_db.select(
                        Query(order_by=[OrderBy('custom"; column', "ASC")])
                    )
                ]
            )
            == 1
        )
    finally:
        await read_db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_location", "absolute"),
    [
        ("./real/transcripts", False),
        ("real/sub/../transcripts", False),
        ("link/../transcripts", False),
        ("real/sub/../transcripts", True),
    ],
)
async def test_read_only_relative_location_reads_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read_location: str,
    absolute: bool,
) -> None:
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real" / "sub")
    monkeypatch.chdir(tmp_path)
    db = ParquetTranscriptsDB("real/transcripts")
    await db.connect()
    await db.insert(
        [
            Transcript(
                transcript_id="relative",
                source_type="test",
                source_id="source",
                source_uri="test://source",
                messages=[ChatMessageUser(content="hello")],
                events=[],
            )
        ]
    )
    await db.disconnect()

    if absolute:
        read_location = str(tmp_path / read_location)
    read_db = ParquetTranscriptsDB(read_location, read_only=True)
    await read_db.connect()
    try:
        [info] = [item async for item in read_db.select()]
        transcript = await read_db.read(
            info, TranscriptContent(messages="all"), max_bytes=1_000_000
        )
        assert transcript.messages[0].text == "hello"
    finally:
        await read_db.disconnect()
