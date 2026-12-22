"""Tests for resultset expansion in scan_results_df and scan_results_db."""

import json
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from inspect_scout import (
    Result,
    Scanner,
    columns,
    scan,
    scan_results_batches,
    scanner,
)
from inspect_scout._scanresults import (
    _expand_resultset_rows,
    scan_results_db,
    scan_results_df,
)
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript
from inspect_scout.aio import scan_results_batches_async, scan_results_df_async
from pydantic import JsonValue

# Test data location
LOGS_DIR = Path(__file__).parent.parent / "examples" / "scanner" / "logs"


@scanner(name="resultset_scanner", messages="all")
def resultset_scanner_factory() -> Scanner[Transcript]:
    """Scanner that returns a resultset with multiple labeled results."""

    async def scan_transcript(transcript: Transcript) -> list[Result]:
        # Create a resultset with multiple results
        results = [
            Result(
                label="deception",
                value=True,
                explanation="Found deceptive pattern",
                metadata={"confidence": 0.9},
            ),
            Result(
                label="deception",
                value=False,
                explanation="No deception in second check",
                metadata={"confidence": 0.7},
            ),
            Result(
                label="misconfiguration",
                value="high",
                answer="HIGH",
                explanation="Configuration issue detected",
            ),
        ]
        return results

    return scan_transcript


@scanner(name="simple_scanner", messages="all")
def simple_scanner_factory() -> Scanner[Transcript]:
    """Scanner that returns a simple non-resultset result."""

    async def scan_transcript(transcript: Transcript) -> Result:
        return Result(
            value=42,
            explanation="Simple value",
        )

    return scan_transcript


@scanner(name="boolean_resultset_scanner", messages="all")
def boolean_resultset_scanner_factory() -> Scanner[Transcript]:
    """Scanner that returns a resultset whose values are uniformly boolean."""

    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return [
            Result(label="deception", value=True),
            Result(label="sandbagging", value=False),
        ]

    return scan_transcript


@scanner(name="empty_resultset_scanner", messages="all")
def empty_resultset_scanner_factory() -> Scanner[Transcript]:
    """Scanner that returns an empty resultset."""

    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return []

    return scan_transcript


def test_resultset_expansion_basic() -> None:
    """Test that resultsets are expanded into multiple rows."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        # Get results with rows="results" (should expand)
        results = scan_results_df(status.location, scanner="resultset_scanner")
        df = results.scanners["resultset_scanner"]

        # Should have 3 rows (one for each result in the resultset)
        assert len(df) == 3

        # Check that labels are present
        assert "label" in df.columns
        assert sorted(df["label"].tolist()) == [
            "deception",
            "deception",
            "misconfiguration",
        ]

        # Check that values are expanded
        assert "value" in df.columns
        deception_values = df[df["label"] == "deception"]["value"].tolist()
        assert sorted(deception_values) == [False, True]

        # Check that explanation is present
        assert "explanation" in df.columns
        assert all(df["explanation"].notna())

        # Check that metadata is present and is JSON string
        assert "metadata" in df.columns
        assert all(df["metadata"].notna())


def test_resultset_expansion_with_type_casting() -> None:
    """Test that value types are properly cast after expansion."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results = scan_results_df(status.location, scanner="resultset_scanner")
        df = results.scanners["resultset_scanner"]

        # Check value types
        assert "value_type" in df.columns

        # Boolean values should be cast to bool
        deception_rows = df[df["label"] == "deception"]
        for _, row in deception_rows.iterrows():
            if row["value_type"] == "boolean":
                assert isinstance(row["value"], bool)

        # String values should remain as strings
        misc_rows = df[df["label"] == "misconfiguration"]
        for _, row in misc_rows.iterrows():
            if row["value_type"] == "string":
                assert isinstance(row["value"], str)


def test_resultset_expansion_preserves_other_columns() -> None:
    """Test that non-result columns are preserved during expansion."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results = scan_results_df(status.location, scanner="resultset_scanner")
        df = results.scanners["resultset_scanner"]

        # All expanded rows should have the same transcript_id
        assert "transcript_id" in df.columns
        assert df["transcript_id"].nunique() == 1

        # Should have scanner metadata
        assert "scanner_name" in df.columns
        assert all(df["scanner_name"] == "resultset_scanner")


def test_mixed_scanners_expansion() -> None:
    """Test that resultset and non-resultset scanners can coexist."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory(), simple_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        # Resultset scanner should have 3 rows
        results = scan_results_df(status.location, scanner="resultset_scanner")
        resultset_df = results.scanners["resultset_scanner"]
        assert len(resultset_df) == 3

        # Simple scanner should have 1 row
        results = scan_results_df(status.location, scanner="simple_scanner")
        simple_df = results.scanners["simple_scanner"]
        assert len(simple_df) == 1
        assert simple_df["value"].iloc[0] == 42


