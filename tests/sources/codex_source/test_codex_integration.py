"""Integration tests for the Codex CLI import source."""

import json
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from inspect_ai.event import (
    CompactionEvent,
    InfoEvent,
    ModelEvent,
    SpanBeginEvent,
    ToolEvent,
)
from inspect_ai.model import ChatMessageTool

from tests.sources.message_id_checks import (
    assert_message_ids_consistent,
    conversation,
    ids,
)

if TYPE_CHECKING:
    from inspect_scout import Transcript

TID1 = "0199aaaa-0000-7000-8000-000000000001"
TID2 = "0199aaaa-0000-7000-8000-000000000002"
TID3 = "0199aaaa-0000-7000-8000-000000000003"
TID4 = "0199aaaa-0000-7000-8000-000000000004"
TID4C = "0199aaaa-0000-7000-8000-000000000104"
TID5 = "0199aaaa-0000-7000-8000-000000000005"
TID6 = "0199aaaa-0000-7000-8000-000000000006"
TID7 = "0199aaaa-0000-7000-8000-000000000007"
TID8 = "0199aaaa-0000-7000-8000-000000000008"
TID8C = "0199aaaa-0000-7000-8000-000000000108"
TID9 = "0199aaaa-0000-7000-8000-000000000009"
TID10 = "0199aaaa-0000-7000-8000-000000000010"
TID10C = "0199aaaa-0000-7000-8000-000000000110"
TID11 = "0199aaaa-0000-7000-8000-000000000011"
TID11C = "0199aaaa-0000-7000-8000-000000000111"
LEGACY_TID = "0199aaaa-0000-7000-8000-00000000000a"


@pytest.fixture
def fixtures_dir() -> Path:
    return Path(__file__).parent / "fixtures"


def _fixture_file(thread_id: str) -> str:
    fixtures = Path(__file__).parent / "fixtures"
    matches = [f.name for f in fixtures.glob(f"rollout-*{thread_id}.jsonl")]
    assert len(matches) == 1
    return matches[0]


def _copy_fixtures(dest: Path, thread_ids: list[str]) -> Path:
    """Copy fixture files for the given thread ids into an isolated dir."""
    fixtures = Path(__file__).parent / "fixtures"
    dest.mkdir(parents=True, exist_ok=True)
    for tid in thread_ids:
        name = _fixture_file(tid)
        shutil.copy(fixtures / name, dest / name)
    return dest


async def _import_all(path: Path, **kwargs: Any) -> list["Transcript"]:
    from inspect_scout.sources import codex

    return [t async for t in codex(path=path, **kwargs)]


async def _import_one(path: Path, thread_id: str) -> "Transcript":
    transcripts = await _import_all(path, session_id=thread_id)
    assert len(transcripts) == 1
    return transcripts[0]


# ── basic sessions ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_simple_session(fixtures_dir: Path) -> None:
    t = await _import_one(fixtures_dir, TID1)

    assert t.transcript_id == TID1
    assert t.source_id == TID1
    assert t.source_type == "codex_cli"
    assert t.agent == "codex-cli"
    assert t.model == "gpt-5.1-codex"
    assert t.task_set == "/home/user/testproj"
    assert t.task_id == TID1
    assert t.total_tokens == 120
    # one model response, from its first item to its last
    assert t.total_time == 1.0
    assert t.date is not None and t.date.startswith("2026-08-01T10:00:00")
    assert t.source_uri is not None and t.source_uri.endswith(f"#{TID1}")

    assert t.metadata["cwd"] == "/home/user/testproj"
    assert t.metadata["version"] == "0.146.1"
    assert t.metadata["source"] == "cli"
    assert t.metadata["gitBranch"] == "main"
    assert t.metadata["originator"] == "codex_cli_rs"

    # environment context (injected, so a system message) + user question +
    # assistant answer
    assert t.message_count == 3
    assert [m.role for m in t.messages] == ["system", "user", "assistant"]
    assert t.messages[1].text == "What is 2+2?"
    assert t.messages[2].text == "2+2 = 4."

    model_events = [e for e in t.events if isinstance(e, ModelEvent)]
    assert len(model_events) == 1
    # duplicate legacy user_message/agent_message events were not double-counted
    assert len([m for m in t.messages if m.text == "What is 2+2?"]) == 1


@pytest.mark.asyncio
async def test_tool_session(fixtures_dir: Path) -> None:
    t = await _import_one(fixtures_dir, TID2)

    assert t.total_tokens == 600
    model_events = [e for e in t.events if isinstance(e, ModelEvent)]
    assert len(model_events) == 3

    tool_events = [e for e in t.events if isinstance(e, ToolEvent)]
    assert [e.function for e in tool_events] == ["shell", "apply_patch"]
    assert tool_events[0].arguments == {"command": ["pytest", "-x"]}
    assert "FAILED tests/test_x.py" in str(tool_events[0].result)
    # custom tool call: freeform input surfaced as arguments + diff view
    assert "Begin Patch" in str(tool_events[1].arguments.get("input"))
    assert tool_events[1].view is not None

    # user, asst+call, tool, asst+call, tool, asst
    assert [m.role for m in t.messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ]


@pytest.mark.asyncio
async def test_compaction_session(fixtures_dir: Path) -> None:
    t = await _import_one(fixtures_dir, TID3)

    compactions = [e for e in t.events if isinstance(e, CompactionEvent)]
    assert len(compactions) == 1
    # the context's size at the last response, not the thread's running total
    assert compactions[0].tokens_before == 40100
    assert compactions[0].type == "summary"
    assert compactions[0].source == "codex_cli"

    # second model call saw the replacement history, not the raw history
    model_events = [e for e in t.events if isinstance(e, ModelEvent)]
    assert len(model_events) == 2
    assert [m.text for m in model_events[1].input] == [
        "first question",
        "Summary: user asked a first question and it was answered.",
        "second question",
    ]

    # span_messages(compaction="all") stitches across the boundary:
    # both pre- and post-compaction content present in transcript messages
    texts = [m.text for m in t.messages]
    assert "first answer" in texts
    assert "second answer" in texts

    assert t.total_tokens == 40100 + 1000


