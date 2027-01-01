"""Claude Code imports keep Claude Code's own message and call IDs."""

import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from inspect_ai.event import Event, ModelEvent, ToolEvent
from inspect_ai.model import ChatMessageTool
from inspect_scout import Transcript
from inspect_scout.sources import claude_code
from inspect_scout.sources._claude_code import message_ids, transcripts
from inspect_scout.sources._claude_code.events import process_parsed_events
from inspect_scout.sources._claude_code.message_ids import apply_source_ids
from inspect_swe._claude_code._events.models import BaseEvent, parse_events

from tests.sources.message_id_checks import assert_message_ids_consistent, ids

FIXTURES = Path(__file__).parent / "fixtures"


async def _import(name: str) -> list[Transcript]:
    return [t async for t in claude_code(path=FIXTURES / name)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture,messages,messages_from",
    [
        (
            "tool_call_conversation.jsonl",
            ["tool-001", "msg_assistant_010", "tool-003", "msg_assistant_011"],
            ["tool-004"],
        ),
        (
            # Spliced across a compaction: one source call per segment.
            "compaction_session.jsonl",
            [
                "compact-001",
                "msg_assistant_040",
                "compact-004",
                "compact-005",
                "msg_assistant_041",
            ],
            ["compact-002", "compact-006"],
        ),
    ],
)
async def test_ids_come_from_the_session_file(
    fixture: str, messages: list[str], messages_from: list[str]
) -> None:
    [transcript] = await _import(fixture)
    assert ids(transcript.messages) == messages
    assert transcript.messages_from == messages_from


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture",
    [
        "simple_conversation.jsonl",
        "tool_call_conversation.jsonl",
        "compaction_session.jsonl",
        "agent_session.jsonl",
        "clear_split_session.jsonl",
    ],
)
async def test_ids_agree_with_events(fixture: str) -> None:
    transcripts = await _import(fixture)
    assert transcripts
    for transcript in transcripts:
        assert_message_ids_consistent(transcript)


@pytest.mark.asyncio
async def test_merged_slug_sessions_record_each_sessions_call(
    tmp_path: Path,
) -> None:
    for name in ["slug_session_1.jsonl", "slug_session_2.jsonl"]:
        (tmp_path / name).write_text((FIXTURES / name).read_text())

    [merged] = [t async for t in claude_code(path=tmp_path)]

    assert merged.messages_from == ["s1-002", "s2-002"]
    assert_message_ids_consistent(merged)


def _lines(name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (FIXTURES / name).read_text().splitlines()]


async def _import_lines(path: Path, lines: list[dict[str, Any]]) -> Transcript:
    path.parent.mkdir()
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    [transcript] = [t async for t in claude_code(path=path)]
    return transcript


@pytest.mark.asyncio
async def test_repeated_tool_call_id_on_one_line_gets_two_ids(tmp_path: Path) -> None:
    lines = _lines("tool_call_conversation.jsonl")
    result = lines[2]
    assert result["uuid"] == "tool-003"
    result["message"]["content"].append(
        {**result["message"]["content"][0], "content": "A second result."}
    )

    transcript = await _import_lines(tmp_path / "session" / "session.jsonl", lines)

    assert ids(transcript.messages) == [
        "tool-001",
        "msg_assistant_010",
        "tool-003",
        "tool-003-1",
        "msg_assistant_011",
    ]
    assert_message_ids_consistent(transcript)


@pytest.mark.asyncio
async def test_user_line_dropped_by_compaction_lends_no_id(tmp_path: Path) -> None:
    first, reply = _lines("simple_conversation.jsonl")[:2]
    boundary = _lines("compaction_session.jsonl")[2]
    boundary.update(uuid="boundary", parentUuid="msg-001", sessionId=first["sessionId"])
    again = {**first, "uuid": "after-compact", "parentUuid": "boundary"}
    reply["parentUuid"] = "after-compact"

    transcript = await _import_lines(
        tmp_path / "session" / "session.jsonl", [first, boundary, again, reply]
    )

    assert ids(transcript.messages) == ["after-compact", "msg_assistant_001"]
    assert_message_ids_consistent(transcript)


@pytest.mark.asyncio
async def test_reply_without_message_id_takes_its_line_uuid(tmp_path: Path) -> None:
    lines = _lines("simple_conversation.jsonl")
    for line in lines:
        if line["type"] == "assistant":
            del line["message"]["id"]

    first = await _import_lines(tmp_path / "first" / "session.jsonl", lines)
    second = await _import_lines(tmp_path / "second" / "session.jsonl", lines)

    assert ids(first.messages) == ["msg-001", "msg-002", "msg-003", "msg-004"]
    assert first.messages_from == ["msg-004"]
    assert ids(second.messages) == ids(first.messages)
    assert_message_ids_consistent(first)


