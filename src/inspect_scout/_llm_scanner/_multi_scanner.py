"""Run one `llm_scanner` as a panel of several models and repetitions."""

import traceback
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import Any, Literal, NamedTuple, cast

from inspect_ai._util._async import tg_collect
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import CachePolicy, Model, get_model
from inspect_ai.model._generate_config import active_generate_config
from inspect_ai.model._model import model_roles

from .._scanner.loader import Loader
from .._scanner.result import Result, as_resultset
from .._scanner.scanner import (
    SCANNER_CONTENT_ATTR,
    SCANNER_NAME_ATTR,
    SCANNER_TIMELINE_NEEDED_ATTR,
    Scanner,
    config_for_scanner,
)
from .._scanner.scanner import scanner as scanner_decorator
from .._transcript.types import EventType, MessageType, Transcript
from .._util.refusal import RefusalError
from ._llm_scanner import llm_scanner, llm_scanner_args
from ._reducer import (
    PANEL_REDUCERS,
    _merge_explanations,
    _merge_references,
    is_resultset_answer,
)
from .types import AnswerMultiLabel, AnswerSpec

# The built-in reducers that fit each kind of answer, the default first.
_REDUCERS_FOR = {
    "boolean": ("majority", "mode", "any"),
    "numeric": ("median", "mean", "max", "min", "majority", "mode"),
    "labels": ("majority", "mode"),
    "multi_label": ("union", "intersection", "majority", "mode"),
}


class _Member(NamedTuple):
    scan: Scanner[Transcript]
    model: str | Model | None
    epoch: int


