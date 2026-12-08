"""Tests for summary module with ValidationEntry and precision/recall metrics."""

from collections.abc import Sequence

import pytest
from inspect_ai.model import ModelUsage
from inspect_scout._recorder.summary import ScannerSummary, Summary
from inspect_scout._recorder.validation import (
    ValidationEntry,
    ValidationMetrics,
    ValidationResults,
    compute_validation_metrics,
)
from inspect_scout._scanner.result import (
    Error,
    Result,
    ResultReport,
    ResultValidation,
    as_resultset,
)
from inspect_scout._transcript.types import Transcript
from inspect_scout._validation.validate import is_positive_value


class TestIsPositiveValue:
    """Tests for is_positive_value helper function."""

    def test_none_is_falsy(self) -> None:
        assert is_positive_value(None) is False

    def test_false_is_falsy(self) -> None:
        assert is_positive_value(False) is False

    def test_zero_is_falsy(self) -> None:
        assert is_positive_value(0) is False

    def test_empty_string_is_falsy(self) -> None:
        assert is_positive_value("") is False

    def test_none_string_is_falsy(self) -> None:
        assert is_positive_value("NONE") is False
        assert is_positive_value("none") is False
        assert is_positive_value("None") is False

    def test_empty_dict_is_falsy(self) -> None:
        assert is_positive_value({}) is False

    def test_empty_list_is_falsy(self) -> None:
        assert is_positive_value([]) is False

    def test_true_is_truthy(self) -> None:
        assert is_positive_value(True) is True

    def test_nonzero_is_truthy(self) -> None:
        assert is_positive_value(1) is True
        assert is_positive_value(-1) is True
        assert is_positive_value(0.5) is True

    def test_nonempty_string_is_truthy(self) -> None:
        assert is_positive_value("hello") is True
        assert is_positive_value("yes") is True

    def test_nonempty_dict_is_truthy(self) -> None:
        assert is_positive_value({"key": "value"}) is True

    def test_nonempty_list_is_truthy(self) -> None:
        assert is_positive_value([1, 2, 3]) is True


class TestValidationMetrics:
    """Tests for ValidationMetrics model."""

    def test_total(self) -> None:
        metrics = ValidationMetrics(tp=5, fp=2, tn=3, fn=1)
        assert metrics.total == 11

    def test_errored_is_not_in_total(self) -> None:
        metrics = ValidationMetrics(tp=5, fp=2, tn=3, fn=1, errored=4)
        assert metrics.total == 11
        assert metrics.errored == 4

    def test_precision(self) -> None:
        metrics = ValidationMetrics(tp=8, fp=2, tn=0, fn=0)
        assert metrics.precision == 0.8

    def test_precision_no_positive_predictions(self) -> None:
        metrics = ValidationMetrics(tp=0, fp=0, tn=5, fn=3)
        assert metrics.precision is None

    def test_recall(self) -> None:
        metrics = ValidationMetrics(tp=8, fp=0, tn=0, fn=2)
        assert metrics.recall == 0.8

    def test_recall_no_positive_targets(self) -> None:
        metrics = ValidationMetrics(tp=0, fp=2, tn=5, fn=0)
        assert metrics.recall is None

    def test_perfect_precision_and_recall(self) -> None:
        metrics = ValidationMetrics(tp=10, fp=0, tn=5, fn=0)
        assert metrics.precision == 1.0
        assert metrics.recall == 1.0


