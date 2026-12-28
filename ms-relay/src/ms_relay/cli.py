"""Use the shared parser, adding terminal styling only for interactive output."""

import json

import typer
from rich.console import Console

from .standalone_entry import main


def display(data):
    console = Console()
    if console.is_terminal:
        console.print_json(data=data)
    else:
        typer.echo(json.dumps(data, indent=2))


def app():
    raise SystemExit(main(render=display))
