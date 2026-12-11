from typing import Any

import click
from click.core import ParameterSource
from inspect_ai._cli.util import parse_cli_config, parse_model_role_bindings
from inspect_ai._util.generate_config_args import parse_extra_headers
from inspect_ai.model import GenerateConfig, ModelConfig
from typing_extensions import Unpack

from inspect_scout._scan import scan_resume

from .common import CommonOptions, common_options, process_common_options
from .scan import scan_command


# these options supply credentials, so unlike on `scout scan` they are not
# read from environment variables: the scan being resumed names the endpoint
# they are sent to
@scan_command.command("resume")
@click.argument("scan_location", nargs=1)
@click.option(
    "-M",
    multiple=True,
    type=str,
    help="Value for a model argument the scan has recorded as redacted (e.g. -M arg=value). Other model arguments are not added or changed.",
)
@click.option(
    "--model-config",
    type=str,
    help="YAML or JSON config file with values for model arguments the scan has recorded as redacted.",
)
@click.option(
    "--extra-headers",
    type=str,
    help="Values for request headers the scan has recorded as redacted, as a JSON or YAML mapping. Other headers are not added or changed.",
)
@click.option(
    "--model-role",
    multiple=True,
    type=str,
    help='Values for request headers and model arguments the scan has recorded as redacted in a model role, e.g. --model-role grader="{extra_headers: {X-Api-Key: value}, model_args: {arg: value}}". Nothing else about the role is changed, and no model is created.',
)
@common_options
@click.pass_context
def scan_resume_command(
    ctx: click.Context,
    scan_location: str,
    m: tuple[str, ...] | None,
    model_config: str | None,
    extra_headers: str | None,
    model_role: tuple[str, ...] | None,
    **common: Unpack[CommonOptions],
) -> None:
    """Resume a scan which is incomplete due to interruption or errors (errors are retried).

    Resuming runs code the scan names: it imports the scanner and validation
    predicate source files recorded in the scan, builds its scanners,
    predicates, model and model roles (including base URLs and model args)
    from values in the scan, and reads transcripts from the locations the scan
    records. Only resume scans you trust.
    """
    # Process common options
    process_common_options(ctx, common)

    # `scout scan` has options of the same names, which take the ones given
    # before `resume`
    if ctx.parent and any(
        ctx.parent.get_parameter_source(name) == ParameterSource.COMMANDLINE
        for name in ("m", "model_config", "model_role")
    ):
        raise click.UsageError(
            "Pass -M, --model-config and --model-role after `resume`.", ctx
        )

    status = scan_resume(
        scan_location,
        log_level=common["log_level"],
        fail_on_error=common["fail_on_error"],
        model_args=_model_args(ctx, m, model_config),
        extra_headers=_extra_headers(ctx, extra_headers),
        model_roles=_model_roles(ctx, model_role),
    )

    # exit non-zero when the user asked us to fail on error and the scan
    # didn't complete cleanly
    if common["fail_on_error"] and not status.complete:
        ctx.exit(1)


# the values are credentials, and the errors of the parsers quote their input
_NOT_SHOWN = "The value is not shown because it can hold credentials."


def _model_args(
    ctx: click.Context, m: tuple[str, ...] | None, model_config: str | None
) -> dict[str, Any]:
    try:
        return parse_cli_config(m, model_config)
    except Exception:
        raise click.UsageError(
            "Could not read the model arguments: pass -M arg=value, or "
            f"--model-config with a YAML or JSON file that holds a mapping. {_NOT_SHOWN}",
            ctx,
        ) from None


def _extra_headers(
    ctx: click.Context, extra_headers: str | None
) -> dict[str, str] | None:
    try:
        return parse_extra_headers(extra_headers) if extra_headers else None
    except Exception:
        raise click.UsageError(
            "Could not read --extra-headers: pass a JSON or YAML mapping of header "
            f'names to text values, e.g. \'{{"X-Api-Key": "value"}}\'. {_NOT_SHOWN}',
            ctx,
        ) from None


def _model_roles(
    ctx: click.Context, model_role: tuple[str, ...] | None
) -> dict[str, ModelConfig]:
    """The roles' headers and model args as data: no model is created."""
    try:
        roles: dict[str, ModelConfig] = {}
        for role, value in parse_model_role_bindings(model_role).items():
            # a model name has no values to give
            if isinstance(value, str):
                continue
            if not isinstance(value, dict):
                raise ValueError("not a mapping")
            config = dict(value)
            model = config.pop("model", None)
            model_args = config.pop("model_args", None)
            roles[role] = ModelConfig(
                model=str(model or ""),
                config=GenerateConfig(**config),
                args={} if model_args is None else model_args,
            )
        return roles
    except Exception:
        raise click.UsageError(
            "Could not read --model-role: pass "
            "role={extra_headers: {...}, model_args: {...}} as a JSON or YAML "
            f"mapping, with text values in quotes. {_NOT_SHOWN}",
            ctx,
        ) from None
