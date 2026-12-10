"""The committed conformance fixture still matches the bundler and live API.

ts-mono's static API is tested against a copy of this fixture, so a change
here means regenerating it (see ``generate.py``) and copying it to ts-mono.
"""

import json
from pathlib import Path
from typing import Any

import pytest
import zstandard

from tests.view.static_conformance.generate import FIXTURE_DIR, build_fixture

# Re-run every SAMPLE-th case against the live API; the full matrix takes
# minutes.
SAMPLE = 10

REGENERATE = (
    "regenerate with `.venv/bin/python -m tests.view.static_conformance.generate`"
    " and copy the fixture to ts-mono"
)


def _read(path: Path) -> Any:
    data = path.read_bytes()
    if path.suffix == ".zst":
        data = zstandard.ZstdDecompressor().stream_reader(data).read()
    return json.loads(data)


def _case_index(case_id: str) -> int:
    return int(case_id.split("-")[1])


@pytest.mark.asyncio
async def test_fixture_matches_the_bundler_and_live_api(tmp_path: Path) -> None:
    fresh = tmp_path / "fixture"
    await build_fixture(fresh, tmp_path / "work", sample=SAMPLE)

    engines = sorted(p.name for p in FIXTURE_DIR.iterdir() if p.is_dir())
    assert engines == sorted(p.name for p in fresh.iterdir()), REGENERATE
    for engine in engines:
        committed_api = FIXTURE_DIR / engine / "api"
        fresh_api = fresh / engine / "api"
        files = sorted(p.relative_to(committed_api) for p in committed_api.rglob("*.*"))
        assert files == sorted(
            p.relative_to(fresh_api) for p in fresh_api.rglob("*.*")
        ), f"{engine}: bundle files changed; {REGENERATE}"
        for rel in files:
            assert _read(committed_api / rel) == _read(fresh_api / rel), (
                f"{engine}/api/{rel} changed; {REGENERATE}"
            )

        cases = _read(FIXTURE_DIR / engine / "cases.json.zst")
        expected = _read(FIXTURE_DIR / engine / "expected.json.zst")
        sampled = [c for c in cases if _case_index(c["id"]) % SAMPLE == 0]
        assert sampled == _read(fresh / engine / "cases.json.zst"), (
            f"{engine}: cases changed; {REGENERATE}"
        )
        fresh_expected = _read(fresh / engine / "expected.json.zst")
        for case in sampled:
            assert fresh_expected[case["id"]] == expected[case["id"]], (
                f"{engine} {case['id']}: live result changed; {REGENERATE}"
            )