@pytest.mark.asyncio
async def test_compaction_keeps_post_compaction_messages(tmp_path: Path) -> None:
    """A changed system prompt after compaction remains in the root thread."""
    thread_id = "0199aaaa-0000-7000-8000-00000000000b"
    payloads: list[tuple[str, dict[str, Any]]] = [
        (
            "session_meta",
            {
                "id": thread_id,
                "timestamp": "2026-08-01T10:00:00Z",
                "cwd": "/home/user/testproj",
                "originator": "codex_cli_rs",
                "cli_version": "0.147.0",
                "source": "cli",
            },
        ),
        ("turn_context", {"cwd": "/home/user/testproj", "model": "gpt-5.6"}),
        (
            "response_item",
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "Original prompt"}],
            },
        ),
        (
            "response_item",
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Run a command"}],
            },
        ),
        (
            "response_item",
            {
                "type": "function_call",
                "name": "shell",
                "arguments": '{"command": ["true"]}',
                "call_id": "call_1",
            },
        ),
        (
            "response_item",
            {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "Command completed",
            },
        ),
        (
            "response_item",
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Pre-compaction"}],
                "phase": "final_answer",
            },
        ),
        (
            "compacted",
            {
                "message": "",
                "replacement_history": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Run a command"}],
                    },
                    {
                        "type": "compaction",
                        "id": "cmp_1",
                        "encrypted_content": "opaque",
                    },
                ],
            },
        ),
        (
            "response_item",
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "Refreshed prompt"}],
            },
        ),
        (
            "response_item",
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "After compaction"}],
            },
        ),
        (
            "response_item",
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Post-compaction"}],
                "phase": "final_answer",
            },
        ),
    ]
    _write_rollout(tmp_path, thread_id, payloads)

    transcript = await _import_one(tmp_path, thread_id)

    assert [
        message.text
        for message in transcript.messages
        if message.text in {"After compaction", "Post-compaction"}
    ] == ["After compaction", "Post-compaction"]


def _write_rollout(
    directory: Path, thread_id: str, payloads: list[tuple[str, dict[str, Any]]]
) -> None:
    """Write a rollout of (line type, payload) pairs, one second apart."""
    lines = [
        json.dumps(
            {
                "timestamp": f"2026-08-01T10:00:{index:02d}Z",
                "type": type_,
                "payload": payload,
            }
        )
        for index, (type_, payload) in enumerate(payloads)
    ]
    rollout = directory / f"rollout-2026-08-01T10-00-00-{thread_id}.jsonl"
    rollout.write_text("\n".join(lines) + "\n")


def _usage_record(total_tokens: int, response_id: str) -> dict[str, Any]:
    return {
        "response_id": response_id,
        "model": "gpt-5.6",
        "usage": {
            "input_tokens": total_tokens - 10,
            "output_tokens": 10,
            "total_tokens": total_tokens,
        },
    }


@pytest.mark.asyncio
async def test_compaction_call_counts_its_tokens_and_keeps_the_last_tool_output(
    tmp_path: Path,
) -> None:
    # A paginated thread records the usage of the call that compacts it. The
    # tool output before it is in no agent turn's input: the next turn sees
    # the compacted history.
    thread_id = "0199aaaa-0000-7000-8000-00000000000c"
    compaction_record = _usage_record(60, "resp_compact")
    _write_rollout(
        tmp_path,
        thread_id,
        [
            ("session_meta", {"id": thread_id, "history_mode": "paginated"}),
            (
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Run a command"}],
                },
            ),
            (
                "response_item",
                {
                    "type": "function_call",
                    "name": "shell",
                    "arguments": '{"command": ["true"]}',
                    "call_id": "call_1",
                },
            ),
            ("token_usage_record", _usage_record(100, "resp_1")),
            (
                "response_item",
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "Command completed",
                },
            ),
            ("token_usage_record", compaction_record),
            (
                "compacted",
                {
                    "message": "",
                    "replacement_history": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "Run a command"}
                            ],
                        },
                        {
                            "type": "compaction",
                            "id": "cmp_1",
                            "encrypted_content": "opaque",
                        },
                    ],
                    "compaction_response_id": "resp_compact",
                    "latest_token_usage_record": compaction_record,
                },
            ),
            (
                "response_item",
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Post-compaction"}],
                },
            ),
            ("token_usage_record", _usage_record(40, "resp_2")),
        ],
    )

    t = await _import_one(tmp_path, thread_id)

    assert t.total_tokens == 100 + 60 + 40
    # the compaction call is no assistant turn, and adds no message
    assert [(m.role, m.text) for m in t.messages] == [
        ("user", "Run a command"),
        ("assistant", ""),
        ("tool", "Command completed"),
        ("user", "Run a command"),
        ("user", ""),
        ("assistant", "Post-compaction"),
    ]
    assert_message_ids_consistent(t)


def _function_call(name: str, call_id: str) -> tuple[str, dict[str, Any]]:
    return (
        "response_item",
        {"type": "function_call", "name": name, "arguments": "{}", "call_id": call_id},
    )