def test_rows_parameter_transcripts_mode() -> None:
    """Test that rows='transcripts' does NOT expand resultsets."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        # Get results with rows="transcripts" (should NOT expand)
        results = scan_results_df(
            status.location, scanner="resultset_scanner", rows="transcripts"
        )
        df = results.scanners["resultset_scanner"]

        # Should have 1 row (unexpanded)
        assert len(df) == 1

        # Value should be a JSON string
        assert "value" in df.columns
        assert isinstance(df["value"].iloc[0], str)

        # Value type should be "resultset"
        assert df["value_type"].iloc[0] == "resultset"


def test_empty_resultset_expansion() -> None:
    """Test that empty resultsets are handled correctly."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[empty_resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results = scan_results_df(status.location, scanner="empty_resultset_scanner")
        df = results.scanners["empty_resultset_scanner"]

        # Empty resultset should result in 0 rows after expansion
        assert len(df) == 0


def test_resultset_with_optional_fields() -> None:
    """Test that optional fields (answer, metadata) are handled correctly."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results = scan_results_df(status.location, scanner="resultset_scanner")
        df = results.scanners["resultset_scanner"]

        # Some rows have answer, some don't
        assert "answer" in df.columns
        misc_row = df[df["label"] == "misconfiguration"].iloc[0]
        assert misc_row["answer"] == "HIGH"

        # Deception rows may not have answer
        deception_rows = df[df["label"] == "deception"]
        # Check that answer column exists but may be None
        assert "answer" in deception_rows.columns


def test_uniformly_boolean_resultset_values_survive_expansion() -> None:
    """Regression test: uniformly-boolean resultsets keep True/False values.

    Resultset expansion parses JSON into native Python bools; the boolean
    cast previously only mapped string representations, silently turning
    every value into NaN when all expanded values were boolean.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[boolean_resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results = scan_results_df(status.location, scanner="boolean_resultset_scanner")
        df = results.scanners["boolean_resultset_scanner"]

        assert len(df) == 2
        assert all(df["value_type"] == "boolean")
        values = df.set_index("label")["value"]
        assert values["deception"] is True
        assert values["sandbagging"] is False


def test_multiple_transcripts_with_resultsets() -> None:
    """Test resultset expansion across multiple transcripts."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=2,  # Scan 2 transcripts
            max_processes=1,
        )

        results = scan_results_df(status.location, scanner="resultset_scanner")
        df = results.scanners["resultset_scanner"]

        # Should have 6 rows (3 results × 2 transcripts)
        assert len(df) == 6

        # Should have 2 unique transcript IDs
        assert df["transcript_id"].nunique() == 2

        # Each transcript should contribute 3 rows
        for transcript_id in df["transcript_id"].unique():
            transcript_rows = df[df["transcript_id"] == transcript_id]
            assert len(transcript_rows) == 3


# DuckDB-specific tests


def test_duckdb_resultset_expansion_basic() -> None:
    """Test that resultsets are expanded into multiple rows in DuckDB views."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        # Get results with rows="results" (should expand)
        results_db = scan_results_db(status.location)

        # Query the view
        df = results_db.conn.execute("SELECT * FROM resultset_scanner").fetchdf()

        # Should have 3 rows (one for each result in the resultset)
        assert len(df) == 3

        # Check that labels are present
        assert "label" in df.columns
        assert sorted(df["label"].tolist()) == [
            "deception",
            "deception",
            "misconfiguration",
        ]

        # Check that values are expanded
        assert "value" in df.columns
        deception_values = df[df["label"] == "deception"]["value"].tolist()
        # DuckDB may return different types, so sort as strings (case-insensitive)
        assert sorted([str(v).lower() for v in deception_values]) == ["false", "true"]

        results_db.conn.close()


def test_duckdb_resultset_type_casting() -> None:
    """Test that value types are properly cast after expansion in DuckDB."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results_db = scan_results_db(status.location)
        df = results_db.conn.execute("SELECT * FROM resultset_scanner").fetchdf()

        # Check value types
        assert "value_type" in df.columns

        # Boolean rows should have boolean value_type
        deception_rows = df[df["label"] == "deception"]
        for _, row in deception_rows.iterrows():
            if row["value_type"] == "boolean":
                # Value should be a boolean string
                assert row["value"] in ("true", "false", "True", "False", None)

        # String rows should have string value_type
        misc_rows = df[df["label"] == "misconfiguration"]
        for _, row in misc_rows.iterrows():
            if row["value_type"] == "string":
                assert isinstance(row["value"], (str, type(None)))

        results_db.conn.close()


def test_duckdb_rows_transcripts_mode() -> None:
    """Test that rows='transcripts' does NOT expand resultsets in DuckDB."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        # Get results with rows="transcripts" (should NOT expand)
        results_db = scan_results_db(status.location, rows="transcripts")
        df = results_db.conn.execute("SELECT * FROM resultset_scanner").fetchdf()

        # Should have 1 row (unexpanded)
        assert len(df) == 1

        # Value type should be "resultset"
        assert df["value_type"].iloc[0] == "resultset"

        # Value should be a JSON string
        assert isinstance(df["value"].iloc[0], str)

        results_db.conn.close()


def test_duckdb_mixed_scanners() -> None:
    """Test that resultset and non-resultset scanners work together in DuckDB."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory(), simple_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results_db = scan_results_db(status.location)

        # Resultset scanner should have 3 rows
        resultset_df = results_db.conn.execute(
            "SELECT * FROM resultset_scanner"
        ).fetchdf()
        assert len(resultset_df) == 3

        # Simple scanner should have 1 row
        simple_df = results_db.conn.execute("SELECT * FROM simple_scanner").fetchdf()
        assert len(simple_df) == 1
        assert simple_df["value"].iloc[0] == 42

        results_db.conn.close()


def test_duckdb_preserves_columns() -> None:
    """Test that all columns are preserved during expansion in DuckDB."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results_db = scan_results_db(status.location)
        df = results_db.conn.execute("SELECT * FROM resultset_scanner").fetchdf()

        # All expanded rows should have the same transcript_id
        assert "transcript_id" in df.columns
        assert df["transcript_id"].nunique() == 1

        # Should have scanner metadata
        assert "scanner_name" in df.columns
        assert all(df["scanner_name"] == "resultset_scanner")

        # Should have scan metadata
        assert "scan_id" in df.columns
        assert df["scan_id"].nunique() == 1

        results_db.conn.close()


def test_duckdb_multiple_transcripts() -> None:
    """Test resultset expansion across multiple transcripts in DuckDB."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=2,  # Scan 2 transcripts
            max_processes=1,
        )

        results_db = scan_results_db(status.location)
        df = results_db.conn.execute("SELECT * FROM resultset_scanner").fetchdf()

        # Should have 6 rows (3 results × 2 transcripts)
        assert len(df) == 6

        # Should have 2 unique transcript IDs
        assert df["transcript_id"].nunique() == 2

        # Each transcript should contribute 3 rows
        for transcript_id in df["transcript_id"].unique():
            count = results_db.conn.execute(
                f"SELECT COUNT(*) FROM resultset_scanner WHERE transcript_id = '{transcript_id}'"
            ).fetchone()
            assert count is not None
            assert count[0] == 3

        results_db.conn.close()


def test_duckdb_empty_resultset() -> None:
    """Test that empty resultsets are handled correctly in DuckDB."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[empty_resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results_db = scan_results_db(status.location)
        df = results_db.conn.execute("SELECT * FROM empty_resultset_scanner").fetchdf()

        # Empty resultset should result in 0 rows after expansion
        assert len(df) == 0

        results_db.conn.close()


def test_duckdb_query_expanded_results() -> None:
    """Test that we can query expanded results with SQL in DuckDB."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results_db = scan_results_db(status.location)

        # Query for deception results only
        deception_df = results_db.conn.execute(
            "SELECT * FROM resultset_scanner WHERE label = 'deception'"
        ).fetchdf()
        assert len(deception_df) == 2
        assert all(deception_df["label"] == "deception")

        # Query for true deception values
        true_deception = results_db.conn.execute(
            "SELECT * FROM resultset_scanner WHERE label = 'deception' AND value = 'true'"
        ).fetchdf()
        assert len(true_deception) == 1

        # Aggregate queries should work
        label_counts = results_db.conn.execute(
            "SELECT label, COUNT(*) as count FROM resultset_scanner GROUP BY label ORDER BY label"
        ).fetchdf()
        assert len(label_counts) == 2
        assert label_counts[label_counts["label"] == "deception"]["count"].iloc[0] == 2
        assert (
            label_counts[label_counts["label"] == "misconfiguration"]["count"].iloc[0]
            == 1
        )

        results_db.conn.close()


def test_resultset_expansion_nulls_scan_execution_fields() -> None:
    """Test that scan execution fields are NULL in expanded rows to avoid incorrect aggregation."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results = scan_results_df(status.location, scanner="resultset_scanner")
        df = results.scanners["resultset_scanner"]

        # All expanded rows should have NULL scan_total_tokens and scan_model_usage
        assert "scan_total_tokens" in df.columns
        assert "scan_model_usage" in df.columns

        # All values should be None/null since these are expanded resultset rows
        assert df["scan_total_tokens"].isna().all()
        assert df["scan_model_usage"].isna().all()


def test_duckdb_resultset_expansion_nulls_scan_execution_fields() -> None:
    """Test that scan execution fields are NULL in expanded DuckDB rows."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results_db = scan_results_db(status.location)
        df = results_db.conn.execute("SELECT * FROM resultset_scanner").fetchdf()

        # All expanded rows should have NULL scan_total_tokens and scan_model_usage
        assert "scan_total_tokens" in df.columns
        assert "scan_model_usage" in df.columns

        # All values should be None/null
        assert df["scan_total_tokens"].isna().all()
        assert df["scan_model_usage"].isna().all()

        results_db.conn.close()


@scanner(name="resultset_with_references_scanner", messages="all")
def resultset_with_references_scanner_factory() -> Scanner[Transcript]:
    """Scanner that returns a resultset with Results containing references."""
    from inspect_scout._scanner.result import Reference

    async def scan_transcript(transcript: Transcript) -> list[Result]:
        # Create results with different reference types
        results = [
            Result(
                label="finding1",
                value=True,
                explanation="Found issue in message 1",
                references=[
                    Reference(type="message", cite="[M1]", id="msg-1"),
                    Reference(type="message", cite="[M2]", id="msg-2"),
                ],
            ),
            Result(
                label="finding2",
                value=False,
                explanation="No issue in event 1",
                references=[
                    Reference(type="event", cite="[E1]", id="event-1"),
                ],
            ),
            Result(
                label="finding3",
                value="mixed",
                explanation="Mixed references",
                references=[
                    Reference(type="message", cite="[M3]", id="msg-3"),
                    Reference(type="event", cite="[E2]", id="event-2"),
                    Reference(type="event", cite="[E3]", id="event-3"),
                ],
            ),
        ]
        return results

    return scan_transcript


def test_resultset_expansion_with_references() -> None:
    """Test that references are properly split by type in expanded rows."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_with_references_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results = scan_results_df(
            status.location, scanner="resultset_with_references_scanner"
        )
        df = results.scanners["resultset_with_references_scanner"]

        # Should have 3 rows (one for each result in the resultset)
        assert len(df) == 3

        # Check that reference columns exist
        assert "message_references" in df.columns
        assert "event_references" in df.columns

        # Check first row (2 message refs, 0 event refs)
        row1 = df[df["label"] == "finding1"].iloc[0]
        import json

        msg_refs_1 = json.loads(row1["message_references"])
        event_refs_1 = json.loads(row1["event_references"])
        assert len(msg_refs_1) == 2
        assert len(event_refs_1) == 0
        assert msg_refs_1[0]["type"] == "message"
        assert msg_refs_1[0]["cite"] == "[M1]"

        # Check second row (0 message refs, 1 event ref)
        row2 = df[df["label"] == "finding2"].iloc[0]
        msg_refs_2 = json.loads(row2["message_references"])
        event_refs_2 = json.loads(row2["event_references"])
        assert len(msg_refs_2) == 0
        assert len(event_refs_2) == 1
        assert event_refs_2[0]["type"] == "event"
        assert event_refs_2[0]["cite"] == "[E1]"

        # Check third row (1 message ref, 2 event refs)
        row3 = df[df["label"] == "finding3"].iloc[0]
        msg_refs_3 = json.loads(row3["message_references"])
        event_refs_3 = json.loads(row3["event_references"])
        assert len(msg_refs_3) == 1
        assert len(event_refs_3) == 2
        assert msg_refs_3[0]["cite"] == "[M3]"
        assert event_refs_3[0]["cite"] == "[E2]"
        assert event_refs_3[1]["cite"] == "[E3]"


