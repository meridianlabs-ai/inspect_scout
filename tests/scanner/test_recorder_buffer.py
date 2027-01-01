from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Generator

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from inspect_ai.model import ChatMessageUser
from inspect_scout._recorder.buffer import (
    RecorderBuffer,
    _sanitize_component,
    scanner_table,
)
from inspect_scout._scanner.result import (
    Reference,
    ReferenceTranscript,
    Result,
    ResultReport,
)
from inspect_scout._scanspec import ScannerSpec, ScanOptions, ScanSpec
from inspect_scout._transcript.types import TranscriptInfo
from inspect_scout._util.constants import TRANSCRIPT_METADATA_MAX_CHARS


@pytest.fixture
def recorder_buffer() -> Generator[RecorderBuffer]:
    """Create a temporary RecorderBuffer for testing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        spec = ScanSpec(
            scan_name="myscan",
            scanners={
                "test_scanner": ScannerSpec(name="test_scanner"),
                "test-scanner.with:special/chars": ScannerSpec(
                    name="test-scanner.with:special/chars"
                ),
            },
        )
        buffer = RecorderBuffer(tmpdir, spec)
        yield buffer
        buffer.cleanup()


@pytest.fixture
def sample_transcript() -> TranscriptInfo:
    """Create a sample TranscriptInfo for testing."""
    return TranscriptInfo(
        transcript_id="test-transcript-123",
        source_type="test",
        source_id="source-42",
        source_uri="/path/to/source.log",
        metadata={"model": "gpt-4", "temperature": 0.7},
    )


@pytest.fixture
def sample_results() -> list[ResultReport]:
    """Create sample Results for testing."""
    return [
        ResultReport(
            input_type="message",
            input_ids=[],
            input=ChatMessageUser(content=""),
            result=Result(
                value="correct",
                explanation="The answer to everything",
                metadata={"confidence": 0.95},
                references=[Reference(type="message", id="msg-1")],
            ),
            validation=None,
            error=None,
            events=[],
            model_usage={},
        ),
        ResultReport(
            input_type="message",
            input_ids=[],
            input=ChatMessageUser(content=""),
            result=Result(
                value=True,
                explanation="Affirmative response",
                metadata={"confidence": 0.88},
                references=[Reference(type="event", id="evt-1")],
            ),
            validation=None,
            error=None,
            events=[],
            model_usage={},
        ),
        ResultReport(
            input_type="message",
            input_ids=[],
            input=ChatMessageUser(content=""),
            result=Result(
                value=3.14159,
                explanation="Pi value",
                metadata=None,
                references=[],
            ),
            validation=None,
            error=None,
            events=[],
            model_usage={},
        ),
    ]


@pytest.mark.asyncio
async def test_is_recorded(
    recorder_buffer: RecorderBuffer,
    sample_transcript: TranscriptInfo,
    sample_results: list[ResultReport],
) -> None:
    """Test is_recorded method."""
    scanner_name = "test_scanner"

    # Check before recording
    is_recorded = await recorder_buffer.is_recorded(
        sample_transcript.transcript_id, scanner_name
    )
    assert is_recorded is False

    # Record data
    await recorder_buffer.record(sample_transcript, scanner_name, sample_results, None)

    # Check after recording
    is_recorded = await recorder_buffer.is_recorded(
        sample_transcript.transcript_id, scanner_name
    )
    assert is_recorded is True

    # Check with different transcript ID
    other_transcript = TranscriptInfo(
        transcript_id="other-transcript-456",
        source_type="test",
        source_id="42",
        source_uri="/other/source.log",
    )
    is_recorded = await recorder_buffer.is_recorded(
        other_transcript.transcript_id, scanner_name
    )
    assert is_recorded is False


@pytest.mark.asyncio
async def test_sanitize_table_names(
    recorder_buffer: RecorderBuffer,
    sample_transcript: TranscriptInfo,
    sample_results: list[ResultReport],
    tmp_path: Path,
) -> None:
    """Test that table names with special characters are sanitized."""
    scanner_name = "test-scanner.with:special/chars"

    # Record with special characters in scanner name
    await recorder_buffer.record(sample_transcript, scanner_name, sample_results, None)

    # Should still be able to retrieve
    scanner_table(
        recorder_buffer._buffer_dir, scanner_name, str(tmp_path / "out.parquet")
    )


@pytest.mark.asyncio
async def test_scanner_table_casts_mixed_transcript_score_to_string(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
) -> None:
    scanner_name = "test_scanner"
    await recorder_buffer.record(
        TranscriptInfo(
            transcript_id="score-int",
            source_type="test",
            source_id="source-1",
            source_uri="/path/to/source-1.log",
            score=1,
        ),
        scanner_name,
        sample_results,
        None,
    )
    await recorder_buffer.record(
        TranscriptInfo(
            transcript_id="score-json",
            source_type="test",
            source_id="source-2",
            source_uri="/path/to/source-2.log",
            score={"value": 0, "answer": "nope", "history": []},
        ),
        scanner_name,
        sample_results,
        None,
    )

    out_path = tmp_path / "out.parquet"
    wrote = scanner_table(recorder_buffer._buffer_dir, scanner_name, str(out_path))
    assert wrote

    table = pq.read_table(out_path)
    assert table.schema.field("transcript_score").type == pa.string()


@pytest.mark.asyncio
async def test_scanner_table_records_transcript_score_explanation(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
) -> None:
    scanner_name = "test_scanner"
    explanation = "graded C because the tests failed"
    await recorder_buffer.record(
        TranscriptInfo(
            transcript_id="explained",
            source_type="test",
            source_id="source-1",
            source_uri="/path/to/source-1.log",
            score="C",
            score_explanation=explanation,
        ),
        scanner_name,
        sample_results,
        None,
    )

    out_path = tmp_path / "out.parquet"
    assert scanner_table(recorder_buffer._buffer_dir, scanner_name, str(out_path))

    table = pq.read_table(out_path)
    assert set(table.column("transcript_score_explanation").to_pylist()) == {
        explanation
    }


def test_buffer_dir_respects_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that SCOUT_SCANBUFFER_DIR env var overrides the default buffer location."""
    custom_dir = tmp_path / "custom_buffer"
    monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", str(custom_dir))
    result = RecorderBuffer.buffer_dir("/some/scan/location")
    assert result.parent == custom_dir


