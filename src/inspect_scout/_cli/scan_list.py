import shlex
from json import dumps

import click
from rich.table import Column, Table
from typing_extensions import Unpack

from inspect_scout._display.util import terminal_path
from inspect_scout._project._project import read_project

from .._display import display
from .._scanlist import scan_list
from .common import CommonOptions, common_options, process_common_options
from .scan import scan_command


@scan_command.command("list")
@click.argument("scans_dir", default="")
@click.option(
    "--json",
    type=bool,
    is_flag=True,
    default=False,
    help="Output listing as JSON",
)
@common_options
@click.pass_context
def scan_list_command(
    ctx: click.Context,
    scans_dir: str,
    json: bool,
    **common: Unpack[CommonOptions],
) -> None:
    """List the scans within the scans dir."""
    # Process common options
    process_common_options(ctx, common)

    # if there is no scans dir then get it from the project
    if len(scans_dir) == 0:
        scans_dir = read_project().scans or "./scans"

    # list the scans
    scans = sorted(
        scan_list(scans_dir),
        key=lambda scan: scan.spec.timestamp.timestamp(),
        reverse=True,
    )

    if json:
        print(
            dumps(
                [
                    dict(
                        time=scan.spec.timestamp.astimezone().isoformat(),
                        scan=scan.location,
                        status="complete" if scan.complete else "pending",
                        errors=len(scan.errors),
                    )
                    for scan in scans
                ],
                indent=2,
            )
        )
        return

    # create table
    table = Table(
        Column("time", width=22),
        Column("scan"),
        Column("status"),
        Column("errors", justify="right"),
        box=None,
        title_style="bold",
        pad_edge=False,
        padding=(0, 1),
    )

    # populate rows
    for scan in scans:
        table.add_row(
            scan.spec.timestamp.strftime("%d-%b %H:%M:%S %Z"),
            shlex.quote(terminal_path(scan.location)),
            "complete" if scan.complete else "pending",
            str(len(scan.errors)),
        )

    # print
    display().print(table)
