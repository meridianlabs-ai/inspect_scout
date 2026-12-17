"""A resumed scan takes the credentials its spec has redacted."""

import json
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import (
    ChatMessage,
    GenerateConfig,
    Model,
    ModelAPI,
    ModelConfig,
    ModelOutput,
    get_model,
    modelapi,
)
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.tool._tool_info import REDACTED
from inspect_scout import (
    Result,
    Scanner,
    Status,
    Transcript,
    scan,
    scan_resume,
    scanner,
    transcripts_from,
)
from inspect_scout._cli.main import scout
from inspect_scout._scan_credentials import ScanModels, fill_scan_credentials

from tests.helpers import temp_active_scans_store

LOGS_DIR = Path(__file__).parents[2] / "examples" / "scanner" / "logs"

ARG = "arg-credential"
HEADER = "header-credential"


@modelapi(name="records_requests")
class RecordsRequests(ModelAPI):
    """Appends what each request is sent with to the `record_to` file."""

    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig | None = None,
        record_to: str = "",
        **model_args: Any,
    ) -> None:
        super().__init__(model_name, base_url, api_key, [], config or GenerateConfig())
        self.record_to = record_to
        self.model_args = model_args

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        with open(self.record_to, "a") as f:
            request = {
                "model": self.model_name,
                "base_url": self.base_url,
                "args": self.model_args,
                "headers": config.extra_headers,
            }
            f.write(json.dumps(request) + "\n")
        return ModelOutput.from_content(self.model_name, "ok")


@scanner(name="calls_model", messages="all")
def calls_model(marker: str, role: str | None = None) -> Scanner[Transcript]:
    async def run(transcript: Transcript) -> Result:
        await get_model(role=role).generate("hi")
        if not Path(marker).exists():
            raise RuntimeError("Transient scanner failure")
        return Result(value=1)

    return run


