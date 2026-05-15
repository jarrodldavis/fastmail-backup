import os
from getpass import getpass
from pathlib import Path
from typing import Annotated, Optional

import typer

from .config import ExportConfig
from .exporter import FastmailExporter, build_dry_run_export
from .jmap import FastmailJmapClient

app = typer.Typer(help="Export Fastmail mail through JMAP.")


@app.callback()
def main() -> None:
    """Fastmail backup command group."""


@app.command()
def export(
    output: Annotated[
        Path,
        typer.Option(
            "--output",
            "-o",
            help="Output directory. Use /export inside Docker.",
        ),
    ] = Path(os.getenv("FASTMAIL_EXPORT_OUTPUT", "./export")),
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Write a representative sample export without contacting Fastmail.",
        ),
    ] = False,
    page_size: Annotated[
        int,
        typer.Option(
            "--page-size",
            min=1,
            help="Email/query page size.",
        ),
    ] = int(os.getenv("FASTMAIL_EXPORT_PAGE_SIZE", "100")),
    batch_size: Annotated[
        int,
        typer.Option(
            "--batch-size",
            min=1,
            help="Email/get batch size.",
        ),
    ] = int(os.getenv("FASTMAIL_EXPORT_BATCH_SIZE", "50")),
    token: Annotated[
        Optional[str],
        typer.Option(
            "--token",
            envvar="FASTMAIL_API_TOKEN",
            help="Fastmail API token. Prefer FASTMAIL_API_TOKEN; prompted if omitted.",
            hide_input=True,
        ),
    ] = None,
) -> None:
    """Export all Fastmail messages to .eml plus JSON metadata."""
    config = ExportConfig(output=output, page_size=page_size, batch_size=batch_size, dry_run=dry_run)

    if config.dry_run:
        summary = build_dry_run_export(config.output)
        typer.echo(f"Dry-run export complete: {summary.exported_messages} messages in {config.output}")
        return

    if not token:
        token = getpass("Fastmail API token: ")
    if not token:
        raise typer.BadParameter("FASTMAIL_API_TOKEN is required unless --dry-run is used.")

    client = FastmailJmapClient(token=token)
    exporter = FastmailExporter(client=client, page_size=config.page_size, batch_size=config.batch_size)
    summary = exporter.export(config.output)
    typer.echo(
        "Export complete: "
        f"{summary.exported_messages} messages, "
        f"{summary.failed_messages} failures, "
        f"{summary.output_dir}"
    )