def _split_response_lines() -> list[dict[str, Any]]:
    """A response (`msg_assistant_010`) split in two by a user line."""
    prompt, response, result, final = _lines("tool_call_conversation.jsonl")
    text, tool_use = (
        response["message"]["content"][:2],
        response["message"]["content"][2:],
    )
    first = {**response, "uuid": "part-1", "message": {**response["message"]}}
    first["message"]["content"] = text
    second = {**response, "uuid": "part-2", "message": {**response["message"]}}
    second["message"]["content"] = tool_use
    between = {
        **prompt,
        "uuid": "between",
        "parentUuid": "part-1",
        "message": {"role": "user", "content": "go on"},
    }
    second["parentUuid"] = "between"
    result["parentUuid"] = "part-2"
    return [prompt, first, between, second, result, final]


@pytest.mark.asyncio
async def test_response_split_by_another_line_gets_distinct_ids(
    tmp_path: Path,
) -> None:
    transcript = await _import_lines(
        tmp_path / "session" / "session.jsonl", _split_response_lines()
    )

    message_ids = ids(transcript.messages)
    split = message_ids.pop(3)
    assert message_ids == [
        "tool-001",
        "msg_assistant_010",
        "between",
        "tool-003",
        "msg_assistant_011",
    ]
    assert split is not None and split.startswith("msg_assistant_010.")
    assert transcript.messages[3].metadata == transcript.messages[1].metadata
    assert_message_ids_consistent(transcript)


@pytest.mark.asyncio
async def test_split_response_id_gives_way_to_a_reply_with_that_id(
    tmp_path: Path,
) -> None:
    lines = _split_response_lines()
    split = ids(
        (await _import_lines(tmp_path / "first" / "session.jsonl", lines)).messages
    )[3]
    assert split is not None
    lines[-1]["message"]["id"] = split

    transcript = await _import_lines(tmp_path / "second" / "session.jsonl", lines)

    assert ids(transcript.messages) == [
        "tool-001",
        "msg_assistant_010",
        "between",
        f"{split}.1",
        "tool-003",
        split,
    ]
    assert_message_ids_consistent(transcript)


def _split_reply(lines: list[dict[str, Any]], index: int) -> list[dict[str, Any]]:
    """Split the one-text-block reply at `index` in two around a user line."""
    reply = lines[index]
    text = reply["message"]["content"][0]["text"]
    first, second = (
        {
            **reply,
            "uuid": f"{reply['uuid']}-{part}",
            "message": {**reply["message"], "content": [{"type": "text", "text": t}]},
        }
        for part, t in (("a", text[:20]), ("b", text[20:]))
    )
    user = next(line for line in lines if line["type"] == "user")
    between = {
        **user,
        "uuid": f"{reply['uuid']}-between",
        "parentUuid": first["uuid"],
        "message": {"role": "user", "content": "go on"},
    }
    second["parentUuid"] = between["uuid"]
    for line in lines[index + 1 :]:
        if line.get("parentUuid") == reply["uuid"]:
            line["parentUuid"] = second["uuid"]
    return [*lines[:index], first, between, second, *lines[index + 1 :]]


AGENT = "a7e501"


def _agent_session_lines() -> list[dict[str, Any]]:
    """`agent_session.jsonl`, with a hex agent ID so its Task agent loads."""
    session = _lines("agent_session.jsonl")
    session[2]["message"]["content"][0]["content"][1]["text"] = f"agentId: {AGENT}"
    session[2]["toolUseResult"]["agentId"] = AGENT
    return session


