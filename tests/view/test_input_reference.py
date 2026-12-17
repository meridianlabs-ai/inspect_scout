"""Standalone adapter failure handling for reference inputs."""

from pathlib import Path

import pytest
from inspect_ai.log import read_eval_log_sample_summaries_async
from inspect_scout._scanspec import ScanTranscripts
from inspect_scout._view._input_reference import (
    InputReferenceUnavailable,
    resolve_standalone_input,
)
from starlette.requests import Request

LOG = next(
    (Path(__file__).parents[1] / "recorder" / "logs").glob(
        "*websearch-addition-problem*.eval"
    )
)


@pytest.mark.asyncio
async def test_database_without_location_does_not_fall_back_to_log() -> None:
    sample = (await read_eval_log_sample_summaries_async(str(LOG)))[0]
    source = ScanTranscripts(type="database")
    with pytest.raises(InputReferenceUnavailable) as error:
        await resolve_standalone_input(
            Request({"type": "http"}),
            {
                "input_storage": "reference",
                "transcript_id": sample.uuid,
                "transcript_source_uri": str(LOG),
                "input_content": None,
            },
            source,
        )
    assert error.value.reason == "not_resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broken", "reason"), [(False, "not_found"), (True, "unavailable")]
)
async def test_missing_or_broken_log(tmp_path: Path, broken: bool, reason: str) -> None:
    path = tmp_path / LOG.name
    if broken:
        path.write_bytes(b"broken log")
    with pytest.raises(InputReferenceUnavailable) as error:
        await resolve_standalone_input(
            Request({"type": "http"}),
            {
                "input_storage": "reference",
                "transcript_id": "sample",
                "transcript_source_uri": str(path),
                "input_content": None,
            },
            None,
        )
    assert error.value.reason == reason
    assert str(path) not in error.value.message
