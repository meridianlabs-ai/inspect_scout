import abc
from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from types import TracebackType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Mapping, Sequence

import duckdb
import pandas as pd
import pyarrow as pa
from pydantic import Field, JsonValue

if TYPE_CHECKING:
    from pyarrow import Scalar

from .._query.sql import quote_identifier
from .._scanner.result import Error, ResultReport
from .._scanspec import ScanSpec, ScanTranscripts
from .._transcript.types import TranscriptInfo
from .._util.duckdb import DUCKDB_VERSION, generated_identifier, to_arrow_reader
from .summary import Summary

HEAVY_COLUMNS: tuple[str, ...] = ("input", "input_data", "scan_events")
"""Large JSON columns excluded by default when reading scan results.

These columns (full serialized scanner input, deduplicated message/call
pools, and scanner execution events) dominate parquet file size and memory
usage, and the common case (analysis over values/scores/metadata) never
needs them. Pass `exclude_columns=[]` to include all columns.
"""


def resolve_exclude_columns(exclude_columns: Sequence[str] | None) -> list[str]:
    """Resolve an `exclude_columns` argument to the columns to exclude.

    `None` (the default everywhere) means "exclude the heavy columns"
    (`HEAVY_COLUMNS`); an explicit sequence (including `[]`) excludes exactly
    those columns.
    """
    return list(HEAVY_COLUMNS if exclude_columns is None else exclude_columns)


@dataclass
class Status:
    """Status of scan job."""

    complete: bool
    """Is the job complete (all transcripts scanned)."""

    spec: ScanSpec
    """Scan spec (transcripts, scanners, options)."""

    location: str
    """Location of scan directory."""

    summary: Summary
    """Summary of scan (results, errors, tokens, etc.) """

    errors: list[Error]
    """Errors during last scan attempt."""

    interrupted: Annotated[bool, Field(exclude=True)] = field(
        default=False, kw_only=True
    )
    """Did the scan stop early on an exception or cancellation. Includes a scan that
    could not start scanning (e.g. no transcripts to scan) and a failure after all
    results were saved; the saved scan is then incomplete too, and a resume completes
    it. Only set on the status a scan call returns; not saved with the scan or in API
    responses."""


@dataclass
class ScanResultsArrow(Status):
    """Scan results as Arrow."""

    scanners: list[str]
    """Scanner names."""

    def __init__(
        self,
        status: bool,
        spec: ScanSpec,
        location: str,
        summary: Summary,
        errors: list[Error],
        scanners: list[str],
    ) -> None:
        super().__init__(status, spec, location, summary, errors)
        self.scanners = scanners

    @abc.abstractmethod
    def reader(
        self,
        scanner: str,
        streaming_batch_size: int = 1024,
        exclude_columns: Sequence[str] | None = None,
    ) -> pa.RecordBatchReader:
        """Acquire a reader for the specified scanner.

        The return reader is a context manager that should be acquired before reading.

        `exclude_columns=None` (the default) excludes the heavy columns
        (`input`, `input_data`, and `scan_events`, available as
        `HEAVY_COLUMNS`); pass `[]` to include all columns, or an explicit
        sequence to exclude exactly those columns.
        """
        ...

    @abc.abstractmethod
    def get_field(
        self, scanner: str, id_column: str, id_value: Any, target_column: str
    ) -> "Scalar[Any]": ...

    @abc.abstractmethod
    def get_fields(
        self,
        scanner: str,
        id_column: str,
        id_value: Any,
        target_columns: list[str],
    ) -> dict[str, Any]: ...


@dataclass
class ScanResultsBatches:
    """Streamed scanner result batches plus file-scoped facts about them."""

    batches: Iterator[pd.DataFrame]
    """Raw result DataFrame batches (top-level value column already cast)."""

    resultset_value_types_uniform: bool
    """Whether the value types of results inside resultset rows are uniform
    across the entire file.

    Resultset expansion casts the expanded value column based on whole-frame
    type uniformity, so batch consumers must apply this file-level decision
    to match the single-DataFrame path (a batch is a subset of the file, so
    deciding per batch could cast where the whole-file path would not).
    """