async def _reply_ids(
    directory: Path, files: dict[str, list[dict[str, Any]]]
) -> dict[str, str | None]:
    """Import a directory's sessions as one transcript; map call uuids to reply IDs."""
    directory.mkdir()
    for name, lines in files.items():
        (directory / f"{name}.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in lines)
        )
    [transcript] = [t async for t in claude_code(path=directory)]
    assert_message_ids_consistent(transcript)
    return {
        e.uuid: e.output.message.id
        for e in transcript.events
        if isinstance(e, ModelEvent) and e.output.choices and e.uuid
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("split_in_agent", [False, True])
async def test_split_response_id_gives_way_to_a_real_id_across_agents(
    tmp_path: Path, split_in_agent: bool
) -> None:
    session = _agent_session_lines()
    agent = _lines("agent-atest01.jsonl")
    # One side splits its final reply; the other's real reply ID will equal
    # the second fragment's edit ID.
    if split_in_agent:
        agent, real = _split_reply(agent, 3), session[3]
        split = "sidechain-004-b"
    else:
        session, real = _split_reply(session, 3), agent[1]
        split = "agent-004-b"
    files = {"session": session, f"agent-{AGENT}": agent}
    edit = (await _reply_ids(tmp_path / "first", files))[split]
    assert edit is not None
    real["message"]["id"] = edit

    replies = await _reply_ids(tmp_path / "second", files)

    assert replies[real["uuid"]] == edit
    assert replies[split] == f"{edit}.1"


@pytest.mark.asyncio
@pytest.mark.parametrize("split_in_first", [True, False])
async def test_split_response_id_gives_way_to_a_real_id_across_merged_sessions(
    tmp_path: Path, split_in_first: bool
) -> None:
    plan = _lines("slug_session_1.jsonl")
    execute = _lines("slug_session_2.jsonl")
    if split_in_first:
        plan, real, split = _split_reply(plan, 1), execute[1], "s1-002-b"
    else:
        execute, real, split = _split_reply(execute, 1), plan[1], "s2-002-b"
    files = {"plan": plan, "execute": execute}
    edit = (await _reply_ids(tmp_path / "first", files))[split]
    assert edit is not None
    real["message"]["id"] = edit

    replies = await _reply_ids(tmp_path / "second", files)

    assert replies[real["uuid"]] == edit
    assert replies[split] == f"{edit}.1"


@pytest.mark.asyncio
async def test_copies_of_a_split_response_share_its_edit_id(tmp_path: Path) -> None:
    # A resumed session repeats the earlier session's lines, split reply included.
    plan = _split_reply(_lines("slug_session_1.jsonl"), 1)
    execute = _lines("slug_session_2.jsonl")
    resumed = [{**line, "sessionId": execute[0]["sessionId"]} for line in plan]
    directory = tmp_path / "project"
    directory.mkdir()
    for name, lines in {"plan": plan, "execute": resumed + execute}.items():
        (directory / f"{name}.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in lines)
        )

    [transcript] = [t async for t in claude_code(path=directory)]

    copies = [
        e.output.message.id
        for e in transcript.events
        if isinstance(e, ModelEvent) and e.output.choices and e.uuid == "s1-002-b"
    ]
    assert len(copies) == 2
    assert copies[0] == copies[1] != "msg_s1_001"


def _chain(*lines: dict[str, Any]) -> list[dict[str, Any]]:
    """The lines as one session, each the child of the one before."""
    session = {key: lines[0][key] for key in ("sessionId", "slug")}
    return [
        {**line, **session, "parentUuid": parent["uuid"] if parent else None}
        for line, parent in zip(lines, [None, *lines], strict=False)
    ]


def _two_tool_calls() -> list[dict[str, Any]]:
    """A prompt, a reply that calls two tools, and a line for each result."""
    prompt, reply, first, _ = _lines("tool_call_conversation.jsonl")
    call = reply["message"]["content"][-1]
    reply["message"]["content"].append({**call, "id": "toolu_second"})
    [result] = first["message"]["content"]
    second = {
        **first,
        "uuid": "second-result",
        "message": {
            "role": "user",
            "content": [{**result, "tool_use_id": "toolu_second", "content": ""}],
        },
    }
    return [prompt, reply, first, second]


@pytest.mark.asyncio
@pytest.mark.parametrize("compacted", [True, False])
@pytest.mark.parametrize(
    "lines,results",
    [
        pytest.param(
            _two_tool_calls(),
            {"tool-003": "toolu_read_001", "second-result": "toolu_second"},
            id="parallel_calls",
        ),
        pytest.param(
            _agent_session_lines()[:3], {"agent-003": "toolu_task_001"}, id="agent"
        ),
        # the session stopped while the second tool ran: it has no result
        pytest.param(
            _two_tool_calls()[:3], {"tool-003": "toolu_read_001"}, id="no_result"
        ),
    ],
)
async def test_tool_results_that_no_later_call_saw_are_kept(
    tmp_path: Path,
    lines: list[dict[str, Any]],
    results: dict[str, str],
    compacted: bool,
) -> None:
    after = _lines("compaction_session.jsonl")[2:] if compacted else []

    transcript = await _import_lines(
        tmp_path / "session" / "session.jsonl", _chain(*lines, *after)
    )

    before = transcript.messages[: 2 + len(results)]
    assert [m.role for m in before] == ["user", "assistant"] + ["tool"] * len(results)
    assert {m.id: m.tool_call_id for m in before if m.role == "tool"} == results
    assert ids(transcript.messages[len(before) :]) == (
        ["compact-004", "compact-005", "msg_assistant_041"] if compacted else []
    )
    assert results == {
        e.message_id: e.id
        for e in transcript.events
        if isinstance(e, ToolEvent) and e.message_id
    }
    assert_message_ids_consistent(transcript)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lines",
    [
        pytest.param(_lines("tool_call_conversation.jsonl")[:3], id="tool"),
        pytest.param(_agent_session_lines()[:3], id="agent"),
    ],
)
async def test_reused_call_id_gets_the_result_of_its_own_call(
    tmp_path: Path, lines: list[dict[str, Any]]
) -> None:
    prompt, reply, result = lines
    [block] = result["message"]["content"]
    again = {
        **reply,
        "uuid": "reply-again",
        "timestamp": "2027-01-01T00:00:00.000Z",
        "message": {**reply["message"], "id": "msg_again"},
    }
    failed = {
        **result,
        "uuid": "result-again",
        "timestamp": "2027-01-01T00:00:01.000Z",
        "message": {
            "role": "user",
            "content": [{**block, "content": "exit 1", "is_error": True}],
        },
    }

    transcript = await _import_lines(
        tmp_path / "session" / "session.jsonl",
        _chain(prompt, reply, result, again, failed),
    )

    last = transcript.messages[-1]
    assert isinstance(last, ChatMessageTool)
    # no error: the converter's own message for a failed call has none
    assert (last.id, last.text, last.error) == ("result-again", "exit 1", None)
    assert_message_ids_consistent(transcript)