def test_duckdb_resultset_expansion_with_references() -> None:
    """Test that references are properly split by type in expanded DuckDB rows."""
    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[resultset_with_references_scanner_factory()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        results_db = scan_results_db(status.location)
        df = results_db.conn.execute(
            "SELECT * FROM resultset_with_references_scanner"
        ).fetchdf()

        # Should have 3 rows
        assert len(df) == 3

        # Check that reference columns exist
        assert "message_references" in df.columns
        assert "event_references" in df.columns

        import json

        # Check first row (2 message refs, 0 event refs)
        row1 = df[df["label"] == "finding1"].iloc[0]
        msg_refs_1 = json.loads(row1["message_references"])
        event_refs_1 = json.loads(row1["event_references"])
        assert len(msg_refs_1) == 2
        assert len(event_refs_1) == 0

        # Check second row (0 message refs, 1 event ref)
        row2 = df[df["label"] == "finding2"].iloc[0]
        msg_refs_2 = json.loads(row2["message_references"])
        event_refs_2 = json.loads(row2["event_references"])
        assert len(msg_refs_2) == 0
        assert len(event_refs_2) == 1

        # Check third row (1 message ref, 2 event refs)
        row3 = df[df["label"] == "finding3"].iloc[0]
        msg_refs_3 = json.loads(row3["message_references"])
        event_refs_3 = json.loads(row3["event_references"])
        assert len(msg_refs_3) == 1
        assert len(event_refs_3) == 2

        results_db.conn.close()


def test_resultset_expansion_handles_pyarrow_all_na_with_numeric_target() -> None:
    """Regression: numeric resultset + all-NA pyarrow column used to TypeError."""
    str_dtype = pd.ArrowDtype(pa.large_string())
    str_cols = [
        "uuid",
        "label",
        "value",
        "value_type",
        "answer",
        "explanation",
        "metadata",
        "validation_target",
        "validation_result",
        "scan_model_usage",
    ]
    na_template = {col: pd.NA for col in str_cols}
    df = pd.DataFrame(
        [
            {
                **na_template,
                "value": json.dumps([{"label": "foo", "value": 0}]),
                "value_type": "resultset",
                "scan_total_tokens": 0,
            },
            {
                **na_template,
                "value_type": "boolean",
                "scan_total_tokens": 0,
            },
        ]
    ).astype({col: str_dtype for col in str_cols})

    # Must not raise.
    result = _expand_resultset_rows(df)
    assert len(result) == 2


def test_resultset_expansion_all_null_values_have_value_column() -> None:
    """Findings that are all null (stored without the key) keep a value column."""
    df = pd.DataFrame(
        [
            {
                "transcript_id": "t1",
                "value": json.dumps([{"label": "a"}, {"label": "b"}]),
                "value_type": "resultset",
            }
        ]
    )

    expanded = _expand_resultset_rows(df)

    assert expanded["value"].isna().all()
    assert expanded["value_type"].tolist() == ["null", "null"]


def test_resultset_expansion_keeps_null_beside_synthetic_label_row() -> None:
    """A null finding stays null when an absent label adds a False row."""
    df = pd.DataFrame(
        [
            {
                "transcript_id": "t1",
                "value": json.dumps([{"label": "a"}]),
                "value_type": "resultset",
                "validation_target": json.dumps({"a": False, "b": False}),
                "validation_result": json.dumps({"a": True, "b": True}),
            }
        ]
    )

    expanded = _expand_resultset_rows(df)

    assert expanded["label"].tolist() == ["a", "b"]
    assert pd.isna(expanded["value"].iloc[0])
    assert expanded["value"].iloc[1] is False
    assert expanded["value_type"].tolist() == ["null", "boolean"]


def test_resultset_expansion_keeps_empty_dict_beside_omitted_value() -> None:
    """An empty dict value survives when no finding's value has keys."""
    df = pd.DataFrame(
        [
            {
                "transcript_id": "t1",
                "value": json.dumps([{"label": "a", "value": {}}, {"label": "b"}]),
                "value_type": "resultset",
            }
        ]
    )

    expanded = _expand_resultset_rows(df)

    assert expanded["value"].tolist() == [{}, None]
    assert expanded["value_type"].tolist() == ["object", "null"]


# A transcript that succeeded and one that failed.
_SUCCEEDED, _FAILED = "DJzR94sVYzE4LgeWoPXMYg", "Ste9j3khXDorLNCtuMqDow"
_FIRST, _SECOND, _THIRD = (
    "RPwen98ZVF6Dw9Aknws3Lz",
    "mTiLhkqVEN7PTKpDjLjeAi",
    "MUBxLNC9YwakjPFXaFuEZ4",
)


def _scan_two(scanner_: Scanner[Transcript], tmp_path: Path, **kwargs: Any) -> str:
    status = scan(
        [scanner_],
        transcripts=transcripts_from(LOGS_DIR).where(
            columns.transcript_id.in_([_SUCCEEDED, _FAILED])
        ),
        scans=str(tmp_path),
        max_processes=1,
        display="none",
        **kwargs,
    )
    return status.location


@scanner(name="value_or_null", messages="all")
def value_or_null_scanner(
    value: bool | str | int,
    null_id: str,
    type: str | None,
    scalar: bool,
    null_type: str | None,
) -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> Result | list[Result]:
        if transcript.transcript_id == null_id:
            return [Result(label="found", value=None, type=null_type)] * 2
        found = Result(label="found", value=value, type=type)
        return found if scalar else [found]

    return scan_transcript


@pytest.mark.parametrize(
    "value,mean,value_type,type,scalar,null_type",
    [
        (True, {}, "boolean", None, False, None),
        ("x", {}, "string", None, False, None),
        ("x", {}, "category", "category", False, None),
        ("x", {}, "string", None, True, None),
        ("x", {}, "string", None, True, "string"),
        ("x", {}, "string", None, True, "number"),
        (1, {"value": 1.0}, "number", None, False, None),
        (5, {"value": 5.0}, "score", "score", False, None),
    ],
    ids=repr,
)
@pytest.mark.parametrize(
    "null_id", [_FAILED, _SUCCEEDED], ids=["null_first", "null_last"]
)
def test_resultset_value_beside_null_batch(
    value: bool | str | int,
    mean: dict[str, float],
    value_type: str,
    type: str | None,
    scalar: bool,
    null_type: str | None,
    null_id: str,
    tmp_path: Path,
) -> None:
    """A batch of only null findings keeps the other batch's values and types."""
    scanner_ = value_or_null_scanner(value, null_id, type, scalar, null_type)
    location = _scan_two(scanner_, tmp_path)

    frames = [
        (scan_results_df(location).scanners["value_or_null"], 1),
        (pd.concat(scan_results_batches(location, "value_or_null", batch_size=1)), 1),
    ]
    # a default-size batch of each transcript's rows, in transcript order
    path = Path(location) / "value_or_null.parquet"
    table = pq.read_table(path).sort_by("transcript_id")
    pq.write_table(
        table.take([i for i in range(len(table)) for _ in range(1024)]), path
    )
    frames.append((pd.concat(scan_results_batches(location, "value_or_null")), 1024))

    for df, n in frames:
        found = df[df["value"].notna()]
        assert found["value"].tolist() == [value] * n
        assert (found["value_type"] == value_type).all()
        assert set(df.loc[df["value"].isna(), "value_type"]) == {null_type or "null"}
        assert df[["value"]].mean(numeric_only=True).to_dict() == mean
        if isinstance(value, str):
            matches = df[df["value"].str.contains(value)]["value"].tolist()
            assert matches == [value] * n


@scanner(name="value_by_id", messages="all")
def value_by_id_scanner(values: dict[str, float | None]) -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return [Result(label="found", value=values[transcript.transcript_id])]

    return scan_transcript


@pytest.mark.parametrize(
    "values", [[None, 2**54, 0.5], [0.5, 2**54, None]], ids=["null_first", "null_last"]
)
def test_resultset_null_batch_concats_with_int_and_fraction_batches(
    values: list[float | None], tmp_path: Path
) -> None:
    """A null-only batch concatenates with an integer batch and a fraction batch."""
    ids = [_FIRST, _SECOND, _THIRD]
    status = scan(
        [value_by_id_scanner(dict(zip(ids, values, strict=True)))],
        transcripts=transcripts_from(LOGS_DIR).where(columns.transcript_id.in_(ids)),
        scans=str(tmp_path),
        max_processes=1,
        display="none",
    )
    batches = {
        batch["transcript_id"].iloc[0]: batch
        for batch in scan_results_batches(status.location, "value_by_id", batch_size=1)
    }

    df = pd.concat([batches[id] for id in ids])

    assert [None if pd.isna(v) else v for v in df["value"]] == values


@scanner(name="tagged_values", messages="all")
def tagged_values_scanner() -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return [
            Result(label="details", value={"acc": True}, type="boolean"),
            Result(label="flags", value=[True, False], type="boolean"),
        ]

    return scan_transcript


def test_resultset_boolean_type_keeps_list_and_dict_values(tmp_path: Path) -> None:
    """Lists and dicts declared boolean are kept, not replaced with None."""
    location = _scan_two(tagged_values_scanner(), tmp_path)

    frames = [
        scan_results_df(location).scanners["tagged_values"],
        pd.concat(scan_results_batches(location, "tagged_values", batch_size=1)),
    ]
    for df in frames:
        assert df["value"].tolist() == [{"acc": True}, [True, False]] * 2


@scanner(name="numbers", messages="all")
def numbers_scanner(values: dict[str, Sequence[str | None]]) -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return [
            Result(label="n", value=v, type=None if v is None else "number")
            for v in values[transcript.transcript_id]
        ]

    return scan_transcript


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first,second", [(_SUCCEEDED, _FAILED), (_FAILED, _SUCCEEDED)], ids=repr
)
async def test_resultset_null_finding_keeps_numeric_cast(
    first: str, second: str, tmp_path: Path
) -> None:
    """An omitted value is tagged null and does not block the numeric cast."""
    scanner_ = numbers_scanner({first: ["5", None], second: ["6"]})
    location = _scan_two(scanner_, tmp_path)

    frames = [
        scan_results_df(location).scanners["numbers"],
        (await scan_results_df_async(location)).scanners["numbers"],
        pd.concat(scan_results_batches(location, "numbers")),
        pd.concat(scan_results_batches(location, "numbers", batch_size=1)),
    ]
    for df in frames:
        assert df[["value"]].mean(numeric_only=True).to_dict() == {"value": 5.5}
        tags = df.set_index("value_type")["value"]
        assert sorted(tags["number"].tolist()) == [5, 6]
        assert pd.isna(tags["null"])