class TestValidationMigration:
    """Tests for migrating legacy list[bool | dict[str, bool]] to ValidationResults."""

    def test_migrate_bool_list(self) -> None:
        """Legacy list of bools should migrate to ValidationResults."""
        summary = ScannerSummary.model_validate({"validation": [True, False, True]})
        assert summary.validation is not None
        assert len(summary.validation.entries) == 3
        assert all(v.target is None for v in summary.validation.entries)
        assert summary.validation.entries[0].valid is True
        assert summary.validation.entries[1].valid is False
        assert summary.validation.entries[2].valid is True
        # No metrics since no targets
        assert summary.validation.metrics is None

    def test_migrate_dict_list(self) -> None:
        """Legacy list of dict[str, bool] should migrate to ValidationResults."""
        summary = ScannerSummary.model_validate(
            {"validation": [{"a": True, "b": False}, {"a": False, "b": True}]}
        )
        assert summary.validation is not None
        assert len(summary.validation.entries) == 2
        assert all(v.target is None for v in summary.validation.entries)
        assert summary.validation.entries[0].valid == {"a": True, "b": False}

    def test_empty_list(self) -> None:
        """Empty validation list should result in None."""
        summary = ScannerSummary.model_validate({"validation": []})
        assert summary.validation is None

    def test_none_validation(self) -> None:
        """None validation should remain None."""
        summary = ScannerSummary.model_validate({"validation": None})
        assert summary.validation is None

    def test_serialized_validation_results(self) -> None:
        """Serialized ValidationResults dict (from JSON) should be deserialized."""
        # This is what we get when loading from disk after saving
        summary = ScannerSummary.model_validate(
            {
                "validation": {
                    "entries": [
                        {"target": True, "valid": True},
                        {"target": False, "valid": True},
                    ],
                    "metrics": {"tp": 1, "fp": 0, "tn": 1, "fn": 0},
                    "metrics_by_key": None,
                }
            }
        )
        assert summary.validation is not None
        assert len(summary.validation.entries) == 2
        assert summary.validation.metrics is not None
        assert summary.validation.metrics.tp == 1
        assert summary.validation.metrics.tn == 1