@pytest.mark.asyncio
async def test_scanner_table_dedupes_extra_inputs_against_buffer(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
) -> None:
    """Drop `extra_inputs` rows whose transcript_id is in the buffer.

    Otherwise, calling `scanner_table` against a buffer that wasn't
    cleaned up after a prior compaction (e.g. inspect_ai's eval_set
    resume cycle, where the prior compacted parquet is passed via
    `extra_inputs`) would double-count every transcript present in
    both — once from the buffer file, once from the prior compacted.
    """
    from upath import UPath

    scanner_name = "test_scanner"
    # write two transcripts to the buffer
    for tid in ("tid-A", "tid-B"):
        await recorder_buffer.record(
            TranscriptInfo(
                transcript_id=tid,
                source_type="test",
                source_id=f"src-{tid}",
                source_uri=f"/path/{tid}.log",
            ),
            scanner_name,
            sample_results,
            None,
        )

    # snapshot the buffer's compacted output and use it as extra_inputs
    # — this mirrors what `_compact_with_prior` passes into `sync`.
    prior_path = tmp_path / "prior.parquet"
    assert scanner_table(recorder_buffer._buffer_dir, scanner_name, str(prior_path))

    # second compaction with the prior as extra_inputs. Without dedup
    # the output would have each tid's rows twice.
    second_path = tmp_path / "second.parquet"
    assert scanner_table(
        recorder_buffer._buffer_dir,
        scanner_name,
        str(second_path),
        extra_inputs=[UPath(prior_path)],
    )

    # load and check: same row count as the original (no doubling),
    # same set of transcript_ids
    first_tbl = pq.read_table(prior_path)
    second_tbl = pq.read_table(second_path)
    assert second_tbl.num_rows == first_tbl.num_rows, (
        f"extra_inputs duplicated buffer rows: {second_tbl.num_rows} "
        f"vs expected {first_tbl.num_rows}"
    )
    assert set(second_tbl.column("transcript_id").to_pylist()) == {"tid-A", "tid-B"}


