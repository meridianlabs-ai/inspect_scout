"""Tests for multi_scanner: one llm_scanner run as a panel of models and epochs."""

import json
from collections.abc import Awaitable, Callable
from functools import wraps
from pathlib import Path
from typing import Any

import anyio
import pytest
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.registry import registry_log_name, registry_params
from inspect_ai.event import ModelEvent, Timeline, TimelineEvent, TimelineSpan
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageUser,
    GenerateConfig,
    Model,
    ModelOutput,
    get_model,
)
from inspect_scout import (
    AnswerMultiLabel,
    AnswerSpec,
    AnswerStructured,
    RefusalError,
    Result,
    ResultReducer,
    Scanner,
    llm_scanner,
    multi_scanner,
    scan,
    scanner,
    transcripts_db,
)
from inspect_scout._scanner.scanner import config_for_scanner, scanner_create
from inspect_scout._scanresults import scan_results_df
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript, TranscriptContent
from pydantic import BaseModel

from tests.helpers import temp_active_scans_store

LOGS_DIR = Path(__file__).parents[2] / "examples" / "scanner" / "logs"
TRANSCRIPT = Transcript(
    transcript_id="t",
    messages=[ChatMessageUser(content="hi"), ChatMessageAssistant(content="hello")],
)
LONG_TRANSCRIPT = Transcript(
    transcript_id="long",
    messages=[
        message
        for _ in range(40)
        for message in (
            ChatMessageUser(content="word " * 300),
            ChatMessageAssistant(content="word " * 300),
        )
    ],
)
"""Too long for a context window of 8000, so the scanner splits it into segments."""


_REFUSES = ModelOutput.from_content("mockllm", "", stop_reason="content_filter")


def _judge(
    name: str,
    *answers: str | ModelOutput | Exception,
    log: list[tuple[str, str]] | None = None,
) -> Model:
    """A mock model scripted per call; the last entry repeats.

    A string answers with it, explained as `<name>-<call>`. With `log`, each
    call records when it starts and ends.
    """
    calls = 0

    async def output(*args: Any) -> ModelOutput:
        nonlocal calls
        call, calls = calls, calls + 1
        if log is not None:
            log.append(("start", name))
            await anyio.sleep(0.01)
            log.append(("end", name))
        answer = answers[min(call, len(answers) - 1)]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, ModelOutput):
            return answer
        return ModelOutput.from_content(
            f"mockllm/{name}", f"{name}-{call}\n\nANSWER: {answer}"
        )

    return get_model(f"mockllm/{name}", custom_outputs=output, memoize=False)


def _boolean() -> Scanner[Transcript]:
    return llm_scanner(question="Is it?", answer="boolean")