def _function_output(
    call_id: str, output: str, **fields: str
) -> tuple[str, dict[str, Any]]:
    return (
        "response_item",
        {
            "type": "function_call_output",
            "call_id": call_id,
            "output": output,
            **fields,
        },
    )


@pytest.mark.parametrize("compacted", [True, False])
@pytest.mark.parametrize("function", ["shell", "spawn_agent"])
@pytest.mark.asyncio
async def test_tool_outputs_that_no_later_call_saw_are_kept(
    tmp_path: Path, function: str, compacted: bool
) -> None:
    thread_id = "0199aaaa-0000-7000-8000-00000000000c"
    after = [
        ("compacted", {"message": "Summary"}),
        _message("assistant", "Done"),
        ("token_usage_record", _usage_record(40, "resp_2")),
    ]
    _write_rollout(
        tmp_path,
        thread_id,
        [
            ("session_meta", {"id": thread_id, "history_mode": "paginated"}),
            _message("user", "Run them"),
            _function_call(function, "call_1"),
            _function_call(function, "call_2"),
            # the session stopped while this one ran: it has no output
            _function_call(function, "call_3"),
            ("token_usage_record", _usage_record(100, "resp_1")),
            _function_output("call_1", "first"),
            _function_output("call_2", "", id="fco_2"),
            *(after if compacted else []),
        ],
    )

    t = await _import_one(tmp_path, thread_id)

    results = {f"{thread_id}-6": "call_1", "fco_2": "call_2"}
    assert [(m.role, m.text) for m in t.messages] == [
        ("user", "Run them"),
        ("assistant", ""),
        ("tool", "first"),
        ("tool", ""),
        *([("user", "Summary"), ("assistant", "Done")] if compacted else []),
    ]
    assert {m.id: m.tool_call_id for m in t.messages if m.role == "tool"} == results
    assert results == {
        e.message_id: e.id
        for e in t.events
        if isinstance(e, ToolEvent) and e.message_id
    }
    assert_message_ids_consistent(t)


@pytest.mark.parametrize(
    "after_first_call,results",
    [
        pytest.param(
            [
                _function_output("call_0", "first"),
                _function_call("shell", "call_0"),
                ("token_usage_record", _usage_record(40, "resp_2")),
                _function_output("call_0", "second"),
            ],
            [("4", "first", None), ("7", "second", None)],
            id="reused_call_id",
        ),
        pytest.param(
            [("event_msg", {"type": "turn_aborted", "reason": "interrupted"})],
            [("call_0-aborted", "", "aborted: interrupted")],
            id="aborted",
        ),
    ],
)
@pytest.mark.asyncio
async def test_last_tool_output_has_the_id_of_its_own_message(
    tmp_path: Path,
    after_first_call: list[tuple[str, dict[str, Any]]],
    results: list[tuple[str, str, str | None]],
) -> None:
    thread_id = "0199aaaa-0000-7000-8000-00000000000c"
    _write_rollout(
        tmp_path,
        thread_id,
        [
            ("session_meta", {"id": thread_id, "history_mode": "paginated"}),
            _message("user", "Run it"),
            _function_call("shell", "call_0"),
            ("token_usage_record", _usage_record(100, "resp_1")),
            *after_first_call,
        ],
    )

    t = await _import_one(tmp_path, thread_id)

    assert [
        (m.id, m.text, m.error.message if m.error else None)
        for m in t.messages
        if isinstance(m, ChatMessageTool)
    ] == [(f"{thread_id}-{key}", text, error) for key, text, error in results]
    assert_message_ids_consistent(t)


@pytest.mark.asyncio
async def test_unanswered_call_a_fork_repeats_is_not_given_its_parents_result(
    tmp_path: Path,
) -> None:
    parent_id = "0199aaaa-0000-7000-8000-00000000000c"
    child_id = "0199aaaa-0000-7000-8000-00000000000d"
    calls = [
        _message("user", "Run them"),
        _function_call("spawn_agent", "call_spawn"),
        _function_call("shell", "call_shell"),
        ("token_usage_record", _usage_record(100, "resp_1")),
    ]
    _write_rollout(
        tmp_path,
        parent_id,
        [
            ("session_meta", {"id": parent_id, "history_mode": "paginated"}),
            *calls,
            _function_output("call_spawn", json.dumps({"agent_id": child_id})),
            _function_output("call_shell", "done", id="fco_parent"),
        ],
    )
    _write_rollout(
        tmp_path,
        child_id,
        [
            ("session_meta", {"id": child_id, "history_mode": "paginated"}),
            *calls,
            _message("assistant", "child"),
            ("token_usage_record", _usage_record(40, "resp_2")),
        ],
    )

    t = await _import_one(tmp_path, parent_id)

    assert {
        e.span_id: e.message_id
        for e in t.events
        if isinstance(e, ToolEvent) and e.id == "call_shell"
    } == {
        f"tool-{parent_id}-call_shell": "fco_parent",
        f"tool-{child_id}-call_shell": None,
    }


# ── sub-agents ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_spawn_agent_session(tmp_path: Path) -> None:
    session_dir = _copy_fixtures(tmp_path, [TID4, TID4C])
    transcripts = await _import_all(session_dir)

    # child thread is nested, not imported standalone
    assert len(transcripts) == 1
    t = transcripts[0]
    assert t.transcript_id == TID4

    agent_spans = [
        e for e in t.events if isinstance(e, SpanBeginEvent) and e.type == "agent"
    ]
    assert len(agent_spans) == 1
    assert agent_spans[0].name == "zippy"
    assert agent_spans[0].metadata is not None
    assert agent_spans[0].metadata["thread_id"] == TID4C

    # child model call present in events (nested), tokens summed across both
    model_events = [e for e in t.events if isinstance(e, ModelEvent)]
    child_models = [e for e in model_events if e.model == "gpt-5.1-codex-mini"]
    assert len(child_models) == 1
    assert t.total_tokens == 500 + 200 + 150

    # child conversation excluded from top-level messages
    texts = [m.text for m in t.messages]
    assert not any("3 modules: a, b, c" in text for text in texts)
    assert any("subagent found 3 modules" in text for text in texts)