@pytest.mark.asyncio
async def test_scanner_table_keeps_columns_only_some_inputs_carry(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
) -> None:
    """A column any input carries survives, even when the first file lacks it.

    `extra_inputs` are read after the buffer's files, which pins the failing order.
    """
    from upath import UPath

    scanner_name = "test_scanner"
    explanation = "graded C because the tests failed"
    scanner_dir = (
        recorder_buffer._buffer_dir / f"scanner={_sanitize_component(scanner_name)}"
    )

    await recorder_buffer.record(
        TranscriptInfo(
            transcript_id="new",
            source_type="test",
            source_id="src-new",
            source_uri="/path/new.log",
            score_explanation=explanation,
        ),
        scanner_name,
        sample_results,
        None,
    )
    prior_path = tmp_path / "prior.parquet"
    assert scanner_table(recorder_buffer._buffer_dir, scanner_name, str(prior_path))
    (scanner_dir / "new.parquet").unlink()

    await recorder_buffer.record(
        TranscriptInfo(
            transcript_id="old",
            source_type="test",
            source_id="src-old",
            source_uri="/path/old.log",
        ),
        scanner_name,
        sample_results,
        None,
    )
    old_file = str(scanner_dir / "old.parquet")
    pq.write_table(
        pq.read_table(old_file).drop_columns(["transcript_score_explanation"]),
        old_file,
    )

    out_path = tmp_path / "out.parquet"
    assert scanner_table(
        recorder_buffer._buffer_dir,
        scanner_name,
        str(out_path),
        extra_inputs=[UPath(prior_path)],
    )
    table = pq.read_table(out_path)
    assert set(table.column("transcript_score_explanation").to_pylist()) == {
        explanation,
        None,
    }


@pytest.mark.asyncio
async def test_scanner_table_keeps_extra_inputs_for_transcripts_not_in_buffer(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
) -> None:
    """`extra_inputs` rows for transcripts NOT in the buffer are preserved.

    The dedup fix must only filter overlapping transcript_ids — rows
    from `extra_inputs` for transcripts that aren't represented in the
    buffer (e.g. transcripts compacted in an earlier sync whose buffer
    files have since been cleaned) must still flow through.
    """
    from upath import UPath

    scanner_name = "test_scanner"
    # snapshot a buffer with one transcript ("tid-old"), use it as the
    # prior compacted output, then clear and write a different one
    # ("tid-new") to the buffer.
    await recorder_buffer.record(
        TranscriptInfo(
            transcript_id="tid-old",
            source_type="test",
            source_id="src-old",
            source_uri="/path/old.log",
        ),
        scanner_name,
        sample_results,
        None,
    )
    prior_path = tmp_path / "prior.parquet"
    assert scanner_table(recorder_buffer._buffer_dir, scanner_name, str(prior_path))

    # clear the buffer file for tid-old and write tid-new
    sdir = recorder_buffer._buffer_dir / f"scanner={_sanitize_component(scanner_name)}"
    for f in sdir.glob("*.parquet"):
        f.unlink()
    await recorder_buffer.record(
        TranscriptInfo(
            transcript_id="tid-new",
            source_type="test",
            source_id="src-new",
            source_uri="/path/new.log",
        ),
        scanner_name,
        sample_results,
        None,
    )

    out_path = tmp_path / "out.parquet"
    assert scanner_table(
        recorder_buffer._buffer_dir,
        scanner_name,
        str(out_path),
        extra_inputs=[UPath(prior_path)],
    )
    tbl = pq.read_table(out_path)
    # both transcripts present: tid-new from buffer, tid-old from extras
    assert set(tbl.column("transcript_id").to_pylist()) == {"tid-old", "tid-new"}


def _success_by_tid(table: pa.Table) -> dict[str, bool | None]:
    tids = table.column("transcript_id").to_pylist()
    values = table.column("transcript_success").to_pylist()
    return {str(tid): value for tid, value in zip(tids, values, strict=True)}


# under any fixed file listing order, rotating the no-success transcript
# across the three ids lists it first in exactly one case
@pytest.mark.parametrize("unscored_tid", ["tid-0", "tid-1", "tid-2"])
@pytest.mark.asyncio
async def test_scanner_table_keeps_transcript_success_boolean(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
    unscored_tid: str,
) -> None:
    scored_tids = [t for t in ("tid-0", "tid-1", "tid-2") if t != unscored_tid]
    success_by_tid: dict[str, bool | None] = {
        unscored_tid: None,
        scored_tids[0]: True,
        scored_tids[1]: False,
    }
    for tid, success in success_by_tid.items():
        await recorder_buffer.record(
            TranscriptInfo(transcript_id=tid, success=success),
            "test_scanner",
            sample_results,
            None,
        )

    out_path = tmp_path / "out.parquet"
    assert scanner_table(recorder_buffer._buffer_dir, "test_scanner", str(out_path))

    table = pq.read_table(out_path)
    assert table.schema.field("transcript_success").type == pa.bool_()
    assert _success_by_tid(table) == success_by_tid