@pytest.mark.asyncio
async def test_panel_of_models_and_epochs() -> None:
    panel_scanner = multi_scanner(
        _boolean(),
        model=[_judge("a", "yes", "yes"), _judge("b", "no", "yes")],
        epochs=2,
    )
    result = await panel_scanner(TRANSCRIPT)

    assert isinstance(result, Result)
    assert result.value is True
    assert result.explanation == (
        "[Member 1]\na-0\n\n[Member 2]\na-1\n\n[Member 3]\nb-0\n\n[Member 4]\nb-1"
    )
    assert result.metadata is not None
    assert result.metadata["stop_reason"] == "stop"
    panel = result.metadata["panel"]
    assert panel["votes"] == [True, True, False, True]
    assert panel["size"] == 4
    assert panel["failures"] == []
    assert panel["reducer"] == "majority"
    assert panel["winner"] == 0
    assert [(m["model"], m["epoch"]) for m in panel["members"]] == [
        ("mockllm/a", 0),
        ("mockllm/a", 1),
        ("mockllm/b", 0),
        ("mockllm/b", 1),
    ]
    assert panel["members"][2]["result"]["explanation"] == "b-0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reducer", "value", "winner"),
    [
        pytest.param(None, None, None, id="default_majority_has_no_winner"),
        pytest.param("mode", True, 0, id="mode_takes_first"),
        pytest.param("any", True, None, id="computed_value_has_no_winner"),
        pytest.param("all", False, None, id="all_needs_every_member"),
    ],
)
async def test_two_members_disagree(
    reducer: str | None, value: bool | None, winner: int | None
) -> None:
    result = await multi_scanner(
        _boolean(), model=[_judge("a", "yes"), _judge("b", "no")], reducer=reducer
    )(TRANSCRIPT)

    assert isinstance(result, Result) and result.metadata is not None
    assert result.value == value
    assert result.metadata["panel"].get("winner") == winner
    # Only a winning member's own metadata is carried onto the result.
    assert ("stop_reason" in result.metadata) == (winner is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "true_score", "false_score"),
    [
        pytest.param("yes", 1.0, 0.0, id="yes_scores_high"),
        pytest.param("yes", 0.0, 1.0, id="yes_scores_low"),
        pytest.param("no", -2.0, 3.0, id="no_scores_high"),
    ],
)
@pytest.mark.parametrize(
    "segment_reducer",
    [
        pytest.param(None, id="segments_any"),
        pytest.param(ResultReducer.majority, id="segments_majority"),
        pytest.param(ResultReducer.mode, id="segments_mode"),
        pytest.param(ResultReducer.last, id="segments_last"),
    ],
)
async def test_any_panel_of_scored_booleans_survives_a_later_any(
    answer: str,
    true_score: float,
    false_score: float,
    segment_reducer: Callable[[list[Result]], Awaitable[Result]] | None,
) -> None:
    result = await multi_scanner(
        llm_scanner(
            question="Is it?",
            answer="boolean",
            model=_judge("j", answer),
            context_window=8000,
            reducer=segment_reducer,
            value_to_float=lambda value: true_score if value else false_score,
        ),
        epochs=2,
        reducer="any",
    )(LONG_TRANSCRIPT)
    assert isinstance(result, Result)
    expected = (true_score, "Yes") if answer == "yes" else (false_score, "No")
    assert (result.value, result.answer) == expected

    reduced = await ResultReducer.any([result])

    assert (reduced.value, reduced.answer) == expected


@pytest.mark.asyncio
async def test_all_panel_says_yes_when_every_member_does() -> None:
    result = await multi_scanner(
        _boolean(), model=[_judge("a", "yes"), _judge("b", "yes")], reducer="all"
    )(TRANSCRIPT)

    assert isinstance(result, Result) and result.metadata is not None
    assert (result.value, result.answer) == (True, "Yes")
    assert result.metadata["panel"]["reducer"] == "all"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "true_score", "false_score"),
    [
        pytest.param("yes", 1.0, 0.0, id="yes_scores_high"),
        pytest.param("yes", 0.0, 1.0, id="yes_scores_low"),
        pytest.param("no", -2.0, 3.0, id="no_scores_high"),
    ],
)
@pytest.mark.parametrize(
    "segment_reducer",
    [
        pytest.param(ResultReducer.all, id="segments_all"),
        pytest.param(ResultReducer.majority, id="segments_majority"),
        pytest.param(ResultReducer.mode, id="segments_mode"),
        pytest.param(ResultReducer.last, id="segments_last"),
    ],
)
async def test_all_panel_keeps_scored_booleans(
    answer: str,
    true_score: float,
    false_score: float,
    segment_reducer: Callable[[list[Result]], Awaitable[Result]],
) -> None:
    result = await multi_scanner(
        llm_scanner(
            question="Is it?",
            answer="boolean",
            model=_judge("j", answer),
            context_window=8000,
            reducer=segment_reducer,
            value_to_float=lambda value: true_score if value else false_score,
        ),
        epochs=2,
        reducer="all",
    )(LONG_TRANSCRIPT)
    assert isinstance(result, Result)
    expected = (true_score, "Yes") if answer == "yes" else (false_score, "No")
    assert (result.value, result.answer) == expected

    reduced = await ResultReducer.all([result])

    assert (reduced.value, reduced.answer) == expected