def multi_scanner(
    scanner: Scanner[Transcript],
    *,
    model: str | Model | Sequence[str | Model] | None = None,
    model_role: str | None = None,
    epochs: int = 1,
    reducer: str | Callable[[list[Result]], Awaitable[Result]] | None = None,
    contain_failures: bool = False,
    name: str | None = None,
) -> Scanner[Transcript]:
    """Run one `llm_scanner` as a panel of several models and repetitions.

    The panel has one member per model per epoch. Each member is the given
    scanner rebuilt with that model, so every member asks the same question.
    Members run concurrently and their results are consolidated into one
    result, with each member's own result kept in ``metadata["panel"]``.

    Each member costs what the scanner costs on its own, so a transcript
    costs ``len(models) * epochs`` scans.

    Args:
        scanner: The scanner to run. It must come from `llm_scanner()`,
            either directly or returned unchanged by your own `@scanner`
            function. A scanner that adds logic around `llm_scanner` is
            refused: put that logic around `multi_scanner` instead.
        model: Model or models for the panel. If neither `model` nor
            `model_role` is given, the panel uses the scanner's own model
            (by default the scan's model). A model name gets the same
            configuration as `llm_scanner(model=...)`, which does not include
            the scan's `model_base_url` or `model_args`: pass `Model`
            instances when those matter.
        model_role: Take the panel's models from a model role, which the scan
            binds (e.g. `scan(model_roles={"judges": ["openai/gpt-5",
            "anthropic/claude-opus-5"]})`). If the role is bound to a list of
            models, the panel has one member per model. If the scan does not
            bind the role, the panel uses the scan's model.
        epochs: Number of times to run each model. With caching on, each
            repetition is cached separately. Repetitions of a model wait for
            its first run, so that they can read the prompt cache it writes.
        reducer: How to consolidate the members' results: the name of a
            `ResultReducer` method (``"majority"``, ``"mode"``, ``"mean"``,
            ``"median"``, ``"max"``, ``"min"``, ``"union"``,
            ``"intersection"`` or ``"any"``) or your own reducer function.
            Defaults to ``"majority"`` for boolean and label answers,
            ``"median"`` for numeric answers and ``"union"`` for multi-label
            answers; other answers need a reducer. Each member first reduces
            its own transcript segments with the scanner's `reducer`; this one
            then consolidates one result per member. A scanner that reads
            timelines or answers with a list of results needs a reducer.
        contain_failures: By default a member that raises fails the scan of
            that transcript. Pass True to record a failed member as a vote
            for no value and consolidate the rest; the scan of the transcript
            then fails only if every member fails. Contained failures are
            recorded in ``metadata["panel"]`` only, not as scan errors.
        name: Scanner name.
            Use this to assign a name when passing ``multi_scanner()``
            directly to ``scan()`` rather than delegating to it from another
            scanner.

    Returns:
        A ``Scanner`` whose result is the panel's consolidated result.
        ``metadata["panel"]`` records the ``votes``, ``size``, ``failures``,
        ``members`` (model, epoch and result or error of each), ``reducer``
        and, for ``"majority"`` and ``"mode"``, the ``winner``.

    Raises:
        TypeError: If `scanner` did not come from `llm_scanner()`.
        ValueError: If the arguments conflict with each other or with the
            scanner.
    """
    args = llm_scanner_args(scanner)
    if args is None:
        raise TypeError(
            "multi_scanner() requires a scanner created by llm_scanner(), either "
            "directly or returned unchanged from a @scanner function. To add "
            "logic of your own, wrap multi_scanner() rather than llm_scanner()."
        )
    if model is not None and model_role is not None:
        raise ValueError("multi_scanner() takes model or model_role, not both.")
    if epochs < 1:
        raise ValueError(f"multi_scanner() epochs must be at least 1, got {epochs}.")
    if (model is not None or model_role is not None) and (
        args["model"] is not None or args["model_role"] is not None
    ):
        raise ValueError(
            "The scanner passed to multi_scanner() sets its own model or "
            "model_role, which the panel's would replace. Set it in one place."
        )
    models: list[str | Model | None] = (
        [args["model"]]
        if model is None
        else [model]
        if isinstance(model, str | Model)
        else list(model)
    )
    if not models:
        raise ValueError("multi_scanner() model must name at least one model.")

    config = config_for_scanner(scanner)
    reducer_name = _resolve_reducer(
        reducer,
        answer=args["answer"],
        checks_answer=args["value_to_float"] is None,
        resultsets=config.content.timeline is not None
        or is_resultset_answer(args["answer"]),
    )

    async def scan(transcript: Transcript) -> Result:
        # Members are built here because a role's models, and whether the scan
        # itself turns caching on, are only known while a scan is running.
        panel_models: Sequence[str | Model | None]
        if model_role is None:
            panel_models = models
        else:
            bound = model_roles().get(model_role)
            panel_models = bound if isinstance(bound, list) else [bound]
        # A model listed more than once would share cache entries with itself,
        # so its later appearances are numbered on from the earlier ones.
        listed: Counter[str] = Counter()
        groups: list[list[_Member]] = []
        for m in panel_models:
            first = epochs * listed[str(m)]
            listed[str(m)] += 1
            groups.append(
                [
                    _Member(
                        scan=llm_scanner(
                            **{
                                **args,
                                "model": m,
                                "cache": _repetition_cache(
                                    args["cache"], m, args["model_role"], first + e
                                ),
                            }
                        ),
                        model=m,
                        epoch=e,
                    )
                    for e in range(epochs)
                ]
            )

        async def run(member: _Member) -> Result | Exception:
            try:
                result = await member.scan(transcript)
            except Exception as ex:
                if not contain_failures or isinstance(ex, PrerequisiteError):
                    raise
                return ex
            return as_resultset(result) if isinstance(result, list) else result

        async def run_model(group: list[_Member]) -> list[Result | Exception]:
            # The first epoch writes the prompt cache that the others read.
            first = await run(group[0])
            return [first] + await tg_collect([partial(run, m) for m in group[1:]])

        outcomes = [
            outcome
            for group in await tg_collect([partial(run_model, g) for g in groups])
            for outcome in group
        ]

        errors = [o for o in outcomes if isinstance(o, Exception)]
        if len(errors) == len(outcomes):
            raise next(
                (e for e in errors if not isinstance(e, RefusalError)), errors[0]
            )
        results = [o if isinstance(o, Result) else Result(value=None) for o in outcomes]

        if callable(reducer):
            result = await reducer(results)
            winner, metadata = None, result.metadata
        else:
            if any(r.type == "resultset" for r in results):
                raise RuntimeError(
                    f"multi_scanner() reducer '{reducer_name}' cannot consolidate "
                    "members that returned several results (a resultset). Pass a "
                    "reducer function instead."
                )
            reduced = PANEL_REDUCERS[reducer_name](results)
            winner = reduced.winner
            result = Result(
                value=reduced.value,
                answer=reduced.answer,
                explanation=_merge_explanations(results, heading="Member"),
                references=_merge_references(results),
            )
            metadata = results[winner].metadata if winner is not None else None

        members = [member for group in groups for member in group]
        panel = _panel(
            members, args["model_role"], outcomes, results, reducer_name, winner
        )
        return result.model_copy(
            update={"metadata": {**(metadata or {}), "panel": panel}}
        )

    # What the scanner declared on its scan function has to reach a @scanner
    # function that returns this panel, as it would one that returns the scanner.
    for attr in (SCANNER_CONTENT_ATTR, SCANNER_TIMELINE_NEEDED_ATTR):
        if hasattr(scanner, attr):
            setattr(scan, attr, getattr(scanner, attr))
    if name is not None:
        setattr(scan, SCANNER_NAME_ATTR, name)

    created = False

    def factory(**params: Any) -> Scanner[Transcript]:
        # Resume looks a scanner up by name and calls its factory again. That
        # cannot rebuild this panel, and the name may be another panel's.
        nonlocal created
        if created:
            raise PrerequisiteError(
                "A multi_scanner() passed directly to scan() cannot be created "
                "again from the scan's record (as resuming a scan does). Return "
                "it from a @scanner function of your own instead."
            )
        created = True
        return scan

    # The decorator takes lists where the config holds any sequence.
    content = config.content
    decorated = scanner_decorator(
        name=name or "multi_scanner",
        loader=cast(Loader[Transcript], config.loader),
        messages=cast("list[MessageType] | Literal['all'] | None", content.messages),
        events=cast("list[EventType] | Literal['all'] | None", content.events),
        timeline=cast("list[EventType] | Literal['all'] | None", content.timeline),
        metadata=content.metadata,
    )(factory)
    return decorated(
        model=None if model is None else [str(m) for m in models],
        model_role=model_role,
        epochs=epochs,
        reducer=reducer_name,
        contain_failures=contain_failures,
    )


