"""Tests for `scout db index`."""

import asyncio
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner
from inspect_scout import TranscriptContent, transcripts_from
from inspect_scout._cli.main import scout


async def _read_message_text(location: str) -> list[str]:
    async with transcripts_from(location).reader() as reader:
        return [
            (await reader.read(info, TranscriptContent(messages="all")))
            .messages[0]
            .text
            async for info in reader.index()
        ]


def test_index_relative_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Content can be read after indexing a folder by its relative name."""
    (tmp_path / "lake").mkdir()
    pq.write_table(
        pa.table(
            {
                "transcript_id": ["t1"],
                "messages": ['[{"role": "user", "content": "hello"}]'],
                "events": ["[]"],
            }
        ),
        tmp_path / "lake" / "a.parquet",
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(scout, ["db", "index", "lake"])

    assert result.exit_code == 0, result.output
    assert "Index created: lake/_index/" in result.output
    assert asyncio.run(_read_message_text("lake")) == ["hello"]