@pytest.mark.asyncio
async def test_reducer_function_gets_one_result_per_member() -> None:
    seen: list[list[Any]] = []

    async def keep_all(results: list[Result]) -> Result:
        seen.append([r.value for r in results])
        return Result(value="kept", metadata={"mine": 1})

    result = await multi_scanner(
        _boolean(), model=[_judge("a", "yes"), _judge("b", "no")], reducer=keep_all
    )(TRANSCRIPT)

    assert isinstance(result, Result) and result.metadata is not None
    assert seen == [[True, False]]
    assert result.value == "kept"
    assert result.metadata["mine"] == 1
    assert result.metadata["panel"]["reducer"].endswith("keep_all")
    assert "winner" not in result.metadata["panel"]


@pytest.mark.asyncio
async def test_epochs_are_cached_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path))

    async def explanations(scanner_: Scanner[Transcript]) -> list[str]:
        result = await scanner_(TRANSCRIPT)
        assert isinstance(result, Result) and result.metadata is not None
        return [m["result"]["explanation"] for m in result.metadata["panel"]["members"]]

    model = _judge("cached", "yes")
    cached = llm_scanner(question="Is it?", answer="boolean", cache=True)

    solo = await llm_scanner(
        question="Is it?", answer="boolean", cache=True, model=model
    )(TRANSCRIPT)
    assert isinstance(solo, Result) and solo.explanation == "cached-0"

    # The first epoch reuses the scanner's own cache entry, the others each
    # make one call, and a second panel makes none.
    for _ in range(2):
        assert await explanations(multi_scanner(cached, model=model, epochs=3)) == [
            "cached-0",
            "cached-1",
            "cached-2",
        ]

    # A model listed twice does not share entries with itself.
    twice = _judge("twice", "yes")
    assert sorted(
        await explanations(multi_scanner(cached, model=[twice, twice], epochs=2))
    ) == ["twice-0", "twice-1", "twice-2", "twice-3"]


@pytest.mark.parametrize(
    "cache_set_on", ["scan", "panel_model", "scan_model", "role_model"]
)
def test_epochs_are_cached_separately_when_the_scanner_does_not_set_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache_set_on: str
) -> None:
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path / "cache"))
    cache = GenerateConfig(cache=True)
    judge = _judge("ambient", "yes")
    member = _boolean()
    panel_model: Model | None = judge
    scan_args: dict[str, Any] = {"model": "mockllm/model"}
    if cache_set_on == "scan":
        scan_args["model_config"] = cache
    else:
        judge.config = cache
    if cache_set_on == "scan_model":
        panel_model, scan_args["model"] = None, judge
    if cache_set_on == "role_model":
        # The role replaces the model the scanner names.
        member = llm_scanner(
            question="Is it?", answer="boolean", model="mockllm/x", model_role="j"
        )
        panel_model, scan_args["model_roles"] = None, {"j": judge}

    @scanner(name="ambient_panel", messages="all")
    def ambient_panel() -> Scanner[Transcript]:
        return multi_scanner(member, model=panel_model, epochs=3)

    with temp_active_scans_store():
        status = scan(
            scanners=[ambient_panel()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(tmp_path / "scans"),
            limit=1,
            max_processes=1,
            display="none",
            **scan_args,
        )
    row = scan_results_df(status.location).scanners["ambient_panel"].iloc[0]
    members = json.loads(row["metadata"])["panel"]["members"]
    assert [(m["model"], m["result"]["explanation"]) for m in members] == [
        ("mockllm/ambient", "ambient-0"),
        ("mockllm/ambient", "ambient-1"),
        ("mockllm/ambient", "ambient-2"),
    ]


def test_epochs_synthesize_segments_separately_when_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path / "cache"))
    db_path = tmp_path / "db"

    async def insert() -> None:
        async with transcripts_db(str(db_path)) as db:
            await db.insert(
                [
                    Transcript(
                        transcript_id="long",
                        source_type="test",
                        source_id="source",
                        source_uri="test://long",
                        messages=[
                            ChatMessageUser(content="word " * 200) for _ in range(2)
                        ],
                    )
                ]
            )

    anyio.run(insert)

    # Every segment gets the same answer, so each repetition sends the same
    # synthesis prompt to the scan's model.
    judge = get_model(
        "mockllm/judge",
        custom_outputs=lambda *args: ModelOutput.from_content(
            "mockllm/judge", "ANSWER: correct"
        ),
        memoize=False,
    )
    member = llm_scanner(question="Which?", answer="string", context_window=300)

    @scanner(name="segmented_panel", messages="all")
    def segmented_panel() -> Scanner[Transcript]:
        return multi_scanner(member, model=judge, epochs=3, reducer="mode")

    with temp_active_scans_store():
        status = scan(
            scanners=[segmented_panel()],
            transcripts=transcripts_from(str(db_path)),
            scans=str(tmp_path / "scans"),
            max_processes=1,
            display="none",
            model=_judge("synthesis", "correct"),
            model_config=GenerateConfig(cache=True),
        )
    row = scan_results_df(status.location).scanners["segmented_panel"].iloc[0]
    members = json.loads(row["metadata"])["panel"]["members"]
    assert [m["result"]["explanation"] for m in members] == [
        "synthesis-0",
        "synthesis-1",
        "synthesis-2",
    ]


