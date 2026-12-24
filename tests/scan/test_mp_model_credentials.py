"""End-to-end regression test for issue #964.

Workers of a multi-process scan must get the same model credentials as a
single-process scan: the `api_key` and `aws_*` args of the scan model, of each
model role and of a model a scanner captures. None of them may be written to
the scan directory.

The scanner reports a digest of each credential rather than the credential, so
that the whole scan directory can be searched for the raw values.

This runs a multi-process scan, so it lives here and not in tests/concurrency,
where it would run next to test_mp_worker_error_e2e.py, whose scenarios are
close to their time limit when the runner is busy.

NOTE: this module intentionally does NOT use ``from __future__ import
annotations`` (see tests/concurrency/test_mp_model_capture_e2e.py).
"""

import asyncio
import hashlib
from pathlib import Path

import pytest
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import get_model
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_ai.model._model import Model, model_roles
from inspect_ai.model._model_config import model_to_model_config
from inspect_scout import Result, Scanner, scan, scanner, transcripts_db
from inspect_scout._concurrency._mp_common import (
    model_roles_to_worker_model_roles_config,
    model_to_worker_model_config,
    scout_dumps,
)
from inspect_scout._scanresults import scan_results_df
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript

SECRETS = {
    "scan_key": "scan-key-7c1d",
    "scan_region": "scan-region-2e9a",
    "grader_key": "grader-key-51fb",
    "grader_region": "grader-region-a4c0",
    "pool_one_key": "pool-one-key-93de",
    "pool_one_profile": "pool-one-profile-0b6f",
    "pool_two_key": "pool-two-key-e8a2",
    "pool_two_region": "pool-two-region-c7d4",
    "captured_key": "captured-key-6d37",
    "captured_region": "captured-region-f15c",
}


def _digest(value: object) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:12]


def _describe(model: Model) -> str:
    args = {
        k: _digest(v) if k == "api_key" or k.startswith("aws_") else v
        for k, v in sorted(model.model_args.items())
    }
    return f"{model.name} key={_digest(model.api.api_key)} args={args}"


def _expected(name: str, key: str, args: dict[str, object]) -> str:
    shown = {
        k: _digest(v) if k == "api_key" or k.startswith("aws_") else v
        for k, v in sorted(args.items())
    }
    return f"{name} key={_digest(key)} args={shown}"


def _credentials_scanner_factory(captured_model: Model) -> Scanner[Transcript]:
    @scanner(name="credentials_scanner", messages="all")
    def factory() -> Scanner[Transcript]:
        async def scan_transcript(transcript: Transcript) -> Result:
            pool = model_roles()["pool"]
            assert isinstance(pool, list)
            return Result(
                value=" | ".join(
                    [
                        "scan " + _describe(get_model()),
                        "grader " + _describe(get_model(role="grader")),
                        "pool " + " + ".join(_describe(m) for m in pool),
                        "captured " + _describe(captured_model),
                    ]
                )
            )

        return scan_transcript

    return factory()


def _insert_transcripts(db_path: Path, count: int) -> None:
    async def insert() -> None:
        transcripts = [
            Transcript(
                transcript_id=f"t-{i:03d}",
                source_type="test",
                source_id="s",
                source_uri=f"test://{i}",
                metadata={"index": i},
                messages=[ChatMessageUser(content=f"msg {i}")],
                events=[],
            )
            for i in range(count)
        ]
        async with transcripts_db(str(db_path)) as db:
            await db.insert(transcripts)

    asyncio.run(insert())


