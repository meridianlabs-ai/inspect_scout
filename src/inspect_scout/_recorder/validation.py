"""Validation metrics for scanner results."""

from typing import Any

from pydantic import BaseModel, Field, JsonValue, computed_field, model_validator
from typing_extensions import Self

from inspect_scout._validation.validate import is_positive_value


class ValidationEntry(BaseModel):
    """A single validation result with its target."""

    id: str | list[str]
    """ID(s) from the validation case (e.g., transcript_id)."""

    target: JsonValue
    """Expected target value."""

    valid: bool | dict[str, bool]
    """Whether validation passed."""

    errored: bool = False
    """The scan raised before this case could be validated.

    `valid` is then not a verdict: the entry is counted in
    `ValidationMetrics.errored` (once per key for a dict target) and left out
    of the confusion matrix.
    """

    @model_validator(mode="before")
    @classmethod
    def default_missing_fields(cls, data: Any) -> Any:
        """Default missing fields for legacy serialized data."""
        if isinstance(data, dict):
            if "id" not in data:
                data["id"] = ""
            if "target" not in data:
                data["target"] = None
        return data


class ValidationMetrics(BaseModel):
    """Confusion matrix counts for precision/recall."""

    tp: int = 0
    """Target truthy, validation passed."""

    fp: int = 0
    """Target falsy, validation failed."""

    tn: int = 0
    """Target falsy, validation passed."""

    fn: int = 0
    """Target truthy, validation failed."""

    errored: int = 0
    """Validations lost because the scan raised (a refusal included) first.

    Counted in the same unit as TP/FP/TN/FN: one per case, or for dict (label)
    targets one per key of the case's target, so a per-key total sums keys.
    Not in the confusion matrix, the ratios below, or `total`.
    """

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total(self) -> int:
        """Scored cases: TP + FP + TN + FN. Errored cases are not included."""
        return self.tp + self.fp + self.tn + self.fn

    @computed_field  # type: ignore[prop-decorator]
    @property
    def precision(self) -> float | None:
        """TP / (TP + FP). None if no positive predictions."""
        denominator = self.tp + self.fp
        if denominator == 0:
            return None
        return self.tp / denominator

    @computed_field  # type: ignore[prop-decorator]
    @property
    def recall(self) -> float | None:
        """TP / (TP + FN). None if no positive targets."""
        denominator = self.tp + self.fn
        if denominator == 0:
            return None
        return self.tp / denominator

    @computed_field  # type: ignore[prop-decorator]
    @property
    def specificity(self) -> float | None:
        """TN / (TN + FP). None if no negative targets."""
        denominator = self.tn + self.fp
        if denominator == 0:
            return None
        return self.tn / denominator

    @computed_field  # type: ignore[prop-decorator]
    @property
    def f1(self) -> float | None:
        """Harmonic mean of precision and recall."""
        p, r = self.precision, self.recall
        if p is None or r is None or (p + r) == 0:
            return None
        return 2 * p * r / (p + r)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def accuracy(self) -> float | None:
        """Balanced accuracy: (Recall + Specificity) / 2."""
        r, s = self.recall, self.specificity
        if r is None or s is None:
            return None
        return (r + s) / 2


class ValidationResults(BaseModel):
    """Validation entries with pre-computed metrics."""

    entries: list[ValidationEntry] = Field(default_factory=list)
    """Individual validation results."""

    metrics: ValidationMetrics | None = Field(default=None)
    """Total/aggregate metrics. None if no entries with targets."""

    metrics_by_key: dict[str, ValidationMetrics] | None = Field(default=None)
    """Per-key breakdown (only for dict-based entries). None for bool entries."""

    @classmethod
    def from_entries(cls, entries: list[ValidationEntry]) -> Self:
        """Create ValidationResults with computed metrics."""
        result = compute_validation_metrics(entries)
        if result is None:
            return cls(entries=entries)
        total, per_key = result
        return cls(entries=entries, metrics=total, metrics_by_key=per_key)


def _update_metrics(
    metrics: ValidationMetrics, target_positive: bool, valid: bool
) -> None:
    """Update confusion matrix based on target and validation result."""
    if target_positive and valid:
        metrics.tp += 1
    elif target_positive and not valid:
        metrics.fn += 1
    elif not target_positive and valid:
        metrics.tn += 1
    else:
        metrics.fp += 1


def compute_validation_metrics(
    entries: list[ValidationEntry],
) -> tuple[ValidationMetrics, dict[str, ValidationMetrics] | None] | None:
    """Compute metrics from validation entries.

    Returns (total_metrics, per_key_metrics) tuple.
    per_key_metrics is None for bool-based entries, dict for dict-based entries.
    Returns None if no entries have non-None targets.

    Note: If entries contain a mix of bool and dict `valid` values, only dict
    entries are processed (bool entries are silently skipped). This handles
    edge cases in incremental data collection but should be rare in practice.

    Errored entries (scan raised before validation) are counted in `errored`
    and never enter the confusion matrix. For per-key metrics an errored entry
    with a dict target counts once against each of its keys; one with a scalar
    target has no key to attribute it to and counts on the total only.
    """
    # Filter to entries with non-None targets
    with_targets = [e for e in entries if e.target is not None]
    if not with_targets:
        return None

    scored = [e for e in with_targets if not e.errored]
    errored = [e for e in with_targets if e.errored]

    # Per-key mode when any scored entry has dict-based valid. An errored entry
    # has no verdict, so its dict target decides instead (validation of a dict
    # target is per key), which keeps an all-errored label run per key too.
    has_dict_entries = any(isinstance(e.valid, dict) for e in scored) or any(
        isinstance(e.target, dict) for e in errored
    )

    if has_dict_entries:
        # Per-key metrics
        per_key: dict[str, ValidationMetrics] = {}
        unattributed_errored = 0
        for entry in errored:
            if isinstance(entry.target, dict):
                for key in entry.target:
                    if key not in per_key:
                        per_key[key] = ValidationMetrics()
                    per_key[key].errored += 1
            else:
                unattributed_errored += 1
        for entry in scored:
            target = entry.target
            entry_target_positive = is_positive_value(target)
            if isinstance(entry.valid, dict):
                for key, valid in entry.valid.items():
                    if key not in per_key:
                        per_key[key] = ValidationMetrics()
                    # For dict / multi-label targets each key has its own ground
                    # truth, so use that key's target positivity. A whole non-empty
                    # dict is always "positive", which would otherwise treat every
                    # key as a positive case (e.g. a key whose target is False would
                    # be booked TP/FN instead of TN/FP, inflating precision and
                    # specificity). Fall back to the entry-level positivity when the
                    # target is a scalar.
                    key_target_positive = (
                        is_positive_value(target.get(key))
                        if isinstance(target, dict)
                        else entry_target_positive
                    )
                    _update_metrics(per_key[key], key_target_positive, valid)

        # Total is sum of per-key
        total = ValidationMetrics(errored=unattributed_errored)
        for m in per_key.values():
            total.tp += m.tp
            total.fp += m.fp
            total.tn += m.tn
            total.fn += m.fn
            total.errored += m.errored
        return (total, per_key)
    else:
        # Bool entries - just total
        total = ValidationMetrics(errored=len(errored))
        for entry in scored:
            target_positive = is_positive_value(entry.target)
            _update_metrics(total, target_positive, entry.valid)  # type: ignore[arg-type]
        return (total, None)