class TestComputeValidationMetrics:
    """Tests for compute_validation_metrics function."""

    def test_no_validations(self) -> None:
        """No validations should return None."""
        assert compute_validation_metrics([]) is None

    def test_legacy_data_no_targets(self) -> None:
        """Legacy data (all target=None) should return None."""
        validations = [
            ValidationEntry(id="", target=None, valid=True),
            ValidationEntry(id="", target=None, valid=False),
        ]
        assert compute_validation_metrics(validations) is None

    def test_basic_metrics(self) -> None:
        """Basic metrics computation with mixed targets."""
        validations = [
            # TP: target truthy, valid true
            ValidationEntry(id="t1", target=True, valid=True),
            ValidationEntry(id="t2", target="yes", valid=True),
            # FN: target truthy, valid false
            ValidationEntry(id="t3", target=True, valid=False),
            # FP: target falsy, valid false
            ValidationEntry(id="t4", target=False, valid=False),
            # TN: target falsy, valid true
            ValidationEntry(id="", target=None, valid=True),  # Legacy entry, excluded
            ValidationEntry(id="t5", target=False, valid=True),
        ]
        result = compute_validation_metrics(validations)
        assert result is not None
        metrics, per_key = result
        assert per_key is None  # Bool entries have no per-key metrics
        # Only entries with non-None targets counted: 5 entries
        # TP=2, FN=1, FP=1, TN=1
        assert metrics.tp == 2
        assert metrics.fn == 1
        assert metrics.fp == 1
        assert metrics.tn == 1
        # precision = 2/(2+1) = 0.666...
        assert metrics.precision == pytest.approx(2 / 3)
        # recall = 2/(2+1) = 0.666...
        assert metrics.recall == pytest.approx(2 / 3)

    def test_dict_valid_per_key_metrics(self) -> None:
        """Dict valid entries should produce per-key metrics."""
        validations = [
            ValidationEntry(id="t1", target=True, valid={"a": True, "b": False}),
            ValidationEntry(id="t2", target=True, valid={"a": True, "b": True}),
            ValidationEntry(id="t3", target=False, valid={"a": True, "b": True}),
        ]
        result = compute_validation_metrics(validations)
        assert result is not None
        metrics, per_key = result
        assert per_key is not None
        # Per-key: a: TP=2, TN=1; b: TP=1, FN=1, TN=1
        assert per_key["a"].tp == 2
        assert per_key["a"].tn == 1
        assert per_key["b"].tp == 1
        assert per_key["b"].fn == 1
        assert per_key["b"].tn == 1
        # Total is sum of per-key
        assert metrics.tp == 3  # 2 from a, 1 from b
        assert metrics.fn == 1  # 0 from a, 1 from b
        assert metrics.tn == 2  # 1 from a, 1 from b

    def test_dict_target_per_key_uses_per_key_positivity(self) -> None:
        """Dict targets must bucket each key against its OWN target value.

        Regression: target_positive was computed from the whole dict (always
        positive when non-empty), so a key whose target was False/negative was
        scored TP/FN instead of TN/FP, inflating per-key precision/specificity.
        """
        validations = [
            # Ground truth: a is present (True), b is absent (False / negative).
            # Scanner matched truth on both keys -> valid for both.
            ValidationEntry(
                id="t1",
                target={"a": True, "b": False},
                valid={"a": True, "b": True},
            ),
            # Scanner false-alarms the safe key b (truth False, scanner says True)
            # -> valid is False for b.
            ValidationEntry(
                id="t2",
                target={"a": True, "b": False},
                valid={"a": True, "b": False},
            ),
        ]
        result = compute_validation_metrics(validations)
        assert result is not None
        metrics, per_key = result
        assert per_key is not None
        # a: positive truth both times. t1 valid -> TP, t2 valid -> TP.
        assert per_key["a"].tp == 2
        assert per_key["a"].tn == 0
        # b: negative truth both times. t1 valid -> TN (handled a safe label
        # correctly), t2 not valid -> FP (false alarm on a safe label).
        assert per_key["b"].tn == 1
        assert per_key["b"].fp == 1
        assert per_key["b"].tp == 0
        assert per_key["b"].fn == 0

    def test_mixed_with_legacy(self) -> None:
        """Mixed entries with some legacy (target=None) are handled correctly."""
        validations = [
            # Legacy entries - excluded
            ValidationEntry(id="", target=None, valid=True),
            ValidationEntry(id="", target=None, valid=False),
            # New entries - included
            ValidationEntry(id="t1", target=True, valid=True),  # TP
            ValidationEntry(id="t5", target=False, valid=True),  # TN
        ]
        result = compute_validation_metrics(validations)
        assert result is not None
        metrics, per_key = result
        assert per_key is None
        assert metrics.total == 2
        assert metrics.tp == 1
        assert metrics.tn == 1
        assert metrics.precision == 1.0
        assert metrics.recall == 1.0

    def test_errored_entries_counted_outside_matrix(self) -> None:
        """Errored entries are counted in `errored`, never as a verdict."""
        validations = [
            ValidationEntry(id="t1", target=True, valid=True),  # TP
            ValidationEntry(id="t2", target=True, valid=False),  # FN
            ValidationEntry(id="t3", target=True, valid=False, errored=True),
            ValidationEntry(id="t4", target=False, valid=False, errored=True),
        ]
        result = compute_validation_metrics(validations)
        assert result is not None
        metrics, per_key = result
        assert per_key is None
        assert metrics.errored == 2
        assert (metrics.tp, metrics.fp, metrics.tn, metrics.fn) == (1, 0, 0, 1)
        assert metrics.total == 2
        assert metrics.recall == 0.5

    def test_all_errored_still_reports_metrics(self) -> None:
        """A set where every scan errored reports the count, not None."""
        validations = [
            ValidationEntry(id="t1", target=True, valid=False, errored=True),
            ValidationEntry(id="t2", target=False, valid=False, errored=True),
        ]
        result = compute_validation_metrics(validations)
        assert result is not None
        metrics, _ = result
        assert metrics.errored == 2
        assert metrics.total == 0
        assert metrics.accuracy is None

    def test_errored_dict_target_counts_per_key(self) -> None:
        """An errored labels case counts against each key; a scalar target only on total."""
        validations = [
            ValidationEntry(
                id="t1", target={"a": True, "b": False}, valid={"a": True, "b": True}
            ),
            ValidationEntry(
                id="t2", target={"a": True, "b": False}, valid=False, errored=True
            ),
            ValidationEntry(id="t3", target=True, valid=False, errored=True),
        ]
        result = compute_validation_metrics(validations)
        assert result is not None
        metrics, per_key = result
        assert per_key is not None
        assert per_key["a"].errored == 1
        assert per_key["b"].errored == 1
        assert (per_key["a"].tp, per_key["b"].tn) == (1, 1)
        assert metrics.errored == 3
        assert metrics.total == 2

    def test_all_errored_dict_targets_count_per_key(self) -> None:
        """With no scored case, errored labels cases still count once per key."""
        validations = [
            ValidationEntry(
                id="t1", target={"a": True, "b": False}, valid=False, errored=True
            ),
            ValidationEntry(id="t2", target={"a": True}, valid=False, errored=True),
        ]
        result = compute_validation_metrics(validations)
        assert result is not None
        metrics, per_key = result
        assert per_key is not None
        assert per_key["a"].errored == 2
        assert per_key["b"].errored == 1
        # same unit as a run where another case scored: keys, not cases
        assert metrics.errored == 3
        assert metrics.total == 0