@pytest.mark.parametrize("max_processes", [1, 2])
def test_model_credentials_reach_scan_workers(
    max_processes: int, tmp_path: Path
) -> None:
    db_path = tmp_path / "db"
    scans_path = tmp_path / "scans"
    db_path.mkdir()
    scans_path.mkdir()
    _insert_transcripts(db_path, 6)

    scan_model = get_model(
        "mockllm/scan",
        memoize=False,
        api_key=SECRETS["scan_key"],
        aws_region=SECRETS["scan_region"],
    )
    grader = get_model(
        "mockllm/grader",
        memoize=False,
        api_key=SECRETS["grader_key"],
        aws_region=SECRETS["grader_region"],
        other="x",
    )
    pool_one = get_model(
        "mockllm/pool-one",
        memoize=False,
        api_key=SECRETS["pool_one_key"],
        aws_profile=SECRETS["pool_one_profile"],
    )
    pool_two = get_model(
        "mockllm/pool-two",
        memoize=False,
        api_key=SECRETS["pool_two_key"],
        aws_region=SECRETS["pool_two_region"],
    )
    captured = get_model(
        "mockllm/captured",
        memoize=False,
        api_key=SECRETS["captured_key"],
        aws_region=SECRETS["captured_region"],
    )

    status = scan(
        scanners=[_credentials_scanner_factory(captured)],
        transcripts=transcripts_from(str(db_path)),
        model=scan_model,
        model_roles={"grader": grader, "pool": [pool_one, pool_two]},
        scans=str(scans_path),
        max_processes=max_processes,
        display="none",
    )

    assert status.complete
    assert status.location is not None
    df = scan_results_df(status.location, scanner="credentials_scanner").scanners[
        "credentials_scanner"
    ]
    expected = " | ".join(
        [
            "scan "
            + _expected(
                "scan", SECRETS["scan_key"], {"aws_region": SECRETS["scan_region"]}
            ),
            "grader "
            + _expected(
                "grader",
                SECRETS["grader_key"],
                {"aws_region": SECRETS["grader_region"], "other": "x"},
            ),
            "pool "
            + _expected(
                "pool-one",
                SECRETS["pool_one_key"],
                {"aws_profile": SECRETS["pool_one_profile"]},
            )
            + " + "
            + _expected(
                "pool-two",
                SECRETS["pool_two_key"],
                {"aws_region": SECRETS["pool_two_region"]},
            ),
            "captured "
            + _expected(
                "captured",
                SECRETS["captured_key"],
                {"aws_region": SECRETS["captured_region"]},
            ),
        ]
    )
    assert df["value"].tolist() == [expected] * 6

    # no credential in the scan spec, summary, errors or results
    files = [f for f in scans_path.rglob("*") if f.is_file()]
    assert any(f.name == "_scan.json" for f in files)
    for file in files:
        content = file.read_bytes()
        for name, secret in SECRETS.items():
            assert secret.encode() not in content, f"{name} found in {file.name}"


def test_worker_model_config_keeps_credentials_the_scan_spec_leaves_out() -> None:
    model = get_model(
        "mockllm/model",
        memoize=False,
        api_key="explicit-key",
        aws_region="region",
        aws_profile="profile",
        other="x",
    )

    assert model_to_model_config(model).args == {"other": "x"}
    assert model_to_worker_model_config(model).args == {
        "other": "x",
        "api_key": "explicit-key",
        "aws_region": "region",
        "aws_profile": "profile",
    }

    roles = model_roles_to_worker_model_roles_config(
        {"one": model, "many": [model, get_model("mockllm/plain", memoize=False)]}
    )
    assert roles is not None
    one, many = roles["one"], roles["many"]
    assert not isinstance(one, list) and one.args["api_key"] == "explicit-key"
    assert isinstance(many, list)
    assert [m.args.get("api_key") for m in many] == ["explicit-key", None]
    assert model_roles_to_worker_model_roles_config(None) is None


def test_worker_model_config_rejects_a_credential_arg_it_cannot_pass_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = get_model(
        "mockllm/model",
        memoize=False,
        aws_stream=(i for i in range(2)),
        aws_region="region-not-in-the-message",
    )

    with pytest.raises(PrerequisiteError) as error:
        model_to_worker_model_config(model)

    assert "'aws_stream'" in str(error.value)
    assert "region-not-in-the-message" not in str(error.value)
    with pytest.raises(PrerequisiteError):
        scout_dumps(lambda: model)

    model = get_model("mockllm/model", memoize=False, aws_region="region")
    monkeypatch.setattr(model.api, "initial_api_key", (c for c in "key"))
    with pytest.raises(PrerequisiteError, match="'api_key'"):
        model_to_worker_model_config(model)


def test_worker_model_config_leaves_an_environment_key_to_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "key-from-environment")
    model = get_model("openai/gpt-4o-mini", memoize=False)

    assert model.api.api_key == "key-from-environment"
    assert "api_key" not in model_to_worker_model_config(model).args