@pytest.mark.asyncio
async def test_scanner_table_restores_boolean_transcript_success_from_text(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
) -> None:
    """A prior compacted output holding `transcript_success` as text is re-typed."""
    from upath import UPath

    scanner_name = "test_scanner"
    await recorder_buffer.record(
        TranscriptInfo(transcript_id="tid-old", success=False),
        scanner_name,
        sample_results,
        None,
    )
    compacted_path = tmp_path / "compacted.parquet"
    assert scanner_table(recorder_buffer._buffer_dir, scanner_name, str(compacted_path))

    # rewrite the prior output as earlier versions could compact it
    compacted = pq.read_table(compacted_path)
    index = compacted.schema.get_field_index("transcript_success")
    compacted = compacted.set_column(
        index,
        "transcript_success",
        compacted.column("transcript_success").cast(pa.string()),
    )
    prior_path = tmp_path / "prior.parquet"
    pq.write_table(compacted, prior_path)

    sdir = recorder_buffer._buffer_dir / f"scanner={_sanitize_component(scanner_name)}"
    for f in sdir.glob("*.parquet"):
        f.unlink()
    await recorder_buffer.record(
        TranscriptInfo(transcript_id="tid-new"), scanner_name, sample_results, None
    )

    out_path = tmp_path / "out.parquet"
    assert scanner_table(
        recorder_buffer._buffer_dir,
        scanner_name,
        str(out_path),
        extra_inputs=[UPath(prior_path)],
    )

    table = pq.read_table(out_path)
    assert table.schema.field("transcript_success").type == pa.bool_()
    assert _success_by_tid(table) == {"tid-old": False, "tid-new": None}


