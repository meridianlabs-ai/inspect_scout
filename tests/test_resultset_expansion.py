"""Tests for resultset expansion in scan_results_df and scan_results_db."""

import json
import tempfile
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pytest
from inspect_scout import (
    Result,
    Scanner,
    ValidationCase,
    ValidationSet,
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


@pytest.mark.parametrize(
    ("results", "dtype", "value_types"),
    [
        # A null value is stored by omitting the key.
        ([{"label": "a"}, {"label": "b"}], "object", ["null", "null"]),
        (
            [{"label": "a"}, {"label": "b", "value": True}],
            "object",
            ["null", "boolean"],
        ),
        ([{"label": "a", "value": {}}], "object", ["object"]),
        (
            [{"label": "a", "value": "x"}, {"label": "b", "value": "y"}],
            "str",
            ["string", "string"],
        ),
        # The null's value_type is what main gives; only the dtype is checked.
        ([{"label": "a", "value": "x"}, {"label": "b"}], "str", None),
    ],
)
def test_resultset_expansion_value_column(
    results: list[dict[str, Any]], dtype: str, value_types: list[str] | None
) -> None:
    """Expanded rows have a value column with the dtype pandas infers."""
    df = pd.DataFrame(
        [
            {
                "transcript_id": "t1",
                "value": json.dumps(results),
                "value_type": "resultset",
            }
        ]
    )

    expanded = _expand_resultset_rows(df)

    assert str(expanded["value"].dtype) == dtype
    assert expanded["value"].iloc[0] == results[0].get("value")
    if value_types is not None:
        assert expanded["value_type"].tolist() == value_types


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

    assert expanded[["label", "value", "value_type"]].to_dict("records") == [
        {"label": "a", "value": None, "value_type": "null"},
        {"label": "b", "value": False, "value_type": "boolean"},
    ]


# A transcript that succeeded and one that failed.
_SUCCEEDED, _FAILED = "DJzR94sVYzE4LgeWoPXMYg", "Ste9j3khXDorLNCtuMqDow"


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


@scanner(name="a_or_null", messages="all")
def a_or_null_scanner() -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> list[Result]:
        value = True if transcript.transcript_id == _SUCCEEDED else None
        return [Result(label="a", value=value)]

    return scan_transcript


def test_boolean_columns_stay_maskable_after_synthetic_label_row(
    tmp_path: Path,
) -> None:
    """Boolean columns filter rows after an absent label adds a False row."""
    location = _scan_two(
        a_or_null_scanner(),
        tmp_path,
        validation=ValidationSet(
            cases=[
                ValidationCase(id=_SUCCEEDED, labels={"a": True}),
                ValidationCase(id=_FAILED, labels={"b": False}),
            ]
        ),
    )

    frames = [
        scan_results_df(location).scanners["a_or_null"],
        pd.concat(scan_results_batches(location, "a_or_null", batch_size=2)),
    ]
    for df in frames:
        rows = df.sort_values(["transcript_id", "label"])
        assert rows[["transcript_id", "label", "value"]].to_dict("records") == [
            {"transcript_id": _SUCCEEDED, "label": "a", "value": True},
            {"transcript_id": _FAILED, "label": "a", "value": None},
            {"transcript_id": _FAILED, "label": "b", "value": False},
        ]
        for col in ["transcript_success", "validation_result_a"]:
            assert df[df[col]]["transcript_id"].tolist() == [_SUCCEEDED]


@scanner(name="id_or_null", messages="all")
def id_or_null_scanner() -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> list[Result]:
        value = 2**53 + 1 if transcript.transcript_id == _SUCCEEDED else None
        return [Result(label="id", value=value)]

    return scan_transcript


def test_resultset_integers_beside_nulls_stay_exact(tmp_path: Path) -> None:
    """An integer above 2**53 is not rounded when other findings are null."""
    location = _scan_two(id_or_null_scanner(), tmp_path)

    frames = [
        scan_results_df(location).scanners["id_or_null"],
        pd.concat(scan_results_batches(location, "id_or_null")),
    ]
    for df in frames:
        values = dict(zip(df["transcript_id"], df["value"], strict=True))
        assert values[_SUCCEEDED] == 2**53 + 1
        assert pd.isna(values[_FAILED])


@scanner(name="score_or_null", messages="all")
def score_or_null_scanner() -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> list[Result]:
        value = 1 if transcript.transcript_id == _SUCCEEDED else None
        return [Result(label="score", value=value)]

    return scan_transcript


def test_resultset_integers_beside_nulls_stay_numeric(tmp_path: Path) -> None:
    """Small integers beside nulls are float64 in both readers, as on main."""
    location = _scan_two(score_or_null_scanner(), tmp_path)

    frames = [
        scan_results_df(location).scanners["score_or_null"],
        pd.concat(scan_results_batches(location, "score_or_null")),
    ]
    for df in frames:
        assert df["value"].dtype == "float64"
        assert df[["value"]].mean(numeric_only=True).to_dict() == {"value": 1.0}