@dataclass
class ScanResultsDF(Status):
    """Scan results as pandas data frames.

    The `scanners` mapping provides lazy access to DataFrames - each DataFrame
    is only materialized when its key is accessed. This allows efficient access
    to specific scanner results without loading all data upfront.
    """

    scanners: Mapping[str, pd.DataFrame]
    """Mapping of scanner name to pandas data frame (lazily loaded)."""

    def __init__(
        self,
        complete: bool,
        spec: ScanSpec,
        location: str,
        summary: Summary,
        errors: list[Error],
        scanners: Mapping[str, pd.DataFrame],
        *,
        interrupted: bool = False,
    ) -> None:
        super().__init__(
            complete, spec, location, summary, errors, interrupted=interrupted
        )
        self.scanners = scanners


@dataclass
class ScanResultsDB(Status):
    """Scan results as DuckDB database.

    Use `ScanResultsDB` as a context manager to close the DuckDb connection
    when you are finished using it.

    Use the `to_file()` method to create a DuckDB database file for the results.
    """

    conn: duckdb.DuckDBPyConnection
    """Connection to DuckDB database."""

    scanner_tables: Mapping[str, str]
    """Logical scanner names mapped to their queryable DuckDB relations."""

    def __init__(
        self,
        status: bool,
        spec: ScanSpec,
        location: str,
        summary: Summary,
        errors: list[Error],
        conn: duckdb.DuckDBPyConnection,
        scanner_tables: Mapping[str, str],
    ) -> None:
        super().__init__(status, spec, location, summary, errors)
        self.conn = conn
        self.scanner_tables = scanner_tables

    def __enter__(self) -> "ScanResultsDB":
        """Enter the async context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.conn.close()

    def to_file(self, file: str, overwrite: bool = False) -> None:
        """Write the database contents to a DuckDB file.

        This materializes all views and tables from the in-memory connection
        into a persistent DuckDB database file.

        Args:
            file: File where the DuckDB database file should be written. Supports local paths, S3 URIs (s3://bucket/path), and GCS URIs (gs://bucket/path or gcs://bucket/path).
            overwrite: If True, overwrite existing file. If False (default), raise FileExistsError if file already exists.

        Raises:
            FileExistsError: If the file exists and overwrite is False

        Note:
            On DuckDB 2, this first runs any `execute()` result left open on
            `conn` to its end, so rows not yet fetched from it are lost. On
            DuckDB 1.x that result stays readable.

            Cloud storage requires the httpfs extension (autoloaded on first use)
            and appropriate credentials:
            - S3: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY environment variables
            - GCS: Uses S3 compatibility API, requires HMAC keys configured as
                   AWS credentials (see DuckDB GCS documentation)
        """
        from upath import UPath

        # Check if file exists
        path = UPath(file)
        if path.exists() and not overwrite:
            raise FileExistsError(
                f"Database file already exists: {file}. "
                f"Use overwrite=True to replace it."
            )

        # DuckDB 2 refuses relation reads while an execute() result the caller
        # left open on self.conn is unfinished. A cursor can't stand in: the
        # views read session variables that only self.conn has.
        if DUCKDB_VERSION >= (2, 0):
            self.conn.complete()

        # If overwriting, delete the existing file
        if path.exists() and overwrite:
            path.unlink()

        # Create a new DuckDB connection to the file
        file_conn = duckdb.connect(file)

        try:
            # Materialize each logical scanner relation into the file database
            for scanner_name, table_name in self.scanner_tables.items():
                reader = to_arrow_reader(
                    self.conn, f"SELECT * FROM {quote_identifier(table_name)}"
                )

                registered_name = generated_identifier("export")
                file_conn.register(registered_name, reader)
                try:
                    file_conn.execute(
                        f"CREATE TABLE {quote_identifier(scanner_name)} AS "
                        f"SELECT * FROM {quote_identifier(registered_name)}"
                    )
                finally:
                    file_conn.unregister(registered_name)

        finally:
            # Close the file connection
            file_conn.close()


class ResultsStoredError(Exception):
    """Recording failed after the transcript's results were stored."""


class ScanRecorder(abc.ABC):
    @abc.abstractmethod
    async def init(
        self,
        spec: ScanSpec,
        scans_location: str,
    ) -> None: ...

    @abc.abstractmethod
    async def resume(
        self,
        scan_location: str,
    ) -> ScanSpec: ...

    @abc.abstractmethod
    async def attach(
        self,
        scan_location: str,
    ) -> ScanSpec: ...

    @abc.abstractmethod
    async def location(self) -> str: ...

    @abc.abstractmethod
    async def is_recorded(self, transcript_id: str, scanner: str) -> bool: ...

    @abc.abstractmethod
    def recorded_values(
        self, scanner: str, transcript_ids: Sequence[str]
    ) -> AsyncIterator[tuple[JsonValue, str | None]]:
        """Values and type labels of transcripts that `is_recorded` will skip on resume."""
        ...

    @abc.abstractmethod
    async def snapshot_transcripts(self, snapshot: ScanTranscripts) -> None: ...

    @abc.abstractmethod
    async def record(
        self,
        transcript: TranscriptInfo,
        scanner: str,
        results: Sequence[ResultReport],
        metrics: dict[str, dict[str, float]] | None,
    ) -> None: ...

    @abc.abstractmethod
    async def record_error(self, error: Error) -> None:
        """Record an error for a scan whose results could not be recorded.

        The error counts in `summary()` and `errors()` like a scanner error,
        but no result row is written, so the transcript is not recorded and a
        resume scans it again.
        """
        ...

    @abc.abstractmethod
    async def record_metrics(
        self, scanner: str, metrics: dict[str, dict[str, float]]
    ) -> None: ...

    @abc.abstractmethod
    async def flush(self) -> None: ...

    @abc.abstractmethod
    async def errors(self) -> list[Error]: ...

    @abc.abstractmethod
    async def summary(self) -> Summary: ...

    @abc.abstractmethod
    def run_scope(self) -> AbstractContextManager[None]:
        """Scope a scan run driven by this process.

        Resources a recorder may hold across syncs of one run (e.g. a
        downloaded remote prior) are released on exit, whether or not the
        run completed. Per location, not per instance; one scope per
        location at a time, with its syncs run one after another.
        Requires `init`, `resume`, or `attach` first.
        """
        ...

    @staticmethod
    @abc.abstractmethod
    async def sync(scan_location: str, complete: bool) -> Status: ...

    @staticmethod
    @abc.abstractmethod
    async def status(scan_location: str) -> Status: ...

    @staticmethod
    @abc.abstractmethod
    async def results_df(
        scan_location: str,
        *,
        scanner: str | None = None,
        exclude_columns: Sequence[str] | None = None,
    ) -> ScanResultsDF:
        """Read scan results as pandas DataFrames.

        `exclude_columns=None` (the default) excludes the heavy columns
        (`input`, `input_data`, and `scan_events`, available as
        `HEAVY_COLUMNS`); pass `[]` to include all columns, or an explicit
        sequence to exclude exactly those columns.
        """
        ...

    @staticmethod
    @abc.abstractmethod
    def results_batches(
        scan_location: str,
        scanner: str,
        *,
        batch_size: int = 1024,
        exclude_columns: Sequence[str] | None = None,
    ) -> ScanResultsBatches:
        """Stream a scanner's results as raw DataFrame batches.

        The returned `batches` iterator yields the same rows as the scanner's
        `results_df()` DataFrame (value column cast appropriately) but in
        batches of `batch_size` rows, with memory bounded by `batch_size`
        rather than the size of the results. File-scoped facts that per-batch
        transformations depend on are provided alongside the iterator.

        `exclude_columns=None` (the default) excludes the heavy columns
        (`input`, `input_data`, and `scan_events`, available as
        `HEAVY_COLUMNS`); pass `[]` to include all columns, or an explicit
        sequence to exclude exactly those columns.

        Note that batches are read with synchronous I/O (unlike the other
        recorder methods, which are async).
        """
        ...

    @staticmethod
    @abc.abstractmethod
    async def results_arrow(scan_location: str) -> ScanResultsArrow: ...

    @staticmethod
    @abc.abstractmethod
    async def results_db(
        scan_location: str, *, rows: Literal["results", "transcripts"] = "results"
    ) -> ScanResultsDB: ...

    @staticmethod
    @abc.abstractmethod
    async def list(scans_location: str) -> list[Status]: ...
