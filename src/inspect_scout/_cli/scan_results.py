from json import dumps

import click
from inspect_ai._util.rich import clean_control_characters
from typing_extensions import Unpack

from .._scanresults import scan_results_df
from .common import CommonOptions, common_options, process_common_options
from .scan import scan_command


@scan_command.command("results")
@click.argument("scan_location")
@click.option("--scanner", help="Show results for a single scanner.")
@click.option("--json", is_flag=True, help="Output scan status and results as JSON.")
@common_options
@click.pass_context
def scan_results_command(
    ctx: click.Context,
    scan_location: str,
    scanner: str | None,
    json: bool,
    **common: Unpack[CommonOptions],
) -> None:
    """Print the results of a scan, grouped by scanner."""
    process_common_options(ctx, common)
    try:
        results = scan_results_df(scan_location)
    except FileNotFoundError as e:
        raise click.ClickException(str(e)) from e
    scanners = results.scanners
    if scanner is not None:
        if scanner not in scanners:
            raise click.BadParameter(
                f"Unknown scanner: {scanner}", param_hint="--scanner"
            )
        scanners = {scanner: scanners[scanner]}

    if json:
        groups = []
        for name, df in scanners.items():
            rows = df.to_json(orient="records", date_format="iso", double_precision=15)
            groups.append(f"{dumps(name)}:{rows}")
        click.echo(
            f'{{"location":{dumps(results.location)},"complete":{dumps(results.complete)},'
            '"scanners":{' + ",".join(groups) + "}}"
        )
        return

    if not scanners:
        click.echo("No results.")
        return

    columns = ["transcript_id", "label", "value", "answer", "explanation", "scan_error"]
    for name, df in scanners.items():
        click.echo(clean_control_characters(name))
        table = df.filter(items=columns).dropna(axis=1, how="all")
        text = (
            table.to_string(index=False, max_colwidth=80)
            if not table.empty
            else "No results."
        )
        click.echo(clean_control_characters(text))
