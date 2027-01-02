from typing import Any, Mapping, NamedTuple, Sequence

from inspect_ai.model import ModelUsage
from pydantic import BaseModel, Field, JsonValue, PrivateAttr, field_validator

from inspect_scout._recorder.validation import (
    ValidationEntry,
    ValidationResults,
)
from inspect_scout._scanner.result import ResultReport
from inspect_scout._transcript.types import TranscriptInfo
from inspect_scout._validation.validate import is_positive_value


class ScannerSummary(BaseModel):
    """Summary of scanner results."""

    scans: int = Field(default=0)
    """Number of scans."""

    results: int = Field(default=0)
    """Scans which returned truthy results."""

    unscored: int = Field(default=0)
    """Top-level results whose `value` is `None` (excluded from metrics).

    Not a count of scans or metric inputs: a scan can report several results,
    and `None` members of a result set are not counted.
    """

    errors: int = Field(default=0)
    """Scans which resulted in errors."""

    validation: ValidationResults | None = Field(default=None)
    """Validation results with pre-computed metrics."""

    metrics: dict[str, dict[str, float]] | None = Field(default=None)
    """Metrics computed for scanners with metrics."""

    tokens: int = Field(default=0)
    """Total tokens used for scanner."""

    model_usage: dict[str, ModelUsage] = Field(default_factory=dict)
    """Detailed model usage for scanner."""

    @field_validator("validation", mode="before")
    @classmethod
    def migrate_validation(cls, v: Any) -> ValidationResults | None:
        """Migrate legacy list[bool | dict[str, bool]] format to ValidationResults."""
        if v is None:
            return None

        # Already ValidationResults (runtime objects)
        if isinstance(v, ValidationResults):
            return v

        # Serialized ValidationResults dict (from JSON)
        if isinstance(v, dict) and "entries" in v:
            return ValidationResults.model_validate(v)

        # Legacy format: list of bools or dict[str, bool]
        if isinstance(v, list):
            entries: list[ValidationEntry] = []
            for item in v:
                if isinstance(item, (bool, dict)):
                    # Legacy entries have no id or target
                    entries.append(ValidationEntry(id="", target=None, valid=item))
            if entries:
                return ValidationResults.from_entries(entries)
            return None

        return None


class AttemptCounts(NamedTuple):
    """What recording a transcript's results once added to a scanner's summary."""

    results: int = 0
    unscored: int = 0
    errors: int = 0

    def plus(self, other: "AttemptCounts") -> "AttemptCounts":
        return AttemptCounts(*(a + b for a, b in zip(self, other, strict=True)))


def positive_results(value: JsonValue, value_type: str | None) -> int:
    """How many results a result value counts as (members, for a result set)."""
    if value_type == "resultset" and isinstance(value, list):
        return sum(
            1
            for item in value
            if isinstance(item, dict) and is_positive_value(item.get("value"))
        )
    return 1 if value else 0