@pytest.mark.asyncio
async def test_hash_ids_of_tool_results_agree_with_their_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unpaired(conversation: Sequence[BaseEvent], events: Any) -> None:
        raise message_ids.UnpairedModelEventsError("unpaired")

    monkeypatch.setattr(message_ids, "apply_source_ids", unpaired)

    transcript = await _import_lines(
        tmp_path / "session" / "session.jsonl", _chain(*_two_tool_calls()[:3])
    )

    [event, unanswered] = [e for e in transcript.events if isinstance(e, ToolEvent)]
    assert event.message_id is not None
    assert ids(transcript.messages)[2:] == [event.message_id]
    assert unanswered.message_id is None


@pytest.mark.asyncio
async def test_unpaired_session_gets_hash_ids_and_the_import_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Two unrelated sessions in one directory; pairing fails for "broken".
    lines = _lines("simple_conversation.jsonl")
    for session in ("broken", "ok"):
        copy = [{**line, "sessionId": session, "slug": session} for line in lines]
        (tmp_path / f"{session}.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in copy)
        )

    async def drop_first_model_event(
        events: Sequence[BaseEvent],
        project_dir: Path | None = None,
        max_depth: int = 5,
        session_file: Path | None = None,
    ) -> AsyncIterator[Event]:
        dropped = session_file is None or session_file.name != "broken.jsonl"
        async for event in process_parsed_events(
            events, project_dir, max_depth, session_file
        ):
            if not dropped and isinstance(event, ModelEvent):
                dropped = True
                continue
            yield event

    monkeypatch.setattr(transcripts, "process_parsed_events", drop_first_model_event)
    with caplog.at_level("WARNING"):
        imported = {t.transcript_id: t async for t in claude_code(path=tmp_path)}

    assert set(imported) == {"broken", "ok"}
    line_uuids = {line["uuid"] for line in lines}
    assert {m.id for m in imported["ok"].messages} & line_uuids
    assert not {m.id for m in imported["broken"].messages} & line_uuids
    assert "session broken" in caplog.text
    assert "content-hash IDs instead" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["sub-agent", "session"])
async def test_unpaired_conversation_gets_hash_ids_and_others_keep_source_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken: str,
) -> None:
    # The session's lines are "agent-*"; its sub-agent's are "sidechain-*".
    prefix = {"sub-agent": "sidechain-", "session": "agent-"}[broken]
    real = message_ids.apply_source_ids

    def apply_source_ids(conversation: Sequence[BaseEvent], events: Any) -> None:
        if conversation and str(conversation[0].uuid).startswith(prefix):
            raise message_ids.UnpairedModelEventsError("unpaired")
        real(conversation, events)

    monkeypatch.setattr(message_ids, "apply_source_ids", apply_source_ids)
    files = {
        "session": _agent_session_lines(),
        f"agent-{AGENT}": _lines("agent-atest01.jsonl"),
    }
    with caplog.at_level("WARNING"):
        replies = await _reply_ids(tmp_path / "project", files)

    assert "content-hash IDs instead" in caplog.text
    # Paired model events take their line's uuid; unpaired ones keep their own.
    assert any(c.startswith("agent-") for c in replies) is (broken != "session")
    assert any(c.startswith("sidechain-") for c in replies) is (broken != "sub-agent")


@pytest.mark.asyncio
async def test_unpaired_model_events_are_an_error() -> None:
    lines = parse_events(_lines("simple_conversation.jsonl"))
    events: list[Event] = [e async for e in process_parsed_events(lines)]
    first_call = next(i for i, e in enumerate(events) if isinstance(e, ModelEvent))
    del events[first_call]

    with pytest.raises(RuntimeError, match="1 model events from 2 assistant lines"):
        apply_source_ids(lines, events)