@pytest.mark.asyncio
async def test_member_without_a_value_is_a_failure_that_still_counts() -> None:
    unparsed = ModelOutput.from_content("mockllm/b", "I cannot say.")
    result = await multi_scanner(
        llm_scanner(question="Which?", answer=["one", "two"]),
        model=[_judge("a", "A"), _judge("b", unparsed)],
    )(TRANSCRIPT)

    assert isinstance(result, Result) and result.metadata is not None
    assert result.value is None
    assert result.metadata["panel"]["votes"] == ["A", None]
    assert result.metadata["panel"]["failures"] == [
        {"index": 1, "reason": "stop", "explanation": "I cannot say.", "refusal": False}
    ]


@pytest.mark.asyncio
async def test_first_epoch_of_each_model_runs_before_its_others() -> None:
    log: list[tuple[str, str]] = []
    await multi_scanner(
        _boolean(),
        model=[_judge("a", "yes", log=log), _judge("b", "yes", log=log)],
        epochs=3,
    )(TRANSCRIPT)

    # Models run together: both first epochs start before either ends.
    assert log[:2] == [("start", "a"), ("start", "b")]
    for name in ("a", "b"):
        events = [event for event, model in log if model == name]
        assert events == ["start", "end", "start", "start", "end", "end"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("contain_failures", "error"),
    [
        pytest.param(False, RuntimeError("boom"), id="fails_fast_by_default"),
        pytest.param(True, PrerequisiteError("missing"), id="prerequisite_is_fatal"),
    ],
)
async def test_failure_that_is_not_contained(
    contain_failures: bool, error: Exception
) -> None:
    with pytest.raises(type(error), match=str(error)):
        await multi_scanner(
            _boolean(),
            model=[_judge("a", "yes"), _judge("b", error)],
            contain_failures=contain_failures,
        )(TRANSCRIPT)


@pytest.mark.asyncio
async def test_contained_failure_is_a_vote_for_no_value() -> None:
    result = await multi_scanner(
        _boolean(),
        model=[_judge("a", "yes"), _judge("b", _REFUSES), _judge("c", "yes")],
        contain_failures=True,
    )(TRANSCRIPT)

    assert isinstance(result, Result) and result.metadata is not None
    panel = result.metadata["panel"]
    assert result.value is True
    assert panel["votes"] == [True, None, True]
    assert [(f["index"], f["refusal"]) for f in panel["failures"]] == [(1, True)]
    assert panel["members"][1]["error"]["refusal"] is True
    assert "result" not in panel["members"][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failures", "raised"),
    [
        pytest.param([_REFUSES, _REFUSES], RefusalError, id="all_refused"),
        pytest.param([_REFUSES, ValueError("bad")], ValueError, id="first_other_error"),
    ],
)
async def test_contained_failures_raise_when_every_member_fails(
    failures: list[ModelOutput | Exception], raised: type[Exception]
) -> None:
    with pytest.raises(raised):
        await multi_scanner(
            _boolean(),
            model=[_judge(f"m{i}", failure) for i, failure in enumerate(failures)],
            contain_failures=True,
        )(TRANSCRIPT)


