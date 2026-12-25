import io
from typing import TYPE_CHECKING, Literal

import pandas as pd

from inspect_scout._query import Column, Query
from inspect_scout._scanspec import ScanTranscripts
from inspect_scout._transcript.database.database import TranscriptsDB
from inspect_scout._transcript.transcripts import Transcripts
from inspect_scout._util.constants import TRANSCRIPT_SOURCE_DATABASE

if TYPE_CHECKING:
    from inspect_scout._transcript.database.parquet import ParquetTranscriptsDB
    from inspect_scout._transcript.eval_log import EvalLogTranscriptsView


def transcripts_view(
    location: str,
    *,
    index_query: Query | None = None,
    source_type: Literal["database", "eval_log"] | None = None,
) -> "ParquetTranscriptsDB | EvalLogTranscriptsView":
    """Open a read-only transcript database or eval log.

    Args:
        location: Database directory or eval logs path.
        index_query: Filter Parquet rows when building an index from data
            files. An existing index is loaded in full before filtering.
            Also pass the query to select() for sources without an index filter.
        source_type: Source type, inferred from the location if omitted.
    """
    from inspect_scout._scan import init_environment
    from inspect_scout._transcript.database.parquet import ParquetTranscriptsDB
    from inspect_scout._transcript.eval_log import EvalLogTranscriptsView
    from inspect_scout._transcript.factory import _location_type

    init_environment()
    match source_type or _location_type(location):
        case "database":
            return ParquetTranscriptsDB(location, read_only=True, query=index_query)
        case "eval_log":
            return EvalLogTranscriptsView(location)


def transcripts_db(location: str) -> TranscriptsDB:
    """Read/write interface to transcripts database.

    Args:
        location: Database location (e.g. directory or S3 bucket).

    Returns:
        Transcripts database for writing and reading.
    """
    from inspect_scout._scan import init_environment
    from inspect_scout._transcript.database.parquet import ParquetTranscriptsDB
    from inspect_scout._transcript.factory import _location_type

    init_environment()
    if _location_type(location) == "eval_log":
        raise ValueError(
            "Mutable database not supported for eval logs. "
            "Use transcripts_view() for read-only access."
        )
    return ParquetTranscriptsDB(location)


def transcripts_from_db(location: str) -> Transcripts:
    """Transcripts collection from database.

    Args:
        location: Database location (e.g. directory or S3 bucket).

    Returns:
        Transcripts collection for querying and scanning.

    Example:
        ```python
        from inspect_scout import transcripts_from, columns as c

        # Load from local directory
        transcripts = transcripts_from("./transcript_db")

        # Load from S3
        transcripts = transcripts_from("s3://bucket/transcript_db")

        # Filter by metadata
        transcripts = transcripts.where(c.model == "gpt-4")
        transcripts = transcripts.limit(100)
        ```
    """
    from inspect_scout._transcript.database.parquet import ParquetTranscripts

    return ParquetTranscripts(location=location)


def transcripts_from_db_snapshot(snapshot: ScanTranscripts) -> Transcripts:
    from inspect_scout._transcript.database.parquet import ParquetTranscripts

    if not snapshot.type == TRANSCRIPT_SOURCE_DATABASE:
        raise ValueError(
            f"Snapshot is of type '{snapshot.type}' (must be of type '{TRANSCRIPT_SOURCE_DATABASE}')"
        )
    if snapshot.location is None:
        raise ValueError("Snapshot does not have a 'location' so cannot be restored.")

    # create transcripts
    transcripts: Transcripts = ParquetTranscripts(snapshot.location)

    # read legacy snapshot format
    if snapshot.data:
        # parse IDs from snapshot CSV
        df = pd.read_csv(io.StringIO(snapshot.data))
        sample_ids = df["transcript_id"].tolist()
    else:
        sample_ids = list(snapshot.transcript_ids.keys())

    # filter to only the transcripts in the snapshot
    transcripts = transcripts.where(Column("transcript_id").in_(sample_ids))

    return transcripts