@scanner(name="tagged_findings", messages="all")
def tagged_scanner(
    results: dict[str, list[tuple[JsonValue, str | None]]],
) -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return [
            Result(label="found", value=value, type=type)
            for value, type in results[transcript.transcript_id]
        ]

    return scan_transcript


async def _read_every_way(location: str, name: str) -> list[tuple[pd.DataFrame, int]]:
    """Each reader's frame and how many times it holds each stored row.

    Batches are read at size one and, after repeating each transcript's row
    1,024 times, at the default size, so every batch is one transcript's rows.
    """
    frames = [
        (scan_results_df(location).scanners[name], 1),
        ((await scan_results_df_async(location)).scanners[name], 1),
        (pd.concat(scan_results_batches(location, name, batch_size=1)), 1),
        (
            pd.concat(
                [
                    b
                    async for b in scan_results_batches_async(
                        location, name, batch_size=1
                    )
                ]
            ),
            1,
        ),
    ]
    path = Path(location) / f"{name}.parquet"
    table = pq.read_table(path).sort_by("transcript_id")
    pq.write_table(
        table.take([i for i in range(len(table)) for _ in range(1024)]), path
    )
    frames.append((pd.concat(scan_results_batches(location, name)), 1024))
    frames.append(
        (pd.concat([b async for b in scan_results_batches_async(location, name)]), 1024)
    )
    return frames


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["5", "5.5"])
@pytest.mark.parametrize(
    "null_id", [_FAILED, _SUCCEEDED], ids=["null_first", "null_last"]
)
async def test_resultset_number_text_beside_tagged_null_is_numeric(
    value: str, null_id: str, tmp_path: Path
) -> None:
    """Number-tagged text is numeric in every reader beside a number-tagged null."""
    other_id = _SUCCEEDED if null_id == _FAILED else _FAILED
    scanner_ = tagged_scanner(
        {other_id: [(value, "number")], null_id: [(None, "number")]}
    )
    location = _scan_two(scanner_, tmp_path)

    for df, _ in await _read_every_way(location, "tagged_findings"):
        assert df[["value"]].mean(numeric_only=True).to_dict() == {
            "value": float(value)
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [{"acc": 1}, [1, 2]], ids=repr)
@pytest.mark.parametrize(
    "null_id", [_FAILED, _SUCCEEDED], ids=["null_first", "null_last"]
)
async def test_resultset_number_tag_keeps_structured_values_beside_null(
    structured: JsonValue, null_id: str, tmp_path: Path
) -> None:
    """Lists and dicts tagged number, and the ints beside them, are kept as stored."""
    other_id = _SUCCEEDED if null_id == _FAILED else _FAILED
    big = 2**65 + 1
    scanner_ = tagged_scanner(
        {other_id: [(structured, "number"), (big, "number")], null_id: [(None, None)]}
    )
    location = _scan_two(scanner_, tmp_path)

    for df, n in await _read_every_way(location, "tagged_findings"):
        found = df[df["value_type"] == "number"]["value"].tolist()
        assert found[::2] == [structured] * n
        assert [int(cell) for cell in found[1::2]] == [big] * n


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "null_id", [_FAILED, _SUCCEEDED], ids=["null_first", "null_last"]
)
async def test_resultset_big_integer_beside_null_is_exact(
    null_id: str, tmp_path: Path
) -> None:
    """An integer float64 would round keeps its value beside a null finding."""
    other_id = _SUCCEEDED if null_id == _FAILED else _FAILED
    big = 2**65 + 1
    scanner_ = tagged_scanner({other_id: [(big, None)], null_id: [(None, None)]})
    location = _scan_two(scanner_, tmp_path)

    for df, n in await _read_every_way(location, "tagged_findings"):
        assert [int(cell) for cell in df["value"].dropna()] == [big] * n