class TestSummaryResultsetCounting:
    """Tests that _report counts only positive resultset items."""

    def _make_resultset_report(self, values: Sequence[int | None]) -> ResultReport:
        """Helper: create a ResultReport containing a resultset with given values."""
        results = [Result(value=v, label=f"label_{i}") for i, v in enumerate(values)]
        return ResultReport(
            input_type="transcript",
            input_ids=["t1"],
            input=Transcript(transcript_id="t1"),
            result=as_resultset(results),
            validation=None,
            error=None,
            events=[],
            model_usage={},
        )

    @pytest.mark.parametrize(
        "values, expected",
        [
            ([3, 0, 0, 1, 0], 2),
            ([0, 0, 0], 0),
            ([5, 3, 1], 3),
        ],
        ids=["mixed", "all_zero", "all_positive"],
    )
    def test_counts_positive_values(self, values: list[int], expected: int) -> None:
        summary = Summary(scanners=["scanner"])
        report = self._make_resultset_report(values)
        summary._report(None, "scanner", [report], None)  # type: ignore[arg-type]
        assert summary.scanners["scanner"].results == expected

    def test_accumulates_across_reports(self) -> None:
        """Multiple _report calls should accumulate correctly."""
        summary = Summary(scanners=["scanner"])
        r1 = self._make_resultset_report([3, 0, 1])  # 2 positive
        r2 = self._make_resultset_report([0, 0, 0])  # 0 positive
        r3 = self._make_resultset_report([7, 2, 0])  # 2 positive
        summary._report(None, "scanner", [r1], None)  # type: ignore[arg-type]
        summary._report(None, "scanner", [r2], None)  # type: ignore[arg-type]
        summary._report(None, "scanner", [r3], None)  # type: ignore[arg-type]
        assert summary.scanners["scanner"].results == 4
        assert summary.scanners["scanner"].scans == 3

    def test_none_items_are_not_unscored(self) -> None:
        """None values inside a result set are not counted as unscored."""
        summary = Summary(scanners=["scanner"])
        report = self._make_resultset_report([None, None])
        summary._report(Transcript(transcript_id="t1"), "scanner", [report], None)
        assert summary.scanners["scanner"].unscored == 0
        assert summary.scanners["scanner"].results == 0
        assert summary.scanners["scanner"].scans == 1