def test_buffer_dir_expands_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that ~ in SCOUT_SCANBUFFER_DIR is expanded to the home directory."""
    monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", "~/my_scout_buffer")
    monkeypatch.setenv("HOME", str(tmp_path))
    result = RecorderBuffer.buffer_dir("/some/scan/location")
    assert result.parent == tmp_path / "my_scout_buffer"


@pytest.mark.asyncio
async def test_record_serializes_path_in_metadata_as_json(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
) -> None:
    """pathlib.Path in transcript metadata must serialize as JSON strings.

    Previously, a Path inside the dict made json.dumps raise; the str(dict)
    fallback then stored Python repr text (`{'k': PosixPath(...)}`) in the
    parquet column, which the viewer can't parse.
    """
    scanner_name = "test_scanner"
    transcript = TranscriptInfo(
        transcript_id="path-metadata-1",
        source_type="test",
        source_id="src-1",
        source_uri="/path/to/src.log",
        metadata={
            "eval_name": "refusal_classifier",
            "eval_file_path": Path("/home/foo/eval.yaml"),
            "nested": {"inner_path": Path("/home/foo/inner.yaml")},
        },
    )

    await recorder_buffer.record(transcript, scanner_name, sample_results, None)

    parquet_path = (
        recorder_buffer._buffer_dir
        / f"scanner={_sanitize_component(scanner_name)}"
        / "path-metadata-1.parquet"
    )
    table = pq.read_table(parquet_path.as_posix())
    serialized = table.column("transcript_metadata")[0].as_py()
    assert isinstance(serialized, str)
    assert "PosixPath(" not in serialized, (
        f"Path leaked as Python repr into parquet column: {serialized!r}"
    )
    assert json.loads(serialized) == {
        "eval_name": "refusal_classifier",
        "eval_file_path": "/home/foo/eval.yaml",
        "nested": {"inner_path": "/home/foo/inner.yaml"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transcript_ids",
    [
        # the all-null file sorts first, so it seeds the discovered schema
        {None: "a-unset", False: "b-untrusted", True: "c-trusted"},
        {None: "c-unset", False: "b-untrusted", True: "a-trusted"},
    ],
)
async def test_compaction_keeps_transcript_trust_content_boolean(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
    transcript_ids: dict[bool | None, str],
) -> None:
    scanner_name = "test_scanner"
    for trust, tid in transcript_ids.items():
        await recorder_buffer.record(
            TranscriptInfo(
                transcript_id=tid,
                source_type="test",
                source_id=f"src-{tid}",
                source_uri=f"/path/{tid}.log",
                trust_content=trust,
            ),
            scanner_name,
            sample_results,
            None,
        )

    out_path = tmp_path / "out.parquet"
    assert scanner_table(recorder_buffer._buffer_dir, scanner_name, str(out_path))

    table = pq.read_table(str(out_path))
    assert table.schema.field("transcript_trust_content").type == pa.bool_()
    by_tid = dict(
        zip(
            table.column("transcript_id").to_pylist(),
            table.column("transcript_trust_content").to_pylist(),
            strict=True,
        )
    )
    assert by_tid == {tid: trust for trust, tid in transcript_ids.items()}


@pytest.mark.asyncio
async def test_compaction_keeps_transcript_trust_content_from_older_buffer_files(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
) -> None:
    """A buffer file without the column (an older Scout) can't drop it.

    Buffer files are read before `extra_inputs`, so the older file reliably
    seeds the discovered schema here.
    """
    from upath import UPath

    scanner_name = "test_scanner"
    await recorder_buffer.record(
        TranscriptInfo(transcript_id="untrusted", trust_content=False),
        scanner_name,
        sample_results,
        None,
    )
    prior_path = tmp_path / "prior.parquet"
    assert scanner_table(recorder_buffer._buffer_dir, scanner_name, str(prior_path))

    sdir = recorder_buffer._buffer_dir / f"scanner={_sanitize_component(scanner_name)}"
    for f in sdir.glob("*.parquet"):
        f.unlink()
    await recorder_buffer.record(
        TranscriptInfo(transcript_id="old"), scanner_name, sample_results, None
    )
    old_file = sdir / "old.parquet"
    pq.write_table(
        pq.read_table(str(old_file)).drop_columns(["transcript_trust_content"]),
        str(old_file),
    )

    out_path = tmp_path / "out.parquet"
    assert scanner_table(
        recorder_buffer._buffer_dir,
        scanner_name,
        str(out_path),
        extra_inputs=[UPath(prior_path)],
    )

    table = pq.read_table(str(out_path))
    assert table.schema.field("transcript_trust_content").type == pa.bool_()
    by_tid = dict(
        zip(
            table.column("transcript_id").to_pylist(),
            table.column("transcript_trust_content").to_pylist(),
            strict=True,
        )
    )
    assert by_tid == {"old": None, "untrusted": False}


@pytest.mark.asyncio
async def test_scanner_table_promotes_null_input_to_large_string(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    tmp_path: Path,
) -> None:
    """An all-NULL `input` fragment (reference rows) must not downgrade large_string.

    The dataset adopts the first fragment's schema, so a null-typed fragment
    first would otherwise cast later large inline cells to 32-bit offsets.
    """
    from upath import UPath

    scanner_name = "test_scanner"

    # Compacted on its own so `extra_inputs` pins it after the null fragment,
    # whatever the glob order.
    await recorder_buffer.record(
        TranscriptInfo(
            transcript_id="big-transcript",
            source_type="test",
            source_id="src-big",
            source_uri="/path/big.log",
        ),
        scanner_name,
        sample_results,
        None,
    )
    large_string_path = tmp_path / "large_string_fragment.parquet"
    assert scanner_table(
        recorder_buffer._buffer_dir, scanner_name, str(large_string_path)
    )
    large_string_table = pq.read_table(large_string_path)
    assert large_string_table.schema.field("input").type == pa.large_string()

    sdir = recorder_buffer._buffer_dir / f"scanner={_sanitize_component(scanner_name)}"
    for f in sdir.glob("*.parquet"):
        f.unlink()
    reference_result = ResultReport(
        input_type="transcript",
        input_ids=[],
        input=ReferenceTranscript(content_json="{}"),
        result=Result(value="ok", references=[]),
        validation=None,
        error=None,
        events=[],
        model_usage={},
    )
    await recorder_buffer.record(
        TranscriptInfo(
            transcript_id="ref-transcript",
            source_type="test",
            source_id="src-ref",
            source_uri="/path/ref.log",
        ),
        scanner_name,
        [reference_result],
        None,
    )

    out_path = tmp_path / "out.parquet"
    assert scanner_table(
        recorder_buffer._buffer_dir,
        scanner_name,
        str(out_path),
        extra_inputs=[UPath(large_string_path)],
    )

    table = pq.read_table(out_path)
    assert table.schema.field("input").type == pa.large_string()
    assert set(table.column("transcript_id").to_pylist()) == {
        "ref-transcript",
        "big-transcript",
    }


@pytest.mark.asyncio
async def test_record_thins_oversized_transcript_metadata(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
) -> None:
    scanner_name = "test_scanner"
    transcript = TranscriptInfo(
        transcript_id="big-metadata-1",
        source_type="test",
        source_id="src-1",
        source_uri="/path/to/src.log",
        metadata={
            "model": "gpt-4",
            "test_files": "x" * (TRANSCRIPT_METADATA_MAX_CHARS + 1),
        },
    )

    await recorder_buffer.record(transcript, scanner_name, sample_results, None)

    parquet_path = (
        recorder_buffer._buffer_dir
        / f"scanner={_sanitize_component(scanner_name)}"
        / "big-metadata-1.parquet"
    )
    table = pq.read_table(parquet_path.as_posix())
    stored = json.loads(table.column("transcript_metadata")[0].as_py())
    assert stored["model"] == "gpt-4"
    assert len(stored["test_files"]) <= 1024


@pytest.mark.asyncio
async def test_thinned_metadata_keeps_unread_json_values_as_objects(
    recorder_buffer: RecorderBuffer,
    sample_results: list[ResultReport],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_scout._recorder import buffer as buffer_module
    from inspect_scout._transcript.util import LazyJSONDict

    monkeypatch.setattr(buffer_module, "TRANSCRIPT_METADATA_MAX_CHARS", 200)
    scanner_name = "test_scanner"
    # Escapes and whitespace make "label" and "spaced" longer than 1 KB as
    # stored, but not as inspect's thin_metadata measures them.
    metadata = LazyJSONDict(
        {
            "model": "gpt-4",
            "config": '{"temperature": 0.7}',
            "label": json.dumps({"label": "\u00e9" * 200}),
            "spaced": json.dumps([1, 2], indent=1000),
            "files": json.dumps(["x" * 20_000]),
        },
        json_keys=["config", "label", "spaced", "files"],
    )
    transcript = TranscriptInfo(
        transcript_id="lazy-metadata-1",
        source_type="test",
        source_id="src-1",
        source_uri="/path/to/src.log",
    )
    # As the transcript readers do: validation would turn it into a plain dict.
    object.__setattr__(transcript, "metadata", metadata)

    await recorder_buffer.record(transcript, scanner_name, sample_results, None)

    parquet_path = (
        recorder_buffer._buffer_dir
        / f"scanner={_sanitize_component(scanner_name)}"
        / "lazy-metadata-1.parquet"
    )
    table = pq.read_table(parquet_path.as_posix())
    stored = json.loads(table.column("transcript_metadata")[0].as_py())
    assert stored == {
        "model": "gpt-4",
        "config": {"temperature": 0.7},
        "label": {"label": "\u00e9" * 200},
        "spaced": [1, 2],
        "files": "Key removed from summary (> 1k)",
    }
    assert metadata.unread_json("files") is not None


@pytest.mark.asyncio
async def test_reference_scan_records_thinned_transcript_metadata(
    sample_results: list[ResultReport],
) -> None:
    """Every row of a reference scan, of each scanner, records thinned metadata."""
    from inspect_scout._transcript.util import LazyJSONDict

    metadata = LazyJSONDict(
        {
            "model": "gpt-4",
            "config": '{"temperature": 0.7}',
            "files": json.dumps({"fixture.py": "x" * 2_000}),
            # Deeper than Python 3.11's JSON decoder can parse.
            "nested": "[" * 2_000 + "]" * 2_000,
            # Parses, and is deeper than the JSON serializer goes.
            "deep": "[" * 300 + "]" * 300,
        },
        json_keys=["config", "files", "nested", "deep"],
    )
    transcript = TranscriptInfo(
        transcript_id="ref-1",
        source_type="test",
        source_id="src-1",
        source_uri="/path/to/src.log",
    )
    # As the transcript readers do: validation would turn it into a plain dict.
    object.__setattr__(transcript, "metadata", metadata)
    spec = ScanSpec(
        scan_name="myscan",
        scanners={name: ScannerSpec(name=name) for name in ("first", "second")},
        options=ScanOptions(record_input="reference"),
    )
    reference_result = ResultReport(
        input_type="transcript",
        input_ids=[],
        input=ReferenceTranscript(content_json="{}"),
        result=Result(value="ok", references=[]),
        validation=None,
        error=None,
        events=[],
        model_usage={},
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        buffer = RecorderBuffer(tmpdir, spec)
        tables = []
        # One call per scanner, as a scan records: both read the same metadata.
        for name in spec.scanners:
            await buffer.record(
                transcript, name, [reference_result, sample_results[0]], None
            )
            path = (
                buffer._buffer_dir
                / f"scanner={_sanitize_component(name)}"
                / "ref-1.parquet"
            )
            tables.append(pq.read_table(path.as_posix()))
        buffer.cleanup()

    for table in tables:
        assert table.column("input_storage").to_pylist() == ["reference", "inline"]
        for stored in table.column("transcript_metadata"):
            assert json.loads(stored.as_py()) == {
                "model": "gpt-4",
                "config": {"temperature": 0.7},
                "files": "Key removed from summary (> 1k)",
                "nested": "Key removed from summary (> 1k)",
                "deep": "Key removed from summary (> 1k)",
            }


@pytest.mark.asyncio
async def test_results_keep_statistics_on_small_columns_only(
    recorder_buffer: RecorderBuffer, tmp_path: Path
) -> None:
    """Heavy cells get no parquet statistics; id lookups still prune by them.

    Statistics over a whole-transcript cell cost several times the cell in
    memory to write, so they are skipped for `HEAVY_COLUMNS` only.
    """
    import pyarrow.dataset as ds
    from inspect_scout._recorder.recorder import HEAVY_COLUMNS

    scanner_name = "test_scanner"
    uuids: list[str] = []
    for i in range(3):
        report = ResultReport(
            input_type="message",
            input_ids=[f"msg-{i}"],
            input=ChatMessageUser(content="x" * 1_000_000),
            result=Result(value=i),
            validation=None,
            error=None,
            events=[],
            model_usage={},
        )
        assert report.result is not None and report.result.uuid is not None
        uuids.append(report.result.uuid)
        await recorder_buffer.record(
            TranscriptInfo(
                transcript_id=f"t-{i}",
                source_type="test",
                source_id=f"source-{i}",
                source_uri=f"/path/{i}.log",
            ),
            scanner_name,
            [report],
            None,
        )
    sdir = recorder_buffer._buffer_dir / f"scanner={_sanitize_component(scanner_name)}"
    out_path = tmp_path / "out.parquet"
    assert scanner_table(recorder_buffer._buffer_dir, scanner_name, str(out_path))

    # Both writes: the per-transcript buffer files and the compacted file.
    for path in [*(p.as_posix() for p in sdir.glob("*.parquet")), str(out_path)]:
        metadata = pq.ParquetFile(path).metadata
        for group in range(metadata.num_row_groups):
            row_group = metadata.row_group(group)
            columns = {
                row_group.column(c).path_in_schema: row_group.column(c)
                for c in range(row_group.num_columns)
            }
            for heavy in HEAVY_COLUMNS:
                assert columns[heavy].statistics is None, (path, heavy)
            for small in ("uuid", "transcript_id"):
                statistics = columns[small].statistics
                assert statistics is not None and statistics.has_min_max, (path, small)

    # The viewer's point lookup (a dataset filter on uuid) skips row groups
    # whose uuid range excludes the id, which needs the uuid statistics.
    # "~" sorts after every uuid character, so it is outside the uuid range.
    (fragment,) = ds.dataset(str(out_path), format="parquet").get_fragments()
    assert isinstance(fragment, ds.ParquetFileFragment)
    assert len(fragment.split_by_row_group(filter=ds.field("uuid") == uuids[1])) == 1
    assert len(fragment.split_by_row_group(filter=ds.field("uuid") == "~")) == 0
    looked_up = ds.dataset(str(out_path), format="parquet").to_table(
        columns=["input_ids"], filter=ds.field("uuid") == uuids[1]
    )
    assert looked_up.column("input_ids").to_pylist() == ['["msg-1"]']
