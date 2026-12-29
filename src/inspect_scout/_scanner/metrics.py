import math
from typing import Any, Mapping, Sequence, cast

from inspect_ai._eval.task.results import ScorerInfo, compute_eval_scores, split_metrics
from inspect_ai._util.json import to_json_str_safe
from inspect_ai._util.registry import registry_info
from inspect_ai.scorer import Metric, SampleScore, Score, Value
from pydantic import JsonValue

from inspect_scout._scanner.scanner import SCANNER_METRICS, Scanner
from inspect_scout._util.throttle import throttle


class MetricsAccumulator:
    def __init__(
        self,
        scanner: str,
        metrics: list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]],
    ) -> None:
        self._scanner = scanner
        self._metrics = metrics
        self._scores: list[SampleScore] = []
        self._numeric_keys: set[str] = set()
        self._null_fields: dict[int, set[str]] = {}

    def add_result(self, value: JsonValue, value_type: str | None = None) -> None:
        if value is None:
            return
        if value_type == "resultset":
            value = dict(resultset_as_score_value(value))
        score = Score(value=_numeric_score_value(value))
        if isinstance(value, dict) and isinstance(score.value, dict):
            self._numeric_keys.update(score.value)
            if nulls := {key for key, item in value.items() if item is None}:
                self._null_fields[len(self._scores)] = nulls
        self._scores.append(SampleScore(score=score))

    def _per_key_scores(self) -> list[SampleScore]:
        # Inspect expands globs against the first score. An explicit null is
        # unscored for a numeric field, but must not turn optional text into
        # a metric. Whole-score metrics keep the original numeric-only dicts.
        if not self._null_fields:
            return self._scores
        scores = self._scores.copy()
        for index, nulls in self._null_fields.items():
            if missing := nulls & self._numeric_keys:
                value = scores[index].score.value
                assert isinstance(value, dict)
                fields = {**value, **dict.fromkeys(missing)}
                scores[index] = SampleScore(score=Score(value=fields))
        return scores

    def compute_metrics(self) -> dict[str, dict[str, float]]:
        info = ScorerInfo(self._scanner, self._metrics)
        if isinstance(self._metrics, list):
            whole, per_key = split_metrics(self._metrics)
            scores = compute_eval_scores(self._scores, [*whole], self._scanner, info)
        else:
            scores = []
            per_key = [self._metrics]
        if per_key:
            samples = self._per_key_scores()
            for group in per_key:
                scores.extend(compute_eval_scores(samples, group, self._scanner, info))

        # scorer -> metrics dict (note typically there will be one
        # scorer only unless a dict of metrics was spread against
        # a dict of values returned from the scorer)
        metrics: dict[str, dict[str, float]] = {}
        for score in scores:
            # Filter out NaN values — compute_eval_scores produces NaN when
            # there are zero successful results (e.g. all errored).  NaN
            # serialises to JSON null which fails Summary Pydantic validation.
            metrics[score.name] = {
                k: v.value
                for k, v in score.metrics.items()
                if not (isinstance(v.value, float) and math.isnan(v.value))
            }
        return metrics

    @throttle(3)
    def compute_metrics_throttled(self) -> dict[str, dict[str, float]]:
        return self.compute_metrics()


def metrics_accumulators(
    scanners: dict[str, Scanner[Any]],
) -> dict[str, MetricsAccumulator]:
    accumulators: dict[str, MetricsAccumulator] = {}
    for name, scanner in scanners.items():
        metrics = metrics_for_scanner(scanner)
        if metrics is not None:
            accumulators[name] = MetricsAccumulator(
                scanner=name,
                metrics=cast(
                    list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]],
                    metrics,
                ),
            )
    return accumulators


def metrics_for_scanner(
    scanner: Scanner[Any],
) -> (
    Sequence[Metric | Mapping[str, Sequence[Metric]]]
    | Mapping[str, Sequence[Metric]]
    | None
):
    return cast(
        Sequence[Metric | Mapping[str, Sequence[Metric]]]
        | Mapping[str, Sequence[Metric]]
        | None,
        registry_info(scanner).metadata.get(SCANNER_METRICS, None),
    )


def as_score_value(value: JsonValue) -> Value:
    """Convert a JsonValue to a Score Value, preserving all scalar types."""
    if isinstance(value, list):
        return [
            v if isinstance(v, str | int | float | bool) else to_json_str_safe(v)
            for v in value
        ]
    elif isinstance(value, dict):
        return {
            k: v
            if isinstance(v, str | int | float | bool | None)
            else to_json_str_safe(v)
            for k, v in value.items()
        }
    elif isinstance(value, str | int | float | bool):
        return value
    else:
        raise AssertionError("None should not be passed to as_score_value")


def resultset_as_score_value(
    value: JsonValue,
) -> dict[str, int | bool | float | str | None]:
    """Project labeled results into a score dictionary, keeping the first label."""
    results = cast(list[dict[str, JsonValue]], value)
    scores: dict[str, int | bool | float | str | None] = {}
    for result in results:
        label = result.get("label")
        if label is None:
            raise RuntimeError(
                "Result sets used as scores must have labels for all items."
            )
        key = str(label)
        if key not in scores:
            item_value = result.get("value")
            scores[key] = (
                to_json_str_safe(item_value)
                if isinstance(item_value, list | dict)
                else item_value
            )
    return scores


def _numeric_score_value(value: JsonValue) -> Value:
    """Convert a JsonValue to a Score Value for metric computation.

    Filters out non-numeric values (strings, None, complex objects) from
    lists and dicts so that metric functions like mean() and stderr() only
    see values they can aggregate.
    """
    if isinstance(value, list):
        return [v for v in value if isinstance(v, int | float | bool)]
    elif isinstance(value, dict):
        return {k: v for k, v in value.items() if isinstance(v, int | float | bool)}
    elif isinstance(value, str | int | float | bool):
        return value
    else:
        raise AssertionError("None should not be passed to _numeric_score_value")