def _span(span_id: str) -> TimelineSpan:
    event = ModelEvent.model_construct(
        event="model",
        uuid=span_id,
        model="mockllm",
        input=[ChatMessageUser(content="hi")],
        output=ModelOutput.from_content("mockllm", "hello"),
        role="assistant",
    )
    return TimelineSpan(
        id=span_id,
        name=span_id,
        span_type="agent",
        content=[TimelineEvent.model_construct(type="event", event=event)],
    )


@pytest.mark.asyncio
async def test_built_in_reducer_refuses_resultsets_at_scan_time() -> None:
    """A transcript with several spans gives a result per span, which only shows at scan time."""
    root = TimelineSpan(
        id="root", name="root", span_type=None, content=[_span("s1"), _span("s2")]
    )
    transcript = Transcript(
        transcript_id="t",
        timelines=[Timeline(name="Default", description="", root=root)],
    )
    with pytest.raises(RuntimeError, match="resultset"):
        await multi_scanner(_boolean(), model=_judge("a", "yes"))(transcript)


class _Finding(BaseModel):
    note: str


def _wraps_scan() -> Scanner[Transcript]:
    inner = _boolean()

    @wraps(inner)
    async def scan_(transcript: Transcript) -> Result:
        return Result(value=None)

    return scan_


@pytest.mark.parametrize(
    ("build", "error", "match"),
    [
        pytest.param(
            lambda: multi_scanner(_wraps_scan()),
            TypeError,
            "created by llm_scanner",
            id="scanner_adds_logic",
        ),
        pytest.param(
            lambda: multi_scanner(_boolean(), model="a", model_role="judges"),
            ValueError,
            "not both",
            id="model_and_role",
        ),
        pytest.param(
            lambda: multi_scanner(_boolean(), epochs=0),
            ValueError,
            "at least 1",
            id="no_epochs",
        ),
        pytest.param(
            lambda: multi_scanner(_boolean(), model=[]),
            ValueError,
            "at least one model",
            id="no_models",
        ),
        pytest.param(
            lambda: multi_scanner(
                llm_scanner(question="q", answer="boolean", model="a"), model="b"
            ),
            ValueError,
            "sets its own model",
            id="member_has_model",
        ),
        pytest.param(
            lambda: multi_scanner(
                llm_scanner(question="q", answer="boolean", model_role="a"), model="b"
            ),
            ValueError,
            "sets its own model",
            id="member_has_model_role",
        ),
        pytest.param(
            lambda: multi_scanner(llm_scanner(question="q", answer="string")),
            ValueError,
            "no default reducer",
            id="string_answer_needs_reducer",
        ),
        pytest.param(
            lambda: multi_scanner(_boolean(), reducer="last"),
            ValueError,
            "not one of",
            id="unknown_reducer",
        ),
        pytest.param(
            lambda: multi_scanner(_boolean(), reducer="mean"),
            ValueError,
            "does not fit",
            id="reducer_does_not_fit_answer",
        ),
        pytest.param(
            lambda: multi_scanner(
                llm_scanner(question="q", answer="numeric"), reducer="all"
            ),
            ValueError,
            "does not fit",
            id="all_does_not_fit_numeric",
        ),
        pytest.param(
            lambda: multi_scanner(
                llm_scanner(question="q", answer="boolean", timeline="target"),
                reducer="majority",
            ),
            ValueError,
            "several results",
            id="timeline_argument",
        ),
        pytest.param(
            lambda: multi_scanner(
                llm_scanner(
                    question="q",
                    answer="boolean",
                    content=TranscriptContent(timeline="all"),
                )
            ),
            ValueError,
            "several results",
            id="timeline_content_default_reducer",
        ),
        pytest.param(
            lambda: multi_scanner(
                llm_scanner(question="q", answer=AnswerStructured(type=list[_Finding])),
                reducer="mode",
            ),
            ValueError,
            "several results",
            id="list_answer",
        ),
    ],
)
def test_refused_at_construction(
    build: Callable[[], Scanner[Transcript]], error: type[Exception], match: str
) -> None:
    with pytest.raises(error, match=match):
        build()