def _resolve_reducer(
    reducer: str | Callable[[list[Result]], Awaitable[Result]] | None,
    *,
    answer: AnswerSpec,
    checks_answer: bool,
    resultsets: bool,
) -> str:
    """Validate the reducer against the member's answer and return its name."""
    if callable(reducer):
        return str(getattr(reducer, "__qualname__", repr(reducer)))
    if resultsets:
        raise ValueError(
            "The scanner passed to multi_scanner() can return several results per "
            "transcript (it reads timelines or answers with a list), which the "
            "built-in reducers cannot consolidate. Pass a reducer function."
        )

    kind = _answer_kind(answer)
    fitting = _REDUCERS_FOR.get(kind)
    if reducer is None:
        if fitting is None:
            raise ValueError(
                f"multi_scanner() has no default reducer for a {kind} answer. "
                "Pass a reducer."
            )
        return fitting[0]
    if reducer not in PANEL_REDUCERS:
        raise ValueError(
            f"multi_scanner() reducer '{reducer}' is not one of "
            f"{', '.join(PANEL_REDUCERS)}. Pass one of those or a reducer function."
        )
    if checks_answer and fitting is not None and reducer not in fitting:
        raise ValueError(
            f"multi_scanner() reducer '{reducer}' does not fit the scanner's "
            f"{kind} answer. Use one of {', '.join(fitting)}, or a reducer function."
        )
    return reducer


def _answer_kind(answer: AnswerSpec) -> str:
    if isinstance(answer, str):
        return answer
    if isinstance(answer, AnswerMultiLabel):
        return "multi_label"
    if isinstance(answer, list):
        return "labels"
    return "structured"


def _repetition_cache(
    cache: bool | CachePolicy | None,
    model: str | Model | None,
    model_role: str | None,
    repetition: int,
) -> bool | CachePolicy | None:
    """Give each repetition of a model after the first its own cache entries.

    The first keeps the scanner's own cache key, so a panel reuses what the
    scanner cached on its own and what a smaller `epochs` cached.
    """
    if repetition == 0:
        return cache
    if cache is None:
        # The scanner leaves caching to the scan's or the model's configuration.
        cache = active_generate_config().cache
        # A model given by name has no configuration of its own to look at,
        # unless the scanner's role replaces it.
        if cache is None and (model_role is not None or not isinstance(model, str)):
            cache = get_model(model, role=model_role).config.cache
    if not cache:
        return cache
    policy = CachePolicy() if cache is True else cache
    return policy.model_copy(
        update={
            "scopes": {**policy.scopes, "multi_scanner_repetition": str(repetition)}
        }
    )


def _panel(
    members: list[_Member],
    model_role: str | None,
    outcomes: list[Result | Exception],
    results: list[Result],
    reducer: str,
    winner: int | None,
) -> dict[str, Any]:
    """The record of the panel: inspect_ai's keys plus members, reducer and winner."""
    failures: list[dict[str, Any]] = []
    member_records: list[dict[str, Any]] = []
    for index, (member, outcome) in enumerate(zip(members, outcomes, strict=True)):
        # A name given as a string is recorded as given: resolving it can fail,
        # and that failure belongs to the member, which has already had it.
        model = member.model
        record: dict[str, Any] = {
            "model": model
            if isinstance(model, str)
            else str(get_model(role=model_role) if model is None else model),
            "epoch": member.epoch,
        }
        if isinstance(outcome, Exception):
            refusal = isinstance(outcome, RefusalError)
            record["error"] = {
                "error": str(outcome),
                "traceback": "".join(traceback.format_exception(outcome)),
                "refusal": refusal,
            }
            failures.append(
                {
                    "index": index,
                    "reason": str(outcome),
                    "explanation": None,
                    "refusal": refusal,
                }
            )
        else:
            record["result"] = outcome.model_dump(mode="json")
            if outcome.value is None:
                failures.append(
                    {
                        "index": index,
                        "reason": (outcome.metadata or {}).get("stop_reason"),
                        "explanation": outcome.explanation,
                        "refusal": False,
                    }
                )
        member_records.append(record)

    panel: dict[str, Any] = {
        "votes": [r.value for r in results],
        "size": len(results),
        "failures": failures,
        "members": member_records,
        "reducer": reducer,
    }
    if winner is not None:
        panel["winner"] = winner
    return panel
