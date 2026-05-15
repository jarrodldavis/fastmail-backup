import os
import subprocess
from getpass import getpass
from pathlib import Path
from typing import Annotated

import typer

from .config import ExportConfig
from .dry_run import build_dry_run_export
from .exporter import FastmailExporter
from .jmap import FastmailJmapClient

app = typer.Typer(help="Export Fastmail mail through JMAP.")

OP_ITEM_ENV = "FASTMAIL_API_TOKEN_1PASSWORD_ITEM"
OP_FIELD_ENV = "FASTMAIL_API_TOKEN_1PASSWORD_FIELD"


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
    ] = int(os.getenv("FASTMAIL_EXPORT_PAGE_SIZE", "500")),
    download_workers: Annotated[
        int,
        typer.Option(
            "--download-workers",
            min=1,
            help="Concurrent raw message downloads.",
        ),
    ] = int(os.getenv("FASTMAIL_EXPORT_DOWNLOAD_WORKERS", "8")),
    checkpoint_interval: Annotated[
        int,
        typer.Option(
            "--checkpoint-interval",
            min=0,
            help="Attempted-message interval for checkpoint indexes; 0 disables checkpoints.",
        ),
    ] = int(os.getenv("FASTMAIL_EXPORT_CHECKPOINT_INTERVAL", "1000")),
    resume: Annotated[
        bool,
        typer.Option(
            "--resume/--no-resume",
            help="Reuse valid existing .eml and sidecar files.",
        ),
    ] = True,
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            help="Suppress progress output.",
        ),
    ] = False,
) -> None:
    """Export all Fastmail messages to .eml plus JSON metadata."""
    config = ExportConfig(
        output=output,
        page_size=page_size,
        download_workers=download_workers,
        checkpoint_interval=checkpoint_interval,
        dry_run=dry_run,
        quiet=quiet,
        resume=resume,
    )

    if config.dry_run:
        summary = build_dry_run_export(config.output)
        typer.echo(f"Dry-run export complete: {summary.exported_messages} messages in {config.output}")
        return

    token = resolve_api_token()
    if token is None:
        raise typer.BadParameter("FASTMAIL_API_TOKEN is required unless --dry-run is used.")

    client = FastmailJmapClient(token=token)
    progress = None if config.quiet else echo_progress
    exporter = FastmailExporter(
        client=client,
        page_size=config.page_size,
        progress=progress,
        download_workers=config.download_workers,
        resume=config.resume,
        checkpoint_interval=config.checkpoint_interval,
    )
    summary = exporter.export(config.output)
    status = "interrupted" if summary.interrupted else "complete"
    typer.echo(
        f"Export {status}: "
        f"{summary.exported_messages} messages, "
        f"{summary.skipped_messages} skipped, "
        f"{summary.failed_messages} failures, "
        f"{summary.messages_per_second:.2f} msg/s, "
        f"{summary.output_dir}"
    )
    if summary.failed_messages > 0 or summary.interrupted:
        raise typer.Exit(1)


def resolve_api_token() -> str | None:
    token = os.environ.get("FASTMAIL_API_TOKEN")
    if token:
        return token

    op_item = os.environ.get(OP_ITEM_ENV)
    op_field = os.environ.get(OP_FIELD_ENV)
    if op_item or op_field:
        if not op_item or not op_field:
            raise typer.BadParameter(f"{OP_ITEM_ENV} and {OP_FIELD_ENV} must be set together.")
        return read_1password_field(op_item, op_field)

    prompted = getpass("Fastmail API token: ")
    return prompted or None


def read_1password_field(item_name: str, field_name: str) -> str:
    try:
        result = subprocess.run(
            ["op", "item", "get", item_name, "--reveal", "--fields", field_name],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise typer.BadParameter("1Password CLI 'op' was not found.") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout).strip()
        message = f"1Password CLI lookup failed: {detail}" if detail else "1Password CLI lookup failed."
        raise typer.BadParameter(message) from exc

    token = result.stdout.strip()
    if not token:
        raise typer.BadParameter("1Password CLI returned an empty API token.")
    return token


def echo_progress(message: str) -> None:
    typer.echo(message, err=True)
