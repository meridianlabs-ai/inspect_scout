import click
from inspect_ai._util.error import set_exception_hook

from .. import __version__
from .._scan import init_environment
from .db import db_command
from .import_command import import_command
from .info import info_command
from .scan import scan_command
from .scan_complete import scan_complete_command
from .scan_list import scan_list_command
from .scan_results import scan_results_command
from .scan_resume import scan_resume_command
from .scan_status import scan_status_command
from .trace import trace_command
from .view import view_command


@click.group()
@click.version_option(version=__version__, prog_name="scout")
def scout() -> None:
    """Scout CLI - scan and view transcripts."""


scout.add_command(scan_command)
scan_command.add_command(scan_resume_command)
scan_command.add_command(scan_complete_command)
scan_command.add_command(scan_list_command)
scan_command.add_command(scan_results_command)
scan_command.add_command(scan_status_command)
scout.add_command(import_command)
scout.add_command(view_command)
scout.add_command(trace_command)
scout.add_command(info_command)
scout.add_command(db_command)


def main() -> None:
    init_environment()
    set_exception_hook()
    scout()  # pylint: disable=no-value-for-parameter


if __name__ == "__main__":
    main()