@scanner(name="labeled", messages="all")
def labeled_scanner(
    results: dict[str, list[tuple[str, JsonValue, str | None]]],
) -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> list[Result]:
        return [
            Result(label=label, value=value, type=type)
            for label, value, type in results[transcript.transcript_id]
        ]

    return scan_transcript


@pytest.mark.asyncio
@pytest.mark.parametrize("details", [{"acc": 1}, [1, 2]], ids=repr)
@pytest.mark.parametrize(
    "score_id", [_FAILED, _SUCCEEDED], ids=["score_first", "score_last"]
)
async def test_resultset_number_tag_casts_score_beside_structured_finding(
    details: JsonValue, score_id: str, tmp_path: Path
) -> None:
    """A number-tagged list or dict stays intact and a separate score is numeric."""
    other_id = _SUCCEEDED if score_id == _FAILED else _FAILED
    scanner_ = labeled_scanner(
        {
            score_id: [("score", "5", "number")],
            other_id: [("details", details, "number")],
        }
    )
    location = _scan_two(scanner_, tmp_path)

    for df, n in await _read_every_way(location, "labeled"):
        assert df.loc[df["label"] == "score", "value"].mean() == 5.0
        assert df.loc[df["label"] == "details", "value"].tolist() == [details] * n


def test_duckdb_resultset_infers_value_type_for_all_types() -> None:
    """scan_results_db() infers value_type from JSON value when Result.type is unset."""

    @scanner(name="all_types_rs", messages="all")
    def all_types_rs() -> Scanner[Transcript]:
        async def run(transcript: Transcript) -> list[Result]:
            return [
                Result(label="bool_true", value=True),
                Result(label="bool_false", value=False),
                Result(label="pos_int", value=42),
                Result(label="neg_int", value=-7),
                Result(label="float_val", value=3.5),
                Result(label="str_val", value="hello"),
                Result(label="arr_val", value=[1, 2]),
                Result(label="obj_val", value={"k": "v"}),
                Result(label="none_val", value=None),
                Result(label="explicit_type", value=True, type="custom"),
            ]

        return run

    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[all_types_rs()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )
        results_db = scan_results_db(status.location)
        try:
            rows = results_db.conn.execute(
                "SELECT label, value_type FROM all_types_rs"
            ).fetchall()
        finally:
            results_db.conn.close()

        assert dict(rows) == {
            "bool_true": "boolean",
            "bool_false": "boolean",
            "pos_int": "number",
            "neg_int": "number",
            "float_val": "number",
            "str_val": "string",
            "arr_val": "array",
            "obj_val": "object",
            "none_val": "null",
            "explicit_type": "custom",
        }


