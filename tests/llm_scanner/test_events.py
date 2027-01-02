"""Tests for llm_scanner(events=...): events shown to the judge as [E#] entries."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from inspect_ai.event import (
    Event,
    InfoEvent,
    ModelEvent,
    SampleLimitEvent,
    ScoreEditEvent,
    ScoreEvent,
    ToolEvent,
)
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.scorer import Score, ScoreEdit
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_scout import llm_scanner, multi_scanner, scan, transcripts_from
from inspect_scout._grep_scanner._event import event_as_str
from inspect_scout._llm_scanner._events import place_events
from inspect_scout._scanner.scanner import Scanner, config_for_scanner
from inspect_scout._transcript.handle import SpooledTranscriptHandle
from inspect_scout._transcript.types import Transcript, TranscriptContent
from inspect_scout._transcript.util import filter_transcript

from tests.llm_scanner.test_streaming import (
    _recording_model,
    _scan,
    _spooled_handle_for,
    _spy_on_load,
)
from tests.transcript.fixtures_agentic import (
    _model_event,
    _span_begin,
    _span_end,
    agentic_events,
)

_T0 = datetime(2026, 1, 1)
_LOGS = Path(__file__).parent.parent / "recorder" / "logs"


def _at(second: int) -> datetime:
    return _T0 + timedelta(seconds=second)


def _model(second: int, output_id: str) -> ModelEvent:
    return ModelEvent(
        timestamp=_at(second),
        model="mockllm/model",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(
            model="mockllm/model",
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(id=output_id, content="")
                )
            ],
        ),
    )


def _tool(second: int, message_id: str) -> ToolEvent:
    return ToolEvent(
        timestamp=_at(second),
        id=f"call-{message_id}",
        function="add",
        arguments={},
        message_id=message_id,
    )


def _info(second: int, text: str) -> InfoEvent:
    return InfoEvent(timestamp=_at(second), uuid=f"info-{second}", data=text)


def _score(second: int, *, intermediate: bool = False) -> ScoreEvent:
    return ScoreEvent(
        timestamp=_at(second),
        uuid=f"score-{second}",
        scorer="match",
        score=Score(value="C", answer="4", explanation="The answer is 4."),
        target="4",
        intermediate=intermediate,
    )


_SCORE_EDIT = ScoreEditEvent(
    timestamp=_at(12),
    uuid="score-edit-12",
    score_name="match",
    edit=ScoreEdit(value="I", explanation=None),
)
_LIMIT = SampleLimitEvent(
    timestamp=_at(13), uuid="limit-13", type="token", message="Token limit exceeded"
)


def _react_transcript() -> Transcript:
    """A sample whose agent rewrote its last turn and ran a sub-agent.

    Neither the sub-agent's model call nor the last one names a message in the
    thread.
    """
    messages: list[ChatMessage] = [
        ChatMessageUser(id="u1", content="What is 2+2?"),
        ChatMessageAssistant(id="a1", content="Adding."),
        ChatMessageTool(id="t1", content="4"),
        ChatMessageAssistant(id="a2", content="Checking."),
        ChatMessageAssistant(id="a3-rewritten", content="4"),
    ]
    events: list[Event] = [
        _info(1, "before the first turn"),
        _model(2, "a1"),
        _tool(3, "t1"),
        _info(4, "after the tool"),
        _model(5, "sub-agent-turn"),
        _info(6, "in the sub-agent"),
        _model(7, "a2"),
        _score(8, intermediate=True),
        _model(9, "a3"),
        _score(10),
        _SCORE_EDIT,
        _LIMIT,
    ]
    return Transcript(transcript_id="t", messages=messages, events=events)


_ALL_SHOWN: list[Any] = ["info", "score", "score_edit", "sample_limit"]
_ALL_SHOWN_HEADERS = [
    "[E1] INFO:",
    "[M1] USER:",
    "[M2] ASSISTANT:",
    "[M3] TOOL:",
    "[E2] INFO:",
    "[E3] INFO:",
    "[M4] ASSISTANT:",
    "[E4] SCORE (match): value=C target=4 intermediate",
    "[M5] ASSISTANT:",
    "[E5] SCORE (match): value=C target=4",
    "[E6] SCORE EDIT (match):",
    "[E7] LIMIT (token): Token limit exceeded",
]


def _headers(prompt: str) -> list[str]:
    return re.findall(r"^\[[ME]\d+\].*$", prompt, flags=re.MULTILINE)


@pytest.mark.anyio
@pytest.mark.parametrize("streamed", [False, True], ids=["loaded", "streamed"])
async def test_events_are_placed_after_the_message_that_preceded_them(
    streamed: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[str] = []
    scan_fn = llm_scanner(
        question="Is the score justified?",
        answer="boolean",
        events=_ALL_SHOWN,
        model=_recording_model(recorded),
    )
    load_calls = _spy_on_load(monkeypatch, SpooledTranscriptHandle)
    transcript = _react_transcript()

    await _scan(
        scan_fn, _spooled_handle_for(transcript, tmp_path) if streamed else transcript
    )

    assert not load_calls
    assert [_headers(prompt) for prompt in recorded] == [_ALL_SHOWN_HEADERS]


@pytest.mark.anyio
async def test_only_the_named_events_are_shown() -> None:
    recorded: list[str] = []
    scan_fn = llm_scanner(
        question="Is the score justified?",
        answer="boolean",
        events=["score"],
        model=_recording_model(recorded),
    )

    await _scan(scan_fn, _react_transcript())

    assert [h for h in _headers(recorded[0]) if h.startswith("[E")] == [
        "[E1] SCORE (match): value=C target=4 intermediate",
        "[E2] SCORE (match): value=C target=4",
    ]


@pytest.mark.anyio
async def test_a_cited_event_entry_is_an_event_reference() -> None:
    prompts: list[str] = []

    def cite_the_score(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        prompts.append("\n".join(m.text for m in input))
        return ModelOutput.from_content(
            "mockllm/model", "[E2] follows from [M5].\n\nANSWER: yes"
        )

    scan_fn = llm_scanner(
        question="Is the score justified?",
        answer="boolean",
        events=["score"],
        nonce="3f9a1c7e",
        model=get_model("mockllm/model", custom_outputs=cite_the_score, memoize=False),
    )

    result = await _scan(scan_fn, _react_transcript())

    assert "[E2] (3f9a1c7e) SCORE (match): value=C target=4\n" in prompts[0]
    assert [(r.type, r.cite, r.id) for r in result.references] == [
        ("event", "[E2]", "score-10"),
        ("message", "[M5]", "a3-rewritten"),
    ]


@pytest.mark.parametrize(
    ("thread", "events", "expected"),
    [
        pytest.param(
            ["a1", "t1", "t2"],
            [_model(1, "a1"), _tool(2, "t2"), _tool(3, "t1"), _info(4, "")],
            ["a1", "t1", "t2", "info-4"],
            id="parallel-results-recorded-out-of-order",
        ),
        pytest.param(
            ["a1", "t1", "a2", "sub-agent"],
            [_model(1, "a1"), _model(2, "sub-agent"), _tool(3, "t1"), _info(4, "")],
            ["a1", "t1", "info-4", "a2", "sub-agent"],
            id="back-from-a-sub-agent",
        ),
        pytest.param(
            ["a1", "t1", "t2", "a2", "sub-agent"],
            [
                _model(1, "a1"),
                _model(2, "sub-agent"),
                _tool(3, "t2"),
                _tool(4, "t1"),
                _info(5, ""),
            ],
            ["a1", "t1", "t2", "info-5", "a2", "sub-agent"],
            id="back-to-parallel-results",
        ),
        pytest.param(
            ["a1", "t1", "outer", "t2", "inner"],
            [
                _model(1, "a1"),
                _model(2, "outer"),
                _model(3, "inner"),
                _tool(4, "t2"),
                _tool(5, "t1"),
                _info(6, ""),
            ],
            ["a1", "t1", "info-6", "outer", "t2", "inner"],
            id="back-through-nested-sub-agents",
        ),
    ],
)
def test_an_event_follows_the_last_result_of_the_turn(
    thread: list[str], events: list[Event], expected: list[str]
) -> None:
    messages: list[ChatMessage] = [ChatMessageUser(id=id, content="") for id in thread]

    assert [m.id for m in place_events(messages, events, ["info"])] == expected


def _without_messages() -> Transcript:
    """An agent with sub-agents and a model-graded score, as its events alone.

    The main agent takes its last turn after the sub-agents have run.
    """
    events = agentic_events()
    for uuid, text in (("sub2-3", "in the sub-agent"), ("main-3", "in the agent")):
        turn = next(i for i, e in enumerate(events) if e.uuid == f"evt-{uuid}")
        events.insert(turn + 1, _info(turn, text))
    events += [
        _span_begin(
            span_id="scorers", name="scorers", span_type="scorers", parent_id=None
        ),
        _model_event(
            label="grader",
            system_prompt="GRADER",
            output_text="grader-output-1",
            span_id="scorers",
        ),
        _score(2).model_copy(update={"span_id": "scorers"}),
        _span_end(span_id="scorers"),
    ]
    return Transcript(transcript_id="t", events=events)


def _as_read_for(scan_fn: Scanner[Transcript], transcript: Transcript) -> Transcript:
    """What a scan gives the scanner: the content that the scanner asks for."""
    return filter_transcript(transcript, config_for_scanner(scan_fn).content)


def _outputs(prompts: list[str]) -> list[str]:
    return re.findall(r"[\w-]+-output(?:-\d)?", "\n".join(prompts))


@pytest.mark.anyio
@pytest.mark.parametrize("streamed", [False, True], ids=["loaded", "streamed"])
async def test_content_that_loads_events_shows_them_in_each_agents_thread(
    streamed: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = _without_messages()
    unmarked: list[str] = []
    await _scan(
        llm_scanner(
            question="Is the score justified?",
            answer="boolean",
            content=TranscriptContent(events="all"),
            model=_recording_model(unmarked),
        ),
        transcript,
    )
    recorded: list[str] = []
    scan_fn = llm_scanner(
        question="Is the score justified?",
        answer="boolean",
        content=TranscriptContent(events="all"),
        events="all",
        model=_recording_model(recorded),
    )
    read = _as_read_for(scan_fn, transcript)
    load_calls = _spy_on_load(monkeypatch, SpooledTranscriptHandle)

    await _scan(scan_fn, _spooled_handle_for(read, tmp_path) if streamed else read)

    assert not load_calls
    assert len(recorded) == 1
    assert "sub2-output-3" in _outputs(unmarked)
    assert _outputs(recorded) == _outputs(unmarked)
    assert re.search(r"main-output-3\s+\[E1\] INFO:\nin the agent", recorded[0])
    assert re.search(r"sub2-output-3\s+\[E2\] INFO:\nin the sub-agent", recorded[0])
    assert _headers(recorded[0])[-1] == "[E3] SCORE (match): value=C target=4"


@pytest.mark.anyio
@pytest.mark.parametrize("streamed", [False, True], ids=["loaded", "streamed"])
async def test_messages_that_content_leaves_out_do_not_come_back(
    streamed: bool, tmp_path: Path
) -> None:
    recorded: list[str] = []
    scan_fn = llm_scanner(
        question="Is the score justified?",
        answer="boolean",
        content=TranscriptContent(messages=["system"]),
        events=["score"],
        model=_recording_model(recorded),
    )
    read = _as_read_for(scan_fn, _react_transcript())

    await _scan(scan_fn, _spooled_handle_for(read, tmp_path) if streamed else read)

    assert _headers(recorded[0]) == [
        "[E1] SCORE (match): value=C target=4 intermediate",
        "[E2] SCORE (match): value=C target=4",
    ]


def test_a_panel_can_show_every_event() -> None:
    multi_scanner(
        llm_scanner(question="Is it?", answer="boolean", events="all"), epochs=2
    )


@pytest.mark.anyio
@pytest.mark.parametrize("streamed", [False, True], ids=["loaded", "streamed"])
async def test_events_are_shown_when_the_model_was_never_called(
    streamed: bool, tmp_path: Path
) -> None:
    recorded: list[str] = []
    scan_fn = llm_scanner(
        question="Is the score justified?",
        answer="boolean",
        content=TranscriptContent(events="all"),
        events="all",
        model=_recording_model(recorded),
    )
    transcript = Transcript(transcript_id="t", events=[_info(1, "setup"), _score(2)])

    await _scan(
        scan_fn, _spooled_handle_for(transcript, tmp_path) if streamed else transcript
    )

    assert [_headers(prompt) for prompt in recorded] == [
        ["[E1] INFO:", "[E2] SCORE (match): value=C target=4"]
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("streamed", [False, True], ids=["loaded", "streamed"])
async def test_without_events_the_messages_are_scanned(
    streamed: bool, tmp_path: Path
) -> None:
    recorded: list[str] = []
    scan_fn = llm_scanner(
        question="Is the score justified?",
        answer="boolean",
        content=TranscriptContent(events="all"),
        events=["score"],
        model=_recording_model(recorded),
    )
    transcript = Transcript(
        transcript_id="t", messages=[ChatMessageUser(content="What is 2+2?")]
    )

    await _scan(
        scan_fn, _spooled_handle_for(transcript, tmp_path) if streamed else transcript
    )

    assert [_headers(prompt) for prompt in recorded] == [["[M1] USER:"]]


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"events": ["scroe"]}, id="unknown-name"),
        pytest.param({"events": "score"}, id="bare-string"),
        pytest.param({"events": ["model"]}, id="the-thread-itself"),
        pytest.param({"events": ["score"], "timeline": "agent"}, id="timeline"),
        pytest.param(
            {"events": ["score"], "content": TranscriptContent(timeline=True)},
            id="content-timeline",
        ),
    ],
)
def test_events_that_cannot_be_shown_are_refused(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="events"):
        llm_scanner(question="Is the score justified?", answer="boolean", **kwargs)


def test_a_scan_of_a_log_shows_its_score(tmp_path: Path) -> None:
    recorded: list[str] = []

    scan(
        scanners=[
            llm_scanner(
                question="Is the score justified?",
                answer="boolean",
                events=["score"],
                name="justified",
            )
        ],
        transcripts=transcripts_from(str(_LOGS)),
        scans=str(tmp_path),
        limit=1,
        max_processes=1,
        model=_recording_model(recorded),
        display="none",
    )

    assert re.search(r"^\[E1\] SCORE \(", recorded[0], flags=re.MULTILINE)
    assert recorded[0].index("[E1] SCORE (") > recorded[0].index("[M1] ")


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        pytest.param(
            _score(1, intermediate=True),
            "SCORE (match): value=C target=4 intermediate\n"
            "Answer: 4\nExplanation: The answer is 4.\n",
            id="score",
        ),
        pytest.param(
            ScoreEvent(
                timestamp=_at(1),
                scorer="match",
                score=Score(value=float("nan"), reason="grader_failed"),
            ),
            "SCORE (match): value=nan\nReason: grader_failed\n",
            id="score-that-failed",
        ),
        pytest.param(
            _SCORE_EDIT,
            "SCORE EDIT (match):\nValue: I\nExplanation: (cleared)\n",
            id="score-edit",
        ),
        pytest.param(_LIMIT, "LIMIT (token): Token limit exceeded\n", id="limit"),
    ],
)
def test_event_as_str(event: Event, expected: str) -> None:
    assert event_as_str(event) == expected