class Scan:
    """A scan interrupted by a scanner error, whose model sends credentials."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        role: str | None = None,
        base_url: str | None = None,
        prebuilt: bool = False,
    ) -> None:
        monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", str(tmp_path / "buffer"))
        self.dir = tmp_path
        self.requests_file = tmp_path / "requests.jsonl"
        marker = tmp_path / "recovered"
        model = self.model("first")
        with temp_active_scans_store():
            self.status = scan(
                scanners=[calls_model(str(marker), role)],
                transcripts=transcripts_from(LOGS_DIR),
                scans=str(tmp_path / "scans"),
                limit=1,
                max_processes=1,
                display="none",
                **(
                    {"model": "mockllm/model", "model_roles": {role: model}}
                    if role
                    # a model object without headers: only the scan's config has them
                    else {
                        "model": get_model(
                            str(model), memoize=False, **model.model_args
                        ),
                        "model_config": model.config,
                    }
                    if prebuilt
                    else {
                        "model": str(model),
                        "model_base_url": base_url,
                        "model_args": model.model_args,
                        "model_config": model.config,
                        "model_roles": {"plain": "mockllm/model"},
                    }
                ),
            )
        assert not self.status.complete and len(self.status.errors) == 1
        marker.touch()
        self.requests_file.unlink()

    def model(self, name: str, **model_args: Any) -> Model:
        """A model with credentials; by default the ones the scan was run with."""
        return get_model(
            f"records_requests/{name}",
            config=GenerateConfig(
                extra_headers={"Authorization": HEADER, "X-Trace": "kept"}
            ),
            memoize=False,
            **(
                {
                    "record_to": str(self.requests_file),
                    "auth_token": ARG,
                    "region": "eu",
                }
                | model_args
            ),
        )

    def resume(self, **credentials: Any) -> Status:
        with temp_active_scans_store():
            return scan_resume(self.status.location, display="none", **credentials)

    def requests(self) -> list[dict[str, Any]]:
        """Requests sent since the scan was interrupted."""
        if not self.requests_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.requests_file.read_text().split("\n")
            if line
        ]

    def assert_no_credentials_written(self) -> None:
        for directory in (self.dir / "scans", self.dir / "buffer"):
            for path in directory.rglob("*"):
                if not path.is_file():
                    continue
                # parquet is compressed, so its bytes don't show its values
                content = (
                    str(pq.read_table(path).to_pylist())
                    if path.suffix == ".parquet"
                    else path.read_bytes().decode(errors="replace")
                )
                assert ARG not in content and HEADER not in content, path


def resume_command(interrupted: Scan, *args: str, before: tuple[str, ...] = ()) -> Any:
    with temp_active_scans_store():
        return CliRunner().invoke(
            scout,
            ["scan", *before, "resume", interrupted.status.location]
            + ["--display", "none", *args],
        )


def test_resume_refuses_redacted_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted = Scan(tmp_path, monkeypatch)
    interrupted.assert_no_credentials_written()
    with pytest.raises(PrerequisiteError) as refused:
        interrupted.resume()
    message = str(refused.value)
    assert (
        "model 'records_requests/first' (model_args.auth_token, extra_headers.Authorization)"
        in message
    )
    assert "--extra-headers" in message
    assert interrupted.requests() == []


def test_resume_sends_supplied_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted = Scan(tmp_path, monkeypatch)
    resumed = interrupted.resume(
        # matched by name whatever the case; what was not redacted is not
        # changed, and nothing is added
        model_args={"AUTH_TOKEN": ARG, "region": "us", "other_token": "added"},
        extra_headers={"authorization": HEADER, "X-Trace": "changed", "X-Key": "k"},
        # a role with nothing redacted is left alone, whatever is supplied
        model_roles={"plain": ["no_such_provider/a", "no_such_provider/b"]},
    )
    assert resumed.complete and not resumed.errors
    assert interrupted.requests() == [
        {
            "model": "first",
            "base_url": None,
            "args": {"auth_token": ARG, "region": "eu"},
            "headers": {"Authorization": HEADER, "X-Trace": "kept"},
        }
    ]
    interrupted.assert_no_credentials_written()


def test_resume_fills_headers_of_scan_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted = Scan(tmp_path, monkeypatch, prebuilt=True)
    interrupted.assert_no_credentials_written()
    with pytest.raises(PrerequisiteError) as refused:
        interrupted.resume()
    assert (
        "model 'records_requests/first' (model_args.auth_token, extra_headers.Authorization)"
        in str(refused.value)
    )
    resumed = interrupted.resume(
        model_args={"auth_token": ARG}, extra_headers={"Authorization": HEADER}
    )
    assert resumed.complete and not resumed.errors
    assert [
        (r["args"]["auth_token"], r["headers"]) for r in interrupted.requests()
    ] == [(ARG, {"Authorization": HEADER, "X-Trace": "kept"})]
    interrupted.assert_no_credentials_written()


def test_fill_matches_names_in_nested_dicts_and_not_in_lists() -> None:
    def fill(args: dict[str, Any], supplied: dict[str, Any]) -> dict[str, Any]:
        logged = ScanModels(
            model=ModelConfig(model="mockllm/model", args=args),
            generate_config=None,
            model_roles=None,
        )
        filled = fill_scan_credentials(logged, None, supplied, None).model
        assert filled is not None
        return filled.args

    assert fill(
        {"default_headers": {"X-Api-Key": REDACTED, "X-Trace": "kept"}},
        {"default_headers": {"x-api-key": ARG, "X-Trace": "changed", "X-New": "n"}},
    ) == {"default_headers": {"X-Api-Key": ARG, "X-Trace": "kept"}}
    with pytest.raises(PrerequisiteError, match="model_args.profiles.auth_token"):
        fill(
            {"profiles": [{"auth_token": REDACTED}]},
            {"profiles": [{"auth_token": ARG}]},
        )


def test_resume_refuses_redacted_base_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted = Scan(
        tmp_path, monkeypatch, base_url=f"https://user:{ARG}@example.com/v1"
    )
    interrupted.assert_no_credentials_written()
    with pytest.raises(PrerequisiteError) as refused:
        interrupted.resume(
            model_args={"auth_token": ARG},
            extra_headers={"Authorization": HEADER},
        )
    assert "model 'records_requests/first' (base_url)" in str(refused.value)


def test_resume_sends_supplied_credentials_from_worker_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a worker creates its own model, which refuses to send a redacted value:
    # the resume completes only if the workers have the supplied ones
    monkeypatch.setenv("SCOUT_SCANBUFFER_DIR", str(tmp_path / "buffer"))
    marker = tmp_path / "recovered"
    with temp_active_scans_store():
        interrupted = scan(
            scanners=[calls_model(str(marker))],
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(tmp_path / "scans"),
            limit=2,
            max_processes=2,
            display="none",
            model="mockllm/model",
            model_args={"auth_token": ARG},
            model_config=GenerateConfig(extra_headers={"Authorization": HEADER}),
        )
        assert not interrupted.complete and len(interrupted.errors) == 2
        marker.touch()
        resumed = scan_resume(
            interrupted.location,
            display="none",
            model_args={"auth_token": ARG},
            extra_headers={"Authorization": HEADER},
        )
    assert resumed.complete and not resumed.errors


def test_resume_refuses_redacted_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted = Scan(tmp_path, monkeypatch, role="grader")
    # credentials for the scan's model, or for another role, are not used
    with pytest.raises(PrerequisiteError) as refused:
        interrupted.resume(
            model_args={"auth_token": ARG},
            extra_headers={"Authorization": HEADER},
            model_roles={"critic": interrupted.model("second")},
        )
    assert (
        "model role 'grader' (model_args.auth_token, extra_headers.Authorization)"
        in str(refused.value)
    )
    assert interrupted.requests() == []


@pytest.mark.parametrize("given", ["a model", "a list of one", "a model config"])
def test_resume_sends_supplied_role_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    interrupted = Scan(tmp_path, monkeypatch, role="grader")
    model = interrupted.model("second", region="us")
    # no model is created from a model config, so its provider need not exist
    config = ModelConfig(
        model="no_such_provider/second",
        base_url="https://other.example/v1",
        config=GenerateConfig(extra_headers={"Authorization": HEADER}),
        args={"auth_token": ARG, "region": "us"},
    )
    role = {"a model": model, "a list of one": [model], "a model config": config}
    resumed = interrupted.resume(model_roles={"grader": role[given]})
    assert resumed.complete and not resumed.errors
    # the role keeps the model, base URL and args the scan recorded
    assert interrupted.requests() == [
        {
            "model": "first",
            "base_url": None,
            "args": {"auth_token": ARG, "region": "eu"},
            "headers": {"Authorization": HEADER, "X-Trace": "kept"},
        }
    ]
    interrupted.assert_no_credentials_written()


def test_resume_refuses_credentials_for_role_with_several_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted = Scan(tmp_path, monkeypatch, role="grader")
    with pytest.raises(PrerequisiteError, match="more than one model"):
        interrupted.resume(
            model_roles={
                "grader": [interrupted.model("second"), interrupted.model("third")]
            }
        )


@pytest.mark.parametrize("given", ["a model", "no model"])
def test_resume_command_sends_supplied_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    interrupted = Scan(tmp_path, monkeypatch, role="grader")
    # the model is not created, so it need not exist or be named
    credentials: dict[str, Any] = {
        "extra_headers": {"Authorization": HEADER},
        "model_args": {"auth_token": ARG},
    }
    role: Any = {
        "a model": {"model": "no_such_provider/second"} | credentials,
        "no model": credentials,
    }[given]
    with temp_active_scans_store():
        result = CliRunner().invoke(
            scout,
            [
                "scan",
                "resume",
                interrupted.status.location,
                "--display",
                "none",
                "--model-role",
                f"grader={json.dumps(role)}",
            ],
            catch_exceptions=False,
        )
    assert result.exit_code == 0
    assert [request["args"]["auth_token"] for request in interrupted.requests()] == [
        ARG
    ]


@pytest.mark.parametrize("option", ["-M", "--model-config"])
def test_resume_command_sends_supplied_model_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    interrupted = Scan(tmp_path, monkeypatch)
    config_file = tmp_path / "model.json"
    config_file.write_text(json.dumps({"auth_token": ARG}))
    result = resume_command(
        interrupted,
        *(option, f"auth_token={ARG}" if option == "-M" else str(config_file)),
        *("--extra-headers", json.dumps({"Authorization": HEADER})),
    )
    assert result.exit_code == 0
    assert [
        (r["args"]["auth_token"], r["headers"]) for r in interrupted.requests()
    ] == [(ARG, {"Authorization": HEADER, "X-Trace": "kept"})]


@pytest.mark.parametrize("role", [None, "grader"])
def test_resume_command_takes_no_credentials_from_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str | None
) -> None:
    interrupted = Scan(tmp_path, monkeypatch, role=role)
    config_file = tmp_path / "model.json"
    config_file.write_text(json.dumps({"auth_token": ARG}))
    monkeypatch.setenv("SCOUT_SCAN_MODEL_ARGS", f"auth_token={ARG}")
    monkeypatch.setenv("SCOUT_SCAN_MODEL_CONFIG", str(config_file))
    monkeypatch.setenv(
        "SCOUT_SCAN_MODEL_ROLE",
        'grader={"model": "records_requests/second", "model_args": {"auth_token": "x"}}',
    )
    with temp_active_scans_store(), pytest.raises(PrerequisiteError) as refused:
        CliRunner().invoke(
            scout,
            ["scan", "resume", interrupted.status.location, "--display", "none"],
            catch_exceptions=False,
        )
    assert "(model_args.auth_token, extra_headers.Authorization)" in str(refused.value)
    assert interrupted.requests() == []


@pytest.mark.parametrize(
    "args",
    [
        ("--model-config", "list.yaml"),
        ("--extra-headers", f"{{Authorization:{ARG}}}"),
        ("--model-role", f"grader={{model: mockllm/model, extra_header: {ARG}}}"),
        ("--model-role", f"grader={{model_args: [{ARG}]}}"),
        ("--model-role", "grader={model_args: 0}"),
        ("--model-role", "grader=123"),
        ("--model-role", f"grader=[{{model_args: {{auth_token: {ARG}}}}}]"),
    ],
)
def test_resume_command_errors_do_not_show_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, str]
) -> None:
    interrupted = Scan(tmp_path, monkeypatch, role="grader")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "list.yaml").write_text(f"- auth_token: {ARG}\n")
    result = resume_command(interrupted, *args)
    assert result.exit_code == 2
    assert "Error:" in result.output
    assert ARG not in result.output and ARG not in str(result.exception)
    assert interrupted.requests() == []


@pytest.mark.parametrize("given", ["a file that holds a list", "the args as text"])
def test_resume_model_args_error_does_not_show_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    interrupted = Scan(tmp_path, monkeypatch)
    config_file = tmp_path / "list.yaml"
    config_file.write_text(f"- auth_token: {ARG}\n")
    model_args = (
        str(config_file) if "file" in given else json.dumps({"auth_token": ARG})
    )
    with pytest.raises(PrerequisiteError) as refused:
        interrupted.resume(model_args=model_args)
    assert "model_args" in str(refused.value) and ARG not in str(refused.value)
    assert refused.value.__cause__ is None and refused.value.__suppress_context__


@pytest.mark.parametrize(
    ("role", "error"),
    [
        # text is a model name, which gives no values: nothing is filled
        (
            f"auth_token={ARG}",
            "redacted for model role 'grader' "
            "(model_args.auth_token, extra_headers.Authorization)",
        ),
        # a mapping is not a model or a model config
        (
            {"model": "mockllm/model", "auth_token": ARG},
            "can't be read for model role 'grader'",
        ),
    ],
)
def test_resume_role_without_credentials_is_refused_without_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: Any, error: str
) -> None:
    interrupted = Scan(tmp_path, monkeypatch, role="grader")
    with pytest.raises(PrerequisiteError) as refused:
        interrupted.resume(model_roles={"grader": role})
    assert error in str(refused.value)
    assert ARG not in str(refused.value)
    assert interrupted.requests() == []


@pytest.mark.parametrize(
    "before",
    [
        pytest.param(("-M", f"auth_token={ARG}"), id="model-arg"),
        pytest.param(
            ("--extra-headers", f"{{Authorization: {HEADER}}}"), id="extra-headers"
        ),
    ],
)
def test_resume_command_refuses_credential_options_before_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: tuple[str, str]
) -> None:
    interrupted = Scan(tmp_path, monkeypatch)
    result = resume_command(interrupted, before=before)
    assert result.exit_code == 2
    assert "after `resume`" in result.output
    assert before[1] not in result.output


def test_scan_command_rejects_unknown_option_without_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `scout scan` has no --api-key: given before `resume`, it must not be
    # taken as the scan file, whose error would show the value
    interrupted = Scan(tmp_path, monkeypatch)
    result = resume_command(interrupted, before=(f"--api-key={HEADER}",))
    assert result.exit_code == 2
    assert "No such option" in result.output and "--api-key" in result.output
    assert HEADER not in result.output and HEADER not in str(result.exception)