@pytest.mark.asyncio
async def test_spawn_agent_child_found_anywhere_under_the_imported_directory(
    tmp_path: Path,
) -> None:
    """A copied tree need not be named sessions for a child to be found."""
    export = tmp_path / "export"
    _copy_fixtures(export / "2026" / "08" / "01", [TID4])
    _copy_fixtures(export / "2026" / "08" / "02", [TID4C])

    transcripts = await _import_all(export)

    assert [t.transcript_id for t in transcripts] == [TID4]
    assert transcripts[0].total_tokens == 500 + 200 + 150


@pytest.mark.asyncio
async def test_spawn_agent_child_found_in_archived_sessions(tmp_path: Path) -> None:
    """A spawned child archived after its parent still nests into the parent."""
    codex_home = tmp_path / "codex-home"
    _copy_fixtures(codex_home / "sessions" / "2026" / "08" / "01", [TID4])
    _copy_fixtures(codex_home / "archived_sessions" / "2026" / "08" / "01", [TID4C])

    transcripts = await _import_all(codex_home / "sessions")

    assert len(transcripts) == 1
    t = transcripts[0]
    assert t.transcript_id == TID4
    child_models = [
        e
        for e in t.events
        if isinstance(e, ModelEvent) and e.model == "gpt-5.1-codex-mini"
    ]
    assert len(child_models) == 1
    assert t.total_tokens == 500 + 200 + 150


@pytest.mark.asyncio
async def test_paginated_sub_agent_session(tmp_path: Path) -> None:
    transcripts = await _import_all(_copy_fixtures(tmp_path, [TID11, TID11C]))
    assert [t.transcript_id for t in transcripts] == [TID11]
    t = transcripts[0]

    (agent,) = [
        e for e in t.events if isinstance(e, SpanBeginEvent) and e.type == "agent"
    ]
    assert agent.name == "counter"
    assert agent.metadata == {
        "task_name": "counter",
        "thread_id": TID11C,
        "agent_path": "/root/counter",
    }

    # The sub-agent's rollout starts with a copy of its parent's history.
    # The transcript has those model calls once, from the parent.
    model_events = [e for e in t.events if isinstance(e, ModelEvent)]
    assert [(e.model, e.span_id == agent.id) for e in model_events] == [
        ("gpt-5.1-codex", False),
        ("gpt-5.1-codex-mini", True),
        ("gpt-5.1-codex-mini", True),
        ("gpt-5.1-codex", False),
        ("gpt-5.1-codex", False),
    ]
    assert t.total_tokens == 500 + 520 + 560 + 300 + 340

    # The copy is what the sub-agent's first call saw, followed by its task.
    task = model_events[1].input[-1]
    assert [m.role for m in model_events[1].input] == [
        "system",
        "system",
        "user",
        "assistant",
        # the parent's spawn call, which codex answers "aborted" in the copy
        "tool",
        "system",
        "user",
    ]
    # A message from another agent names its author, so it does not read as
    # the user's.
    assert task.text == "Agent message from /root:\nCount the lines in notes.txt."
    assert task.metadata == {"author": "/root", "recipient": "/root/counter"}

    # The sub-agent's reply reaches its parent as a message.
    assert [(m.role, m.text) for m in t.messages[-2:]] == [
        ("user", "Agent message from /root/counter:\nnotes.txt has 3 lines."),
        ("assistant", "notes.txt has 3 lines."),
    ]
    assert t.messages[-2].metadata == {"author": "/root/counter", "recipient": "/root"}


# ── reviews ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_review_run_is_one_transcript_holding_the_review(tmp_path: Path) -> None:
    # `codex exec review` writes two rollouts: a thread that hosts the review
    # and the thread that does it.
    transcripts = await _import_all(_copy_fixtures(tmp_path, [TID10, TID10C]))
    assert [t.transcript_id for t in transcripts] == [TID10]
    t = transcripts[0]

    (review,) = [
        e for e in t.events if isinstance(e, SpanBeginEvent) and e.type == "agent"
    ]
    assert review.name == "review"
    assert review.metadata == {"thread_id": TID10C}
    info_types = [
        e.data.get("type")
        for e in t.events
        if isinstance(e, InfoEvent) and isinstance(e.data, dict)
    ]
    assert info_types == ["entered_review_mode", "exited_review_mode"]

    # The hosting thread makes no model call, so the review is the
    # transcript's conversation.
    model_events = [e for e in t.events if isinstance(e, ModelEvent)]
    assert [e.span_id for e in model_events] == [review.id, review.id]
    assert [m.role for m in t.messages] == [
        "system",
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert t.messages[-1].text == "The patch is correct. No findings."
    assert t.messages_from == [model_events[-1].uuid]
    assert t.model == "gpt-5.1-codex"
    assert t.total_tokens == 1000 + 1300


@pytest.mark.asyncio
async def test_review_thread_imports_standalone_when_its_parent_is_not_imported(
    tmp_path: Path,
) -> None:
    # The parent's rollout is on disk and names the review, but this import
    # does not cover it, so no transcript would hold the review.
    sessions = tmp_path / "codex-home" / "sessions"
    _copy_fixtures(sessions / "2026" / "08" / "01", [TID10])
    review_day = _copy_fixtures(sessions / "2026" / "08" / "02", [TID10C])

    transcripts = await _import_all(review_day)
    assert [t.transcript_id for t in transcripts] == [TID10C]

    transcripts = await _import_all(sessions)
    assert [t.transcript_id for t in transcripts] == [TID10]


@pytest.mark.asyncio
async def test_review_host_has_the_conversation_of_each_review_it_can_find(
    tmp_path: Path,
) -> None:
    # A thread that hosted two reviews. The first reviewing thread's rollout
    # is gone.
    session_dir = _copy_fixtures(tmp_path, [TID10, TID10C])
    host = session_dir / _fixture_file(TID10)
    meta, *rest = host.read_text().splitlines()
    lost_review = [
        json.dumps(
            {
                "timestamp": "2026-08-01T10:09:00.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "thread_id": thread_id,
                    "item": {"type": item_type, "id": item_id},
                },
            }
        )
        for item_type, item_id, thread_id in [
            ("EnteredReviewMode", "item-a", TID10),
            ("UserMessage", "item-b", "0199aaaa-0000-7000-8000-00000000dead"),
            ("ExitedReviewMode", "item-c", TID10),
        ]
    ]
    host.write_text("\n".join([meta, *lost_review, *rest]) + "\n")

    (t,) = await _import_all(session_dir)
    assert t.transcript_id == TID10
    agent_spans = [
        e for e in t.events if isinstance(e, SpanBeginEvent) and e.type == "agent"
    ]
    assert len(agent_spans) == 2
    assert t.messages[-1].text == "The patch is correct. No findings."


