"""Resume restores the scan-level generate config for every model shape."""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from inspect_ai.model import GenerateConfig, get_model
from inspect_scout import (
    Result,
    ScanJob,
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
SCANNER = "resume_generate_config_probe"


@scanner(name=SCANNER, messages="all")
def probe(marker: str) -> Scanner[Transcript]:
    async def run(transcript: Transcript) -> Result:
        if not Path(marker).exists():
            raise RuntimeError("first pass")
        model = get_model("mockllm/model", memoize=False)
        return Result(value=model._resolve_config(None).max_connections)

    return run


def _interrupted_scan(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, Path]:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    for name in list(os.environ):
        if name.startswith("SCOUT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", str(tmp_path / "buffer"))

    marker = tmp_path / "marker"
    probe_scanner = probe(str(marker))
    kwargs: dict[str, Any] = {
        "scanners": [probe_scanner],
        "transcripts": transcripts_from(LOGS_DIR),
        "scans": str(tmp_path / "scans"),
        "model_config": GenerateConfig(max_connections=2),
        "limit": 1,
        "max_processes": 1,
        "display": "none",
    }
    if kind == "string":
        kwargs["model"] = "mockllm/model"
    elif kind == "prebuilt":
        kwargs["model"] = get_model(
            "mockllm/model",
            config=GenerateConfig(max_connections=7),
            memoize=False,
        )
    elif kind == "scanjob":
        kwargs["scanners"] = ScanJob(scanners=[probe_scanner], model="mockllm/model")

    first = scan(**kwargs)
    assert first.spec.generate_config == GenerateConfig(max_connections=2)
    return first.location, marker


def _values(location: str) -> list[Any]:
    return scan_results_df(location).scanners[SCANNER]["value"].tolist()


@pytest.mark.parametrize("kind", ["none", "string", "prebuilt", "scanjob"])
def test_resume_restores_scan_generate_config(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with temp_active_scans_store():
        location, marker = _interrupted_scan(kind, tmp_path, monkeypatch)

        marker.touch()
        resumed = scan_resume(location, display="none")

        assert resumed.complete
        assert resumed.spec.generate_config == GenerateConfig(max_connections=2)
        if kind == "prebuilt":
            assert resumed.spec.model is not None
            assert resumed.spec.model.config.max_connections == 7
        assert _values(location) == [2]


def test_resume_legacy_spec_falls_back_to_model_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with temp_active_scans_store():
        location, marker = _interrupted_scan("prebuilt", tmp_path, monkeypatch)

        spec_path = Path(location) / "_scan.json"
        raw = json.loads(spec_path.read_text())
        assert "generate_config" in raw
        raw.pop("generate_config")
        spec_path.write_text(json.dumps(raw))

        marker.touch()
        resumed = scan_resume(location, display="none")

        assert resumed.complete
        assert _values(location) == [7]
