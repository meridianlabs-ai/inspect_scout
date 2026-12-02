import click
from inspect_ai._cli.util import parse_cli_config, parse_model_role_cli_args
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
    help="Value for a model argument the scan has redacted (e.g. -M arg=value). Scans don't record credentials. Other model arguments are not added or changed.",
)
@click.option(
    "--model-config",
    type=str,
    help="YAML or JSON config file with values for model arguments the scan has redacted.",
)
@click.option(
    "--model-role",
    multiple=True,
    type=str,
    help='Model whose headers and arguments give the values the scan has redacted in the role of the same name, e.g. --model-role grader="{model: mockllm/model, model_args: {arg: value}}". Nothing else about the role is changed.',
)
@common_options
@click.pass_context
def scan_resume_command(
    ctx: click.Context,
    scan_location: str,
    m: tuple[str, ...] | None,
    model_config: str | None,
    model_role: tuple[str, ...] | None,
    **common: Unpack[CommonOptions],
) -> None:
    """Resume a scan which is incomplete due to interruption or errors (errors are retried)."""
    # Process common options
    process_common_options(ctx, common)

    status = scan_resume(
        scan_location,
        log_level=common["log_level"],
        fail_on_error=common["fail_on_error"],
        model_args=parse_cli_config(m, model_config),
        model_roles=parse_model_role_cli_args(model_role),
    )

    # exit non-zero when the user asked us to fail on error and the scan
    # didn't complete cleanly
    if common["fail_on_error"] and not status.complete:
        ctx.exit(1)