class TestSummaryUnscoredCounting:
    """Tests that _report counts results with no value as unscored."""

    def _make_report(
        self, value: int | None, error: Error | None = None
    ) -> ResultReport:
        """Helper: create a ResultReport whose single Result has the given value."""
        return ResultReport(
            input_type="transcript",
            input_ids=["t1"],
            input=Transcript(transcript_id="t1"),
            result=Result(value=value),
            validation=None,
            error=error,
            events=[],
            model_usage={},
        )

    @pytest.mark.parametrize(
        "values, expected_unscored, expected_results",
        [
            ([7, None, 7], 1, 2),
            ([None, None], 2, 0),
            ([7, 0, 7], 0, 2),
        ],
        ids=["one_none", "all_none", "falsy_value_is_not_unscored"],
    )
    def test_counts_none_values_as_unscored(
        self, values: list[int | None], expected_unscored: int, expected_results: int
    ) -> None:
        summary = Summary(scanners=["scanner"])
        for value in values:
            summary._report(
                Transcript(transcript_id="t1"),
                "scanner",
                [self._make_report(value)],
                None,
            )
        assert summary.scanners["scanner"].unscored == expected_unscored
        assert summary.scanners["scanner"].results == expected_results
        assert summary.scanners["scanner"].scans == len(values)

    def test_counts_each_result_in_one_scan(self) -> None:
        """Several None results reported for one scan are each counted."""
        summary = Summary(scanners=["scanner"])
        summary._report(
            Transcript(transcript_id="t1"),
            "scanner",
            [self._make_report(None), self._make_report(None)],
            None,
        )
        assert summary.scanners["scanner"].unscored == 2
        assert summary.scanners["scanner"].scans == 1

    def test_error_is_not_unscored(self) -> None:
        """A report with an error and no result is counted as an error only."""
        report = ResultReport(
            input_type="transcript",
            input_ids=["t1"],
            input=Transcript(transcript_id="t1"),
            result=None,
            validation=None,
            error=Error(
                transcript_id="t1",
                scanner="scanner",
                error="boom",
                traceback="",
                refusal=False,
            ),
            events=[],
            model_usage={},
        )
        summary = Summary(scanners=["scanner"])
        summary._report(Transcript(transcript_id="t1"), "scanner", [report], None)
        assert summary.scanners["scanner"].errors == 1
        assert summary.scanners["scanner"].unscored == 0

    def test_errored_none_result_is_unscored_and_error(self) -> None:
        """A None-valued result that also carries an error is counted in both.

        This happens when the scanner returned but validation, or reading the
        transcript back for the record, then failed.
        """
        error = Error(
            transcript_id="t1",
            scanner="scanner",
            error="boom",
            traceback="",
            refusal=False,
        )
        summary = Summary(scanners=["scanner"])
        summary._report(
            Transcript(transcript_id="t1"),
            "scanner",
            [self._make_report(None, error=error)],
            None,
        )
        assert summary.scanners["scanner"].scans == 1
        assert summary.scanners["scanner"].results == 0
        assert summary.scanners["scanner"].unscored == 1
        assert summary.scanners["scanner"].errors == 1


class TestValidationResults:
    """Tests for ValidationResults model."""

    def test_from_entries_with_bool(self) -> None:
        """from_entries should compute metrics for bool entries."""
        entries = [
            ValidationEntry(id="t1", target=True, valid=True),
            ValidationEntry(id="t5", target=False, valid=True),
        ]
        results = ValidationResults.from_entries(entries)
        assert len(results.entries) == 2
        assert results.metrics is not None
        assert results.metrics.tp == 1
        assert results.metrics.tn == 1
        assert results.metrics_by_key is None

    def test_from_entries_with_dict(self) -> None:
        """from_entries should compute per-key metrics for dict entries."""
        entries = [
            ValidationEntry(id="t1", target=True, valid={"a": True, "b": False}),
            ValidationEntry(id="t2", target=False, valid={"a": True, "b": True}),
        ]
        results = ValidationResults.from_entries(entries)
        assert len(results.entries) == 2
        assert results.metrics is not None
        assert results.metrics_by_key is not None
        assert "a" in results.metrics_by_key
        assert "b" in results.metrics_by_key

    def test_from_entries_no_targets(self) -> None:
        """from_entries with legacy data should have no metrics."""
        entries = [
            ValidationEntry(id="", target=None, valid=True),
            ValidationEntry(id="", target=None, valid=False),
        ]
        results = ValidationResults.from_entries(entries)
        assert len(results.entries) == 2
        assert results.metrics is None
        assert results.metrics_by_key is None