@pytest.mark.asyncio
async def test_review_of_a_legacy_thread_imports_standalone(fixtures_dir: Path) -> None:
    # The parent's rollout is on disk, but a legacy thread does not record
    # which thread reviewed it, so the parent's transcript can't hold it.
    t = await _import_one(fixtures_dir, TID9)
    assert t.metadata["source"] == {"subagent": "review"}
    assert t.metadata["parent_thread_id"] == TID4
    assert [m.role for m in t.messages] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_internal_subagent_skipped(tmp_path: Path) -> None:
    # a compaction subagent thread should not import
    tid = "0199cccc-0000-7000-8000-000000000001"
    lines = [
        {
            "timestamp": "2026-08-01T11:00:00Z",
            "type": "session_meta",
            "payload": {"id": tid, "cwd": "/x", "source": {"subagent": "compact"}},
        },
        {
            "timestamp": "2026-08-01T11:00:01Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "summarize"}],
            },
        },
    ]
    f = tmp_path / f"rollout-2026-08-01T11-00-00-{tid}.jsonl"
    f.write_text("\n".join(json.dumps(ln) for ln in lines))
    assert await _import_all(tmp_path) == []


# ── interruption / rollback ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_interrupted_session(fixtures_dir: Path) -> None:
    t = await _import_one(fixtures_dir, TID5)

    tool_events = [e for e in t.events if isinstance(e, ToolEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].error is not None
    assert "interrupted" in tool_events[0].error.message

    info_events = [e for e in t.events if isinstance(e, InfoEvent)]
    assert any(
        isinstance(e.data, dict) and e.data.get("type") == "turn_aborted"
        for e in info_events
    )


@pytest.mark.asyncio
async def test_rollback_session(fixtures_dir: Path) -> None:
    t = await _import_one(fixtures_dir, TID6)

    model_events = [e for e in t.events if isinstance(e, ModelEvent)]
    assert len(model_events) == 3
    # post-undo model call did not see the rolled-back turn
    assert [m.text for m in model_events[2].input] == ["q1", "a1", "q3"]
    # rolled-back events remain in the timeline
    assert any(e.output.choices[0].message.text == "a2" for e in model_events)
    # final messages reflect the model's post-undo view
    texts = [m.text for m in t.messages]
    assert "q2" not in texts and "q3" in texts


# ── forks ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_copied_fork(fixtures_dir: Path) -> None:
    t = await _import_one(fixtures_dir, TID7)

    # first session_meta wins as identity; fork link in metadata
    assert t.transcript_id == TID7
    assert t.metadata["forked_from_id"] == TID6

    texts = [m.text for m in t.messages]
    assert "q1" in texts  # copied prefix present
    assert "forked answer" in texts
    assert t.total_tokens == 100


@pytest.mark.asyncio
async def test_referenced_fork_resolves_history_base(tmp_path: Path) -> None:
    session_dir = _copy_fixtures(tmp_path, [TID8, TID8C])
    t_child = await _import_one(session_dir, TID8C)

    assert t_child.metadata["history_base_thread_id"] == TID8
    assert t_child.metadata["history_mode"] == "paginated"
    texts = [m.text for m in t_child.messages]
    # prefix up to ordinal 4 (exclusive) inherited from parent
    assert "parent q1" in texts and "parent a1" in texts
    assert "parent q2" not in texts
    assert "fork question" in texts and "fork answer" in texts

    # the parent imports as its own complete transcript
    t_parent = await _import_one(session_dir, TID8)
    parent_texts = [m.text for m in t_parent.messages]
    assert "parent q2" in parent_texts


def _write_fork(
    session_dir: Path,
    thread_id: str,
    base_thread_id: str,
    first_ordinal: int,
    turns: list[tuple[str, str]],
) -> None:
    """Write a fork that refers to its parent's history, as codex does.

    Its own ordinals continue from where the inherited history ends.
    """
    payloads: list[tuple[str, dict[str, Any]]] = [
        (
            "session_meta",
            {
                "id": thread_id,
                "cwd": "/home/user/testproj",
                "forked_from_id": base_thread_id,
                "history_mode": "paginated",
                "history_base": {
                    "thread_id": base_thread_id,
                    "end_ordinal_exclusive": first_ordinal,
                },
            },
        ),
        ("turn_context", {"model": "gpt-5.1-codex"}),
    ]
    for question, answer in turns:
        for role, content_type, text in [
            ("user", "input_text", question),
            ("assistant", "output_text", answer),
        ]:
            payloads.append(
                (
                    "response_item",
                    {
                        "type": "message",
                        "role": role,
                        "content": [{"type": content_type, "text": text}],
                    },
                )
            )
    lines = [
        json.dumps(
            {
                "timestamp": f"2026-08-01T10:20:{index:02d}Z",
                "type": line_type,
                "payload": payload,
                "ordinal": first_ordinal + index,
            }
        )
        for index, (line_type, payload) in enumerate(payloads)
    ]
    rollout = session_dir / f"rollout-2026-08-01T10-20-00-{thread_id}.jsonl"
    rollout.write_text("\n".join(lines) + "\n")


@pytest.mark.parametrize(
    ("first_ordinal", "inherited"),
    [
        (8, ["parent q1", "parent a1", "fork q1", "fork a1"]),
        # a point inside what the first fork itself inherited
        (3, ["parent q1"]),
    ],
)
@pytest.mark.asyncio
async def test_fork_of_a_fork_inherits_both_ancestors_history(
    tmp_path: Path, first_ordinal: int, inherited: list[str]
) -> None:
    session_dir = _copy_fixtures(tmp_path, [TID8])
    fork = "0199aaaa-0000-7000-8000-000000000208"
    fork_of_fork = "0199aaaa-0000-7000-8000-000000000308"
    # TID8 has ordinals 0 to 5. The fork takes the first four lines and adds
    # ordinals 4 to 9. Its own fork takes everything before ``first_ordinal``.
    _write_fork(
        session_dir,
        fork,
        TID8,
        first_ordinal=4,
        turns=[("fork q1", "fork a1"), ("fork q2", "fork a2")],
    )
    _write_fork(
        session_dir,
        fork_of_fork,
        fork,
        first_ordinal=first_ordinal,
        turns=[("second fork q1", "second fork a1")],
    )

    t = await _import_one(session_dir, fork_of_fork)
    assert [m.text for m in t.messages] == [
        *inherited,
        "second fork q1",
        "second fork a1",
    ]


@pytest.mark.parametrize("parent", ["missing", "unreadable"])
@pytest.mark.asyncio
async def test_referenced_fork_without_a_readable_parent(
    tmp_path: Path, parent: str
) -> None:
    # child imports (with a warning) with its own lines only
    if parent == "missing":
        session_dir = _copy_fixtures(tmp_path, [TID8C])
    else:
        session_dir = _copy_fixtures(tmp_path, [TID8, TID8C])
        parent_file = session_dir / _fixture_file(TID8)
        parent_file.write_bytes(parent_file.read_bytes() + b"\xff\xfe\xfd\n")
    t = await _import_one(session_dir, TID8C)
    texts = [m.text for m in t.messages]
    assert "fork question" in texts
    assert "parent q1" not in texts


# ── format edge cases ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_legacy_pre_envelope_file_skipped(tmp_path: Path) -> None:
    fixtures = Path(__file__).parent / "fixtures"
    legacy = next(fixtures.glob(f"rollout-*{LEGACY_TID}.jsonl"))
    shutil.copy(legacy, tmp_path / legacy.name)
    assert await _import_all(tmp_path) == []


@pytest.mark.asyncio
async def test_zst_compressed_rollout(tmp_path: Path) -> None:
    import zstandard

    fixtures = Path(__file__).parent / "fixtures"
    src = fixtures / _fixture_file(TID1)
    compressed = tmp_path / (src.name + ".zst")
    compressed.write_bytes(zstandard.ZstdCompressor().compress(src.read_bytes()))

    transcripts = await _import_all(tmp_path)
    assert len(transcripts) == 1
    assert transcripts[0].transcript_id == TID1
    assert transcripts[0].total_tokens == 120


@pytest.mark.asyncio
async def test_full_fixtures_dir(fixtures_dir: Path) -> None:
    transcripts = await _import_all(fixtures_dir)
    ids = {t.transcript_id for t in transcripts}
    # everything imports except the spawned children and the review thread
    # its parent holds (all nested), and the legacy file
    assert ids == {
        TID1,
        TID2,
        TID3,
        TID4,
        TID5,
        TID6,
        TID7,
        TID8,
        TID8C,
        TID9,
        TID10,
        TID11,
    }


@pytest.mark.asyncio
async def test_thread_names_come_from_each_rollouts_own_codex_home(
    tmp_path: Path,
) -> None:
    # a directory of codex homes copied from two machines
    for home, thread_id, name in [("one", TID1, "first"), ("two", TID2, "second")]:
        codex_home = tmp_path / home
        _copy_fixtures(codex_home / "sessions" / "2026" / "08" / "01", [thread_id])
        (codex_home / "session_index.jsonl").write_text(
            json.dumps({"id": thread_id, "thread_name": name, "updated_at": 1}) + "\n"
        )

    transcripts = await _import_all(tmp_path)
    assert {t.transcript_id: t.task_id for t in transcripts} == {
        TID1: "first",
        TID2: "second",
    }


# ── promoted parameters ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_limit_with_mtime_ordering(tmp_path: Path) -> None:
    session_dir = _copy_fixtures(tmp_path, [TID1, TID2])
    f1 = session_dir / _fixture_file(TID1)
    f2 = session_dir / _fixture_file(TID2)
    old = datetime(2026, 7, 1).timestamp()
    new = datetime(2026, 8, 1).timestamp()
    os.utime(f1, (old, old))
    os.utime(f2, (new, new))

    transcripts = await _import_all(session_dir, limit=1)
    assert len(transcripts) == 1
    assert transcripts[0].transcript_id == TID2  # newest first


@pytest.mark.asyncio
async def test_time_filters(tmp_path: Path) -> None:
    session_dir = _copy_fixtures(tmp_path, [TID1, TID2])
    f1 = session_dir / _fixture_file(TID1)
    f2 = session_dir / _fixture_file(TID2)
    old = datetime(2026, 7, 1)
    new = datetime(2026, 8, 1)
    os.utime(f1, (old.timestamp(), old.timestamp()))
    os.utime(f2, (new.timestamp(), new.timestamp()))

    transcripts = await _import_all(session_dir, from_time=old + timedelta(days=7))
    assert [t.transcript_id for t in transcripts] == [TID2]

    transcripts = await _import_all(session_dir, to_time=old + timedelta(days=7))
    assert [t.transcript_id for t in transcripts] == [TID1]


@pytest.mark.asyncio
async def test_codex_home_discovery_and_thread_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex-home"
    sessions_day = codex_home / "sessions" / "2026" / "08" / "01"
    _copy_fixtures(sessions_day, [TID1])
    archived_day = codex_home / "archived_sessions" / "2026" / "07" / "01"
    _copy_fixtures(archived_day, [TID2])
    (codex_home / "session_index.jsonl").write_text(
        json.dumps({"id": TID1, "thread_name": "quick-arithmetic", "updated_at": 1})
        + "\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    from inspect_scout.sources import codex

    transcripts = [t async for t in codex()]
    assert [t.transcript_id for t in transcripts] == [TID1]
    assert transcripts[0].task_id == "quick-arithmetic"

    transcripts = [t async for t in codex(include_archived=True)]
    assert {t.transcript_id for t in transcripts} == {TID1, TID2}

    # path-based imports resolve names from the sessions tree being imported
    transcripts = [t async for t in codex(path=codex_home / "sessions")]
    assert transcripts[0].task_id == "quick-arithmetic"

    # a bare directory has no session_index.jsonl; the ambient $CODEX_HOME
    # (which names TID1) must not bleed into it
    bare_dir = _copy_fixtures(tmp_path / "bare-dir", [TID1])
    transcripts = [t async for t in codex(path=bare_dir)]
    assert transcripts[0].task_id == TID1

    # a relative $CODEX_HOME still gives the transcript an absolute location
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODEX_HOME", "codex-home")
    (transcript,) = [t async for t in codex()]
    assert transcript.source_uri is not None
    assert transcript.source_uri.startswith(f"file://{sessions_day.resolve()}/")


@pytest.mark.asyncio
async def test_message_ids_and_messages_from_agree_with_events(
    fixtures_dir: Path,
) -> None:
    transcripts = await _import_all(fixtures_dir)
    assert transcripts
    for transcript in transcripts:
        assert_message_ids_consistent(transcript)


@pytest.mark.asyncio
async def test_reimport_produces_identical_ids(fixtures_dir: Path) -> None:
    # Results that name a message or a model call stay valid when the same
    # rollouts are imported into another database.
    first = await _import_all(fixtures_dir)
    second = await _import_all(fixtures_dir)
    assert _all_ids(first) == _all_ids(second)


def _all_ids(transcripts: list["Transcript"]) -> dict[str, Any]:
    return {
        t.transcript_id: (
            t.messages_from,
            ids(t.messages),
            [
                (e.uuid, ids(conversation(e)))
                for e in t.events
                if isinstance(e, ModelEvent)
            ],
        )
        for t in transcripts
    }


# ── what an import selects, and what it cannot read ──────────────────────


@pytest.mark.asyncio
async def test_review_in_another_codex_home_than_its_host_imports_standalone(
    tmp_path: Path,
) -> None:
    # Codex writes a review pair into one home, but a copied tree can split
    # it. The host looks for the review in its own home.
    _copy_fixtures(tmp_path / "home-a" / "sessions", [TID10])
    _copy_fixtures(tmp_path / "home-b" / "sessions", [TID10C])

    transcripts = await _import_all(tmp_path)
    assert [t.transcript_id for t in transcripts] == [TID10C]


@pytest.mark.asyncio
async def test_review_whose_host_lost_its_first_line_imports_standalone(
    tmp_path: Path,
) -> None:
    session_dir = _copy_fixtures(tmp_path, [TID10, TID10C])
    host = session_dir / _fixture_file(TID10)
    host.write_text("".join(host.read_text().splitlines(keepends=True)[1:]))

    transcripts = await _import_all(session_dir)
    assert [t.transcript_id for t in transcripts] == [TID10C]


@pytest.mark.parametrize("first_line", ["cut short", "gone"])
@pytest.mark.asyncio
async def test_sub_agent_rollout_that_lost_its_first_line_is_left_out(
    tmp_path: Path, first_line: str
) -> None:
    # Line 2 of a paginated sub-agent's file is its parent's session_meta.
    session_dir = _copy_fixtures(tmp_path, [TID11, TID11C, TID1])
    child = session_dir / _fixture_file(TID11C)
    first, *rest = child.read_text().splitlines()
    kept = [first[: len(first) // 2]] if first_line == "cut short" else []
    child.write_text("\n".join([*kept, *rest]) + "\n")

    transcripts = await _import_all(session_dir)
    assert sorted(t.transcript_id for t in transcripts) == [TID1, TID11]
    (parent,) = [t for t in transcripts if t.transcript_id == TID11]
    assert {e.model for e in parent.events if isinstance(e, ModelEvent)} == {
        "gpt-5.1-codex"
    }


@pytest.mark.asyncio
async def test_import_inside_an_inspect_span_gives_the_same_transcript(
    tmp_path: Path,
) -> None:
    from inspect_ai.util import span

    session_dir = _copy_fixtures(tmp_path, [TID11, TID11C])
    outside = await _import_one(session_dir, TID11)
    async with span("analysis"):
        inside = await _import_one(session_dir, TID11)

    assert [e.span_id for e in inside.events] == [e.span_id for e in outside.events]
    assert ids(inside.messages) == ids(outside.messages)


# ── transcript fields ────────────────────────────────────────────────────


def _message(role: str, text: str) -> tuple[str, dict[str, Any]]:
    content_type = "output_text" if role == "assistant" else "input_text"
    return (
        "response_item",
        {
            "type": "message",
            "role": role,
            "content": [{"type": content_type, "text": text}],
        },
    )


@pytest.mark.parametrize(
    ("after_the_error", "error"),
    [
        ([], "server error"),
        # a prompt that got no response does not clear it
        ([_message("user", "again")], "server error"),
        ([_message("user", "again"), _message("assistant", "done")], None),
    ],
)
@pytest.mark.asyncio
async def test_error_is_the_error_the_last_turn_ended_in(
    tmp_path: Path, after_the_error: list[tuple[str, dict[str, Any]]], error: str | None
) -> None:
    thread_id = "0199aaaa-0000-7000-8000-00000000000d"
    _write_rollout(
        tmp_path,
        thread_id,
        [
            ("session_meta", {"id": thread_id}),
            _message("user", "q"),
            _message("assistant", "a"),
            ("event_msg", {"type": "task_complete", "error": "server error"}),
            *after_the_error,
        ],
    )
    assert (await _import_one(tmp_path, thread_id)).error == error


@pytest.mark.asyncio
async def test_model_of_a_fork_is_its_own_not_the_one_it_was_forked_from(
    tmp_path: Path,
) -> None:
    session_dir = _copy_fixtures(tmp_path, [TID8])
    parent = session_dir / _fixture_file(TID8)
    parent.write_text(parent.read_text().replace("gpt-5.1-codex", "gpt-parent"))
    fork = "0199aaaa-0000-7000-8000-000000000208"
    _write_fork(session_dir, fork, TID8, 4, [("fork q", "fork a")])

    assert (await _import_one(session_dir, TID8)).model == "gpt-parent"
    assert (await _import_one(session_dir, fork)).model == "gpt-5.1-codex"


@pytest.mark.asyncio
async def test_host_of_several_reviews_has_each_ones_conversation(
    tmp_path: Path,
) -> None:
    # A second review of the same thread, by another reviewing thread.
    session_dir = _copy_fixtures(tmp_path, [TID10, TID10C])
    second = "0199aaaa-0000-7000-8000-000000000210"

    def as_second(text: str) -> str:
        return (
            text.replace(TID10C, second)
            .replace("No findings", "One finding")
            .replace('"id": "', '"id": "second_')
            .replace('"call_id": "', '"call_id": "second_')
        )

    review = session_dir / _fixture_file(TID10C)
    (session_dir / f"rollout-2026-08-01T10-09-30-{second}.jsonl").write_text(
        as_second(review.read_text()).replace(f"second_{second}", second)
    )
    host = session_dir / _fixture_file(TID10)
    meta, *review_lines = host.read_text().splitlines()
    again = as_second("\n".join(review_lines)).replace(f"second_{TID10}", TID10)
    host.write_text("\n".join([meta, *review_lines, again]) + "\n")

    (t,) = await _import_all(session_dir)
    assert t.transcript_id == TID10
    assert [m.text for m in t.messages if m.role == "assistant" and m.text] == [
        "The patch is correct. No findings.",
        "The patch is correct. One finding.",
    ]
    assert t.messages_from is not None and len(t.messages_from) == 2
    assert_message_ids_consistent(t)


# ── what a scanner reads ─────────────────────────────────────────────────


async def _scanned(transcript: "Transcript") -> list[tuple[str, str]]:
    """The messages a scanner that reads events gets, with default settings."""
    from inspect_ai.model import get_model
    from inspect_scout._scanner.extract import message_numbering
    from inspect_scout._transcript.messages import transcript_messages

    messages_as_str, _ = message_numbering()
    return [
        (message.role, message.text)
        async for segment in transcript_messages(
            transcript,
            messages_as_str=messages_as_str,
            model=get_model("mockllm/model"),
            context_window=1_000_000,
        )
        for message in segment.messages
    ]


@pytest.mark.asyncio
async def test_scanner_reads_the_review_of_a_review_run(tmp_path: Path) -> None:
    (t,) = await _import_all(_copy_fixtures(tmp_path, [TID10, TID10C]))
    assert (await _scanned(t))[-1] == (
        "assistant",
        "The patch is correct. No findings.",
    )


@pytest.mark.asyncio
async def test_scanner_reads_a_sub_agents_work_and_its_parents(tmp_path: Path) -> None:
    (t,) = await _import_all(_copy_fixtures(tmp_path, [TID11, TID11C]))
    texts = [text for _, text in await _scanned(t)]
    assert "Counting them." in texts
    assert texts.count("notes.txt has 3 lines.") >= 2


@pytest.mark.asyncio
async def test_scanner_reads_both_sides_of_a_compaction(fixtures_dir: Path) -> None:
    t = await _import_one(fixtures_dir, TID3)
    answers = [text for role, text in await _scanned(t) if role == "assistant"]
    assert answers[0] == "first answer"
    assert answers[-1] == "second answer"
