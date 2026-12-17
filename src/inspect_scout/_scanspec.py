from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Type

from inspect_ai.model._generate_config import GenerateConfigForLog
from inspect_ai.model._model_config import ModelConfig
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)
from shortuuid import uuid
from typing_extensions import Literal, NotRequired, Required, TypedDict

from inspect_scout._query.condition import Condition
from inspect_scout._query.condition_sql import condition_as_sql
from inspect_scout._validation.types import ValidationSetSpec

from ._util.constants import DEFAULT_MAX_TRANSCRIPTS


class ScannerSpec(BaseModel):
    """Scanner used by scan."""

    name: str
    """Scanner name."""

    version: int = Field(default=0)
    """Scanner version."""

    package_version: str | None = Field(default=None)
    """Scanner package version (if in a package)."""

    file: str | None = Field(default=None)
    """Scanner source file (if not in a package)."""

    params: dict[str, Any] = Field(default_factory=dict)
    """Scanner arguments."""


GIT_VERSION_UNKNOWN = "0.0.0-dev.0+unknown"


class ScanRevision(BaseModel):
    """Git revision for scan."""

    type: Literal["git"]
    """Type of revision (currently only "git")"""

    origin: str
    """Revision origin server"""

    version: str = Field(default=GIT_VERSION_UNKNOWN)
    """Revision version (based on tags)."""

    commit: str
    """Revision commit."""


class ScanOptions(BaseModel):
    """Options used for scan."""

    max_transcripts: int = Field(default=DEFAULT_MAX_TRANSCRIPTS)
    """Sets the number of scan workers: `max_transcripts` x scanners (defaults to 25).

    A worker scans one whole transcript or one loader item.
    """

    max_processes: int | None = Field(default=None)
    """Number of worker processes. Defaults to 4."""

    limit: int | None = Field(default=None)
    """Transcript limit (maximum number of transcripts to read)."""

    shuffle: bool | int | None = Field(default=None)
    """Shuffle order of transcripts."""

    results_buffer: int | None = Field(default=None)
    """Sync in-progress results to the scan location every N recorded results.

    When None (the default) results are only written to the scan location
    when the scan completes (or is interrupted).
    """

    record_input: Literal["copy", "reference"] = Field(default="copy")
    """How a transcript input is recorded in results: a self-contained copy
    (default), or a reference to the source transcript, which
    `resolve_input_reference()` reads back. Inputs other than a transcript,
    and a transcript yielded by a custom loader, are copied in either mode. A
    reference scan also thins the transcript metadata every row records."""


class TranscriptField(TypedDict, total=False):
    """Field in transcript data frame."""

    name: Required[str]
    """Field name."""

    type: Required[str]
    """Field type ("integer", "number", "boolean", "string", or "datetime")"""

    tz: NotRequired[str]
    """Timezone (for "datetime" fields)."""


class ScanTranscripts(BaseModel):
    """Transcripts targeted by a scan."""

    type: Literal["eval_log", "database"]
    """Transcripts backing store type ('eval_log' or 'database')."""

    location: str | None = Field(default=None)
    """Location of transcript collection (e.g. database location)."""

    filter: list[str] | None = Field(default=None)
    """Filter (SQL WHERE clauses) applied to transcripts for scan.

    Note that `transcript_ids` already reflects the filter so it need not be re-applied.
    """

    transcript_ids: dict[str, str | None] = Field(default_factory=dict)
    """IDs of transcripts mapped to optional location hints.

    The location value depends on the backing store:
    - For parquet databases: the parquet filename containing the transcript
    - For eval logs: the log file path containing the transcript
    - For other stores (e.g., relational DB): may be None if ID alone suffices
    """

    # deprecated fields

    count: int = Field(default=0)
    """Trancript count (deprecated)."""

    fields: list[TranscriptField] | None = Field(default=None)
    """Data types of transcripts fields (deprecated)"""

    data: str | None = Field(default=None)
    """Transcript data as a csv (deprecated)"""

    # migrate 'conditions' to 'filter'
    @model_validator(mode="before")
    @classmethod
    def convert_results_to_scans(cls: Type["ScanTranscripts"], values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        if values.get("conditions", None) is not None:
            values["filter"] = [
                condition_as_sql(Condition.model_validate(c), "filter")
                for c in values["conditions"]
            ]

        return values


class Worklist(BaseModel):
    """List of transcript ids to process for a scanner."""

    scanner: str
    """Scanner name."""

    transcripts: list[str]
    """List of transcript ids."""


class ScanSpec(BaseModel):
    """Scan specification (scanners, transcripts, config)."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    scan_id: str = Field(default_factory=uuid)
    """Globally unique id for scan job."""

    scan_name: str
    """Scan job name."""

    scan_file: str | None = Field(default=None)
    """Source file for scan job."""

    scan_args: dict[str, Any] | None = Field(default=None)
    """Arguments used for invoking the scan job."""

    timestamp: datetime = Field(default_factory=datetime.now)
    """Time created."""

    tags: list[str] | None = Field(default=None)
    """Tags associated with the scan."""

    metadata: dict[str, Any] | None = Field(default=None)
    """Additional scan metadata."""

    model: ModelConfig | None = Field(default=None)
    """Model used for eval."""

    generate_config: GenerateConfigForLog | None = Field(default=None)
    """Effective scan-level generate config for model calls (serialized with credentials redacted)."""

    model_roles: dict[str, ModelConfig | list[ModelConfig]] | None = Field(default=None)
    """Model roles."""

    revision: ScanRevision | None = Field(default=None)
    """Source revision of scan."""

    packages: dict[str, str] = Field(default_factory=dict)
    """Package versions for scan."""

    options: ScanOptions = Field(default_factory=ScanOptions)
    """Scan options."""

    transcripts: ScanTranscripts | None = Field(default=None)
    """Transcripts to scan."""

    scanners: dict[str, ScannerSpec]
    """Scanners to apply to transcripts."""

    worklist: list[Worklist] | None = Field(default=None)
    """Transcript ids to process for each scanner (defaults to processing all transcripts)."""

    validation: dict[str, ValidationSetSpec] | None = Field(default=None)
    """Validation cases to apply for scanners."""

    @field_validator("scanners")
    @classmethod
    def validate_scanner_names(
        cls, scanners: dict[str, ScannerSpec]
    ) -> dict[str, ScannerSpec]:
        """Reject scanner names that would place results outside the scan.

        The recorder writes each scanner's results to `<scan dir>/<name>.parquet`,
        and a scan's `_scan.json` may come from someone else. Names that stay
        inside the scan directory (including project scanner names such as
        `pkg/scanner` or `refusal:v2`) are accepted. `%` is rejected because
        the paths of a `file://` scan are percent-decoded, so `%2e%2e` reads as
        `..`.
        """
        for name in scanners:
            if "%" in name or any(
                path.anchor or ".." in path.parts
                for path in (PurePosixPath(name), PureWindowsPath(name))
            ):
                raise ValueError(
                    f"{name!r} is not a valid scanner name: it must not start "
                    "with '/', '\\' or a drive such as 'C:', or contain a '..' "
                    "component or a '%'."
                )
        return scanners

    @field_serializer("timestamp")
    def serialize_created(self, timestamp: datetime) -> str:
        return timestamp.astimezone().isoformat()