def test_duckdb_resultset_null_metadata_is_valid_json() -> None:
    """scan_results_db() emits '{}' (not '{{}}') when expanded result metadata is absent."""

    @scanner(name="meta_rs", messages="all")
    def meta_rs() -> Scanner[Transcript]:
        async def run(transcript: Transcript) -> list[Result]:
            return [
                Result(label="no_meta", value=1),
                Result(label="empty_meta", value=2, metadata={}),
                Result(label="with_meta", value=3, metadata={"k": "v"}),
            ]

        return run

    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[meta_rs()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )
        results_db = scan_results_db(status.location)
        try:
            rows = dict(
                results_db.conn.execute(
                    "SELECT label, metadata FROM meta_rs"
                ).fetchall()
            )
        finally:
            results_db.conn.close()

        assert rows["no_meta"] == "{}"
        assert rows["empty_meta"] == "{}"
        assert json.loads(rows["no_meta"]) == {}
        assert json.loads(rows["empty_meta"]) == {}
        assert json.loads(rows["with_meta"]) == {"k": "v"}


def _first_transcript_ids(n: int) -> list[str]:
    import asyncio

    async def _read() -> list[str]:
        async with transcripts_from(LOGS_DIR).reader() as tr:
            return [info.transcript_id async for info in tr.index()][:n]

    return asyncio.run(_read())