class Summary(BaseModel):
    """Summary of scan results."""

    complete: bool = Field(default=True)
    """Is the scan complete?"""

    scanners: dict[str, ScannerSummary] = Field(default_factory=dict)
    """Summary for each scanner."""

    _earlier_attempts: dict[tuple[str, str], AttemptCounts] = PrivateAttr(
        default_factory=dict
    )
    """Per (transcript_id, scanner) a resumed scan retries, its counted attempt."""

    def __init__(
        self,
        scanners: list[str] | dict[str, ScannerSummary] | None = None,
        **data: Any,
    ):
        if isinstance(scanners, list):
            super().__init__(scanners={k: ScannerSummary() for k in scanners}, **data)
        elif scanners is not None:
            super().__init__(scanners=scanners, **data)
        else:
            super().__init__(**data)

    def _report(
        self,
        transcript: TranscriptInfo,
        scanner: str,
        results: Sequence[ResultReport],
        metrics: dict[str, dict[str, float]] | None,
    ) -> None:
        # a retry that returned nothing records nothing, so the transcript's
        # earlier attempt still stands (as in the recorded results)
        if (
            not results
            and self._earlier_attempts
            and (transcript.transcript_id, scanner) in self._earlier_attempts
        ):
            return

        # Collect validation entries from results
        new_entries: list[ValidationEntry] = []
        agg_results = 0
        agg_unscored = 0
        agg_errors = 0
        agg_tokens = 0
        agg_model_usage: dict[str, ModelUsage] = {}

        for result in results:
            if result.result is not None and result.result.value is None:
                agg_unscored += 1
            if result.result is not None:
                agg_results += positive_results(result.result.value, result.result.type)
            if result.validation is not None:
                # Normalize input_ids: single string if length 1, else list
                entry_id: str | list[str] = (
                    (
                        result.input_ids[0]
                        if len(result.input_ids) == 1
                        else result.input_ids
                    )
                    if result.input_ids
                    else ""
                )
                new_entries.append(
                    ValidationEntry(
                        id=entry_id,
                        target=result.validation.target,
                        valid=result.validation.valid,
                        errored=result.validation.errored,
                    )
                )
            agg_errors += 1 if result.error is not None else 0
            agg_tokens += sum(
                [usage.total_tokens for usage in result.model_usage.values()]
            )
            for model, usage in result.model_usage.items():
                if model not in agg_model_usage:
                    agg_model_usage[model] = ModelUsage()
                agg_model_usage[model] = agg_model_usage[model] + usage

        # insert if required
        if scanner not in self.scanners:
            self.scanners[scanner] = ScannerSummary()

        # further aggregate
        tot_results = self.scanners[scanner]
        if self._earlier_attempts:
            earlier = self._earlier_attempts.pop(
                (transcript.transcript_id, scanner), None
            )
            if earlier is not None:
                _remove_attempt(tot_results, earlier)
        tot_results.scans += 1
        tot_results.results += agg_results
        tot_results.unscored += agg_unscored
        tot_results.metrics = metrics
        tot_results.errors += agg_errors
        tot_results.tokens += agg_tokens
        for model, usage in agg_model_usage.items():
            if model not in tot_results.model_usage:
                tot_results.model_usage[model] = ModelUsage()
            tot_results.model_usage[model] = tot_results.model_usage[model] + usage

        # Aggregate validation entries and rebuild ValidationResults with metrics
        if new_entries:
            existing_entries = (
                tot_results.validation.entries if tot_results.validation else []
            )
            # A resumed scan re-runs a transcript that had an error and
            # re-reports its cases; as with the buffer's results, a case's
            # later entry replaces its earlier one rather than counting twice.
            new_ids = {_entry_key(e.id) for e in new_entries}
            kept = [e for e in existing_entries if _entry_key(e.id) not in new_ids]
            all_entries = kept + new_entries
            tot_results.validation = ValidationResults.from_entries(all_entries)

    def _report_error(self, transcript_id: str, scanner: str) -> None:
        # the error replaces no recorded results, so a retried transcript's
        # earlier attempt still stands
        if (transcript_id, scanner) in self._earlier_attempts:
            return
        if scanner not in self.scanners:
            self.scanners[scanner] = ScannerSummary()
        self.scanners[scanner].scans += 1
        self.scanners[scanner].errors += 1

    def _expect_retries(
        self, earlier_attempts: Mapping[tuple[str, str], AttemptCounts]
    ) -> None:
        """Have each retry replace its transcript's earlier attempt in the counts.

        An attempt stays counted until its retry reports results, so a resume
        that stops early still counts the attempts it didn't get to.
        """
        self._earlier_attempts = dict(earlier_attempts)

    def _report_metrics(
        self,
        scanner: str,
        metrics: dict[str, dict[str, float]] | None,
    ) -> None:
        if scanner not in self.scanners:
            self.scanners[scanner] = ScannerSummary()
        self.scanners[scanner].metrics = metrics

    def __getitem__(self, scanner: str) -> ScannerSummary:
        return self.scanners[scanner]


def _remove_attempt(summary: ScannerSummary, attempt: AttemptCounts) -> None:
    # Floored at zero: concurrent writers can leave the stored summary short of
    # the recorded results (see `_persist_scan_summary`). The attempt's tokens
    # and model usage were spent, so they stay.
    summary.scans = max(summary.scans - 1, 0)
    summary.results = max(summary.results - attempt.results, 0)
    summary.unscored = max(summary.unscored - attempt.unscored, 0)
    summary.errors = max(summary.errors - attempt.errors, 0)


def _entry_key(entry_id: str | list[str]) -> str | tuple[str, ...]:
    return entry_id if isinstance(entry_id, str) else tuple(entry_id)
