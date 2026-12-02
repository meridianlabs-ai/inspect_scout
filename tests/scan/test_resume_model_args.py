"""Resume keeps provider args from a prebuilt Model."""

import os
from pathlib import Path
from typing import Any

import pytest
from inspect_ai.model import get_model
from inspect_scout import (
    Result,
    Scanner,
    Transcript,
    scan,
    scan_results_df,
    scan_resume,
    scanner,
    transcripts_from,
)

from tests.helpers import temp_active_scans_store

LOGS_DIR = Path(__file__).parents[2] / "examples" / "scanner" / "logs"
SCANNER = "resume_model_args_probe"


@scanner(name=SCANNER, messages="all")
def probe(marker: str) -> Scanner[Transcript]:
    async def run(transcript: Transcript) -> Result:
        if not Path(marker).exists():
            raise RuntimeError("first pass")
        return Result(value=get_model().model_args.get("region"))

    return run


@pytest.mark.parametrize(
    "scan_args", [None, {"region": "eu-west-1"}], ids=["no-args", "overridden"]
)
def test_resume_keeps_prebuilt_model_args(
    scan_args: dict[str, Any] | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", str(tmp_path / "buffer"))

    model = get_model("mockllm/model", region="us-east-1", memoize=False)
    marker = tmp_path / "marker"

    with temp_active_scans_store():
        first = scan(
            scanners=[probe(str(marker))],
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(tmp_path / "scans"),
            model=model,
            model_args=scan_args,
            limit=1,
            max_processes=1,
            display="none",
        )
        assert first.spec.model is not None
        assert first.spec.model.args == {"region": "us-east-1"}

        marker.touch()
        resumed = scan_resume(first.location, display="none")

        assert resumed.complete
        assert resumed.spec.model is not None
        assert resumed.spec.model.args == {"region": "us-east-1"}
        values = scan_results_df(first.location).scanners[SCANNER]["value"].tolist()
        assert values == ["us-east-1"]