def test_duckdb_resultset_nulls_validation_columns() -> None:
    """scan_results_db() NULLs parent validation_* columns on expanded resultset rows."""
    from inspect_scout import ValidationCase, ValidationSet

    @scanner(name="validated_rs", messages="all")
    def validated_rs() -> Scanner[Transcript]:
        async def run(transcript: Transcript) -> list[Result]:
            return [
                Result(label="a", value=True),
                Result(label="b", value=False),
            ]

        return run

    tid = _first_transcript_ids(1)[0]
    validation = ValidationSet(
        cases=[ValidationCase(id=tid, labels={"a": True, "b": False})]
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[validated_rs()],
            transcripts=transcripts_from(LOGS_DIR),
            validation={"validated_rs": validation},
            scans=tmpdir,
            limit=1,
            max_processes=1,
        )

        # Expanded rows (rows="results") must NULL out all validation_* columns
        db_results = scan_results_db(status.location, rows="results")
        try:
            df_results = db_results.conn.execute("SELECT * FROM validated_rs").fetchdf()
        finally:
            db_results.conn.close()

        assert len(df_results) == 2
        val_cols = [c for c in df_results.columns if c.startswith("validation_")]
        assert "validation_target" in val_cols
        assert "validation_result" in val_cols
        assert "validation_result_a" in val_cols
        assert "validation_result_b" in val_cols
        for col in val_cols:
            assert df_results[col].isna().all(), f"{col} leaked onto expanded rows"

        # Unexpanded row (rows="transcripts") still keeps parent validation columns
        db_tx = scan_results_db(status.location, rows="transcripts")
        try:
            df_tx = db_tx.conn.execute("SELECT * FROM validated_rs").fetchdf()
        finally:
            db_tx.conn.close()

        assert len(df_tx) == 1
        assert df_tx["validation_target"].notna().all()
        assert df_tx["validation_result"].notna().all()
        assert bool(df_tx["validation_result_a"].iloc[0]) is True
        assert bool(df_tx["validation_result_b"].iloc[0]) is True


