#!/usr/bin/env python3
"""Fetch a frame from the running capture-card-viewer HTTP server and save it to disk."""

import json
import logging
import urllib.request
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

import typer
from rich.console import Console
from rich.logging import RichHandler

DEFAULT_OUT_PATH = Path(__file__).resolve().parent / "captures" / "latest_capture.png"

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    handlers=[RichHandler(rich_tracebacks=True, show_path=False)],
)
logger = logging.getLogger("grab-frame")
console = Console()

cli = typer.Typer(
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Grab a frame from capture-card-viewer.",
)


@cli.command()
def grab(
    port: Annotated[
        int, typer.Option("--port", help="Viewer HTTP port.")
    ] = 8765,
    width: Annotated[
        int, typer.Option("--width", help="Output width (0 = native).")
    ] = 1280,
    out: Annotated[
        Path, typer.Option("--out", help="Output PNG path.")
    ] = DEFAULT_OUT_PATH,
) -> None:
    params = {"width": str(width), "out": str(out)}
    url = f"http://127.0.0.1:{port}/save?{urlencode(params)}"

    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        console.print_json(data=data)
    except Exception as exc:
        logger.error("Failed to grab frame from %s: %s", url, exc)
        raise typer.Exit(code=1)


if __name__ == "__main__":
    cli()
