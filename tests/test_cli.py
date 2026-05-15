from typer.testing import CliRunner

from fastmail_backup.cli import app


def test_export_dry_run_cli_accepts_output_option(tmp_path) -> None:
    result = CliRunner().invoke(app, ["export", "--dry-run", "--output", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "manifest.json").exists()