class TestSummaryModelUsage:
    """Tests that _report aggregates model usage without losing fields."""

    def _make_report(self, usage: ModelUsage) -> ResultReport:
        return ResultReport(
            input_type="transcript",
            input_ids=["t1"],
            input=Transcript(transcript_id="t1"),
            result=Result(value=True),
            validation=None,
            error=None,
            events=[],
            model_usage={"provider/model": usage},
        )

    def test_total_cost_is_summed(self) -> None:
        summary = Summary(scanners=["scanner"])
        for cost in (0.5, 0.25):
            report = self._make_report(
                ModelUsage(
                    input_tokens=10, output_tokens=1, total_tokens=11, total_cost=cost
                )
            )
            summary._report(Transcript(transcript_id="t1"), "scanner", [report], None)
        usage = summary.scanners["scanner"].model_usage["provider/model"]
        assert usage.total_tokens == 22
        assert usage.total_cost == 0.75

    def test_unreported_fields_stay_none(self) -> None:
        summary = Summary(scanners=["scanner"])
        report = self._make_report(
            ModelUsage(input_tokens=10, output_tokens=1, total_tokens=11)
        )
        summary._report(Transcript(transcript_id="t1"), "scanner", [report], None)
        usage = summary.scanners["scanner"].model_usage["provider/model"]
        assert usage.input_tokens_cache_read is None
        assert usage.input_tokens_cache_write is None
        assert usage.reasoning_tokens is None
        assert usage.total_cost is None


class TestSummaryErroredValidation:
    """Tests that _report carries an errored validation case into the metrics."""

    def test_errored_case_counted_outside_matrix(self) -> None:
        error = Error(
            transcript_id="t1",
            scanner="scanner",
            error="judge crashed",
            traceback="",
            refusal=True,
        )
        errored = ResultReport(
            input_type="transcript",
            input_ids=["t1"],
            input=Transcript(transcript_id="t1"),
            result=None,
            validation=ResultValidation(target=True, valid=False, errored=True),
            error=error,
            events=[],
            model_usage={},
        )
        scored = ResultReport(
            input_type="transcript",
            input_ids=["t2"],
            input=Transcript(transcript_id="t2"),
            result=Result(value=True),
            validation=ResultValidation(target=True, valid=True),
            error=None,
            events=[],
            model_usage={},
        )
        summary = Summary(scanners=["scanner"])
        summary._report(
            Transcript(transcript_id="t1"), "scanner", [errored, scored], None
        )
        scanner = summary.scanners["scanner"]
        assert scanner.errors == 1
        assert scanner.validation is not None
        assert [e.errored for e in scanner.validation.entries] == [True, False]
        assert scanner.validation.metrics is not None
        assert scanner.validation.metrics.errored == 1
        assert scanner.validation.metrics.tp == 1
        assert scanner.validation.metrics.total == 1

    @pytest.mark.parametrize(
        ("first_errored", "then_errored"),
        [(True, False), (False, True), (False, False)],
        ids=["errored-then-scored", "scored-then-errored", "scored-twice"],
    )
    def test_later_entry_replaces_earlier_entry(
        self, first_errored: bool, then_errored: bool
    ) -> None:
        """A case reported again (scan_resume re-runs its transcript) counts once."""

        def report(input_id: str, errored: bool) -> ResultReport:
            return ResultReport(
                input_type="transcript",
                input_ids=[input_id],
                input=Transcript(transcript_id=input_id),
                result=None if errored else Result(value=True),
                validation=ResultValidation(
                    target=True, valid=not errored, errored=errored
                ),
                error=None,
                events=[],
                model_usage={},
            )

        summary = Summary(scanners=["scanner"])
        summary._report(
            Transcript(transcript_id="t1"), "scanner", [report("t1", False)], None
        )
        summary._report(
            Transcript(transcript_id="t2"),
            "scanner",
            [report("t2", first_errored)],
            None,
        )
        summary._report(
            Transcript(transcript_id="t2"),
            "scanner",
            [report("t2", then_errored)],
            None,
        )
        validation = summary.scanners["scanner"].validation
        assert validation is not None
        assert [(e.id, e.errored) for e in validation.entries] == [
            ("t1", False),
            ("t2", then_errored),
        ]
        assert validation.metrics is not None
        assert validation.metrics.errored == int(then_errored)
        assert validation.metrics.total == 2 - int(then_errored)