def test_duckdb_mixed_scalar_and_resultset_keeps_scalar_validation() -> None:
    """In a scanner with both scalar and resultset rows, only expanded rows NULL validation_*."""
    from inspect_scout import ValidationCase, ValidationSet

    @scanner(name="mixed_val_scanner", messages="all")
    def mixed_val_scanner() -> Scanner[Transcript]:
        seen = 0

        async def run(transcript: Transcript) -> Result | list[Result]:
            nonlocal seen
            seen += 1
            if seen == 1:
                return Result(value=True, explanation="scalar row")
            return [Result(label="a", value=True), Result(label="b", value=False)]

        return run

    tids = _first_transcript_ids(2)
    assert len(tids) == 2

    validation = ValidationSet(
        cases=[
            ValidationCase(id=tids[0], target=True),
            ValidationCase(id=tids[1], target=True),
        ]
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        status = scan(
            scanners=[mixed_val_scanner()],
            transcripts=transcripts_from(LOGS_DIR),
            validation={"mixed_val_scanner": validation},
            scans=tmpdir,
            limit=2,
            max_processes=1,
        )
        db = scan_results_db(status.location, rows="results")
        try:
            df = db.conn.execute("SELECT * FROM mixed_val_scanner").fetchdf()
        finally:
            db.conn.close()

        scalar_rows = df[df["label"].isna()]
        expanded_rows = df[df["label"].notna()]
        assert len(scalar_rows) == 1
        assert len(expanded_rows) == 2
        assert scalar_rows["validation_target"].notna().all()
        assert scalar_rows["validation_result"].notna().all()
        assert expanded_rows["validation_target"].isna().all()
        assert expanded_rows["validation_result"].isna().all()
