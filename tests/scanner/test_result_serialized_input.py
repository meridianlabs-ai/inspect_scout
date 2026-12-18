"""`ResultReport` input storage columns: inline copy vs. transcript reference."""

from __future__ import annotations

import json
from collections import UserList
from collections.abc import Sequence

import pytest
from inspect_ai.model import ChatMessageUser
from inspect_scout._scanner.result import ReferenceTranscript, Result, ResultReport
from inspect_scout._transcript.types import Transcript, TranscriptContent

_FILTERS = TranscriptContent(messages=["assistant"]).to_json()


@pytest.mark.parametrize(
    ("text", "reference", "storage", "content"),
    [
        ("x", _FILTERS, "inline", None),
        ("x" * 500, _FILTERS, "reference", _FILTERS),
        # A custom loader's transcript: the source would not reproduce it.
        ("x" * 500, None, "unavailable", None),
    ],
)
def test_parent_side_backstop_degrades_oversized_transcript(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    reference: str | None,
    storage: str,
    content: str | None,
) -> None:
    from inspect_scout._util import constants as constants_mod

    monkeypatch.setattr(constants_mod, "RECORD_CELL_MAX_BYTES", 300)
    transcript = Transcript(
        transcript_id="t1",
        source_uri="file:///log.eval",
        metadata={},
        messages=[ChatMessageUser(content=text)],
        events=[],
    )
    report = ResultReport(
        input_type="transcript",
        input_ids=["t1"],
        input=transcript,
        input_reference=(
            ReferenceTranscript(content_json=reference) if reference else None
        ),
        result=Result(value=True),
        validation=None,
        error=None,
        events=[],
        model_usage={},
    )
    columns = report.to_df_columns()
    assert columns["input_storage"] == storage
    assert (columns["input"] is None) == (storage != "inline")
    assert columns["input_content"] == content


@pytest.mark.parametrize("events", [("model", "tool"), UserList(["model", "tool"])])
def test_input_content_records_any_sequence_filter(events: Sequence[str]) -> None:
    """A filter may be any sequence, not only a list; recording it must not raise."""
    content = TranscriptContent(messages="all", events=events)
    assert json.loads(content.to_json())["events"] == ["model", "tool"]