@pytest.mark.parametrize(
    ("answer", "reducer"),
    [
        ("boolean", "majority"),
        ("numeric", "median"),
        (["A", "B"], "majority"),
        (AnswerMultiLabel(labels=["A", "B"]), "union"),
    ],
)
def test_default_reducer_and_name(answer: AnswerSpec, reducer: str) -> None:
    panel = multi_scanner(llm_scanner(question="q", answer=answer), name="judges")
    assert registry_params(panel)["reducer"] == reducer
    assert registry_log_name(panel) == "inspect_scout/judges"


def test_reducer_function_and_value_to_float_lift_refusals() -> None:
    multi_scanner(
        llm_scanner(question="q", answer="boolean", timeline="target"),
        reducer=ResultReducer.last,
    )
    multi_scanner(
        llm_scanner(question="q", answer=["A", "B"], value_to_float=lambda _: 1.0),
        reducer="mean",
    )


@scanner(messages=["assistant"])
def _assistant_only() -> Scanner[Transcript]:
    return _boolean()


def test_panel_scans_what_its_scanner_scans() -> None:
    @scanner(messages=["user"])
    def outer() -> Scanner[Transcript]:
        return multi_scanner(_assistant_only())

    @scanner(messages="all")
    def wraps_timeline_panel() -> Scanner[Transcript]:
        return multi_scanner(
            llm_scanner(question="q", answer="boolean", timeline="target"),
            reducer=ResultReducer.last,
        )

    assert config_for_scanner(multi_scanner(_assistant_only())).content.messages == [
        "assistant"
    ]
    assert config_for_scanner(outer()).content.messages == ["user"]
    assert config_for_scanner(wraps_timeline_panel()).content.timeline is not None


def test_bare_panel_cannot_be_created_again_from_its_record() -> None:
    panel = multi_scanner(_boolean(), name="bare_panel")
    with pytest.raises(PrerequisiteError, match="@scanner function of your own"):
        scanner_create(registry_log_name(panel), registry_params(panel))


@scanner(messages="all")
def role_panel() -> Scanner[Transcript]:
    return multi_scanner(_assistant_only(), model_role="judges")


@pytest.mark.parametrize(
    ("roles", "models"),
    [
        pytest.param(
            {"judges": [_judge("a", "yes"), _judge("b", "yes")]},
            ["mockllm/a", "mockllm/b"],
            id="role_bound_to_a_list",
        ),
        pytest.param(None, ["mockllm/model"], id="unbound_role_uses_scan_model"),
    ],
)
def test_model_role_in_a_scan(
    tmp_path: Path, roles: dict[str, list[Model]] | None, models: list[str]
) -> None:
    with temp_active_scans_store():
        status = scan(
            scanners=[role_panel()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(tmp_path),
            limit=1,
            max_processes=1,
            model="mockllm/model",
            model_args={
                "custom_outputs": [
                    ModelOutput.from_content("mockllm/model", "ANSWER: yes")
                ]
            },
            model_roles=roles,
            display="none",
        )
    assert status.complete and not status.errors

    row = scan_results_df(status.location).scanners["role_panel"].iloc[0]
    assert bool(row["value"]) is True
    panel = json.loads(row["metadata"])["panel"]
    assert [m["model"] for m in panel["members"]] == models
