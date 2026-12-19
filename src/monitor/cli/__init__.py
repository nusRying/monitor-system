"""Command-line entry points."""

from monitor.cli.server import main as server_main
from monitor.cli.shell import main as shell_main

__all__ = ["server_main", "shell_main"]
