"""scout view bundle: produce a static directory bundle of a project's view."""

import re
from logging import getLogger
from pathlib import Path

import anyio
import click
from typing_extensions import Unpack
from upath import UPath

from inspect_scout._cli.common import (
    CommonOptions,
    common_options,
    process_common_options,
    trust_content_option,
)

from .._scan import top_level_async_init
from .._view._bundle import DEFAULT_SHARD_SIZE, BundleOutputError, bundle_view
from .._view.types import ViewConfig

logger = getLogger(__name__)


def _local_output_dir(_ctx: click.Context, param: click.Parameter, value: Path) -> Path:
    # click.Path turns "s3://bucket/site" into a local "s3:/bucket/site".
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]+:/", str(value)):
        raise click.BadParameter(
            "must be a local directory; upload the bundle to remote storage "
            "after building it",
            param=param,
        )
    return value


def _check_data_dir(location: str | None, option: str) -> None:
    """Reject a local data dir that doesn't exist, rather than bundle nothing."""
    if location is None:
        return
    path = UPath(location)
    if path.protocol in ("", "file", "local") and not path.exists():
        raise click.BadParameter(f"{location} does not exist", param_hint=option)


@click.command("bundle")
@click.argument("project_dir", required=False, default=None)
@click.option(
    "-T",
    "--transcripts",
    type=str,
    default=None,
    help="Location of transcripts to bundle.",
)
@click.option(
    "--scans",
    type=str,
    default=None,
    help="Location of scan results to bundle.",
)
@click.option(
    "-o",
    "--output",
    "output_dir",
    type=click.Path(file_okay=False, path_type=Path),
    callback=_local_output_dir,
    required=True,
    help="Local output directory for the static bundle.",
)
@click.option(
    "--shard-size",
    type=click.IntRange(min=1),
    default=DEFAULT_SHARD_SIZE,
    help="Rows per catalog shard.",
)
@click.option(
    "--max-details",
    type=click.IntRange(min=0),
    default=None,
    help=(
        "Maximum number of scanner detail rows to pre-bake per scanner. "
        "Detail blobs can dominate bundle size for large scans; omit to bake all. "
        "Rows past the cap open without their input and events."
    ),
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help=(
        "Replace the output directory if it is empty or a previous bundle. "
        "Never replaces a directory holding the project, transcripts or scans."
    ),
)
@trust_content_option
@common_options
@click.pass_context
def bundle_command(
    ctx: click.Context,
    project_dir: str | None,
    transcripts: str | None,
    scans: str | None,
    output_dir: Path,
    shard_size: int,
    max_details: int | None,
    force: bool,
    trust_content: bool | None,
    **common: Unpack[CommonOptions],
) -> None:
    """Bundle a project view as a static directory that can be hosted anywhere.

    The bundle contains the frontend SPA plus pre-baked JSON/Arrow files
    representing the project's transcripts and scans. It can be deployed to
    any static host (S3, GitHub Pages, nginx) without the scout backend.
    """
    from inspect_ai._util.path import chdir

    # resolve the output dir before chdir so a relative -o is relative to
    # the invocation directory, not the project dir
    output_dir = output_dir.resolve()

    with chdir(project_dir or "."):
        process_common_options(ctx, common, init_logging=False)
        _check_data_dir(transcripts, "-T/--transcripts")
        _check_data_dir(scans, "--scans")

        from inspect_scout._project._project import read_project

        project = read_project()
        top_level_async_init(common["log_level"])

        config = ViewConfig(
            project=project,
            transcripts_cli=transcripts,
            scans_cli=scans,
            trust_content_cli=trust_content,
        )

        try:
            anyio.run(_run_bundle, config, output_dir, shard_size, max_details, force)
        except BundleOutputError as ex:
            raise click.UsageError(str(ex)) from ex


async def _run_bundle(
    config: ViewConfig,
    output_dir: Path,
    shard_size: int,
    max_details: int | None,
    force: bool,
) -> None:
    await bundle_view(
        config=config,
        output_dir=output_dir,
        shard_size=shard_size,
        max_details=max_details,
        force=force,
    )
