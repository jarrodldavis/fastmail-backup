from typer.testing import CliRunner

from fastmail_backup.cli import app


def test_export_dry_run_cli_accepts_output_option(tmp_path) -> None:
    result = CliRunner().invoke(app, ["export", "--dry-run", "--output", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "manifest.json").exists()


def test_export_cli_rejects_token_option(tmp_path) -> None:
    result = CliRunner().invoke(app, ["export", "--dry-run", "--token", "secret", "--output", str(tmp_path)])
    assert result.exit_code != 0
    assert "No such option: --token" in result.output


def test_export_cli_rejects_batch_size_option(tmp_path) -> None:
    result = CliRunner().invoke(app, ["export", "--dry-run", "--batch-size", "50", "--output", str(tmp_path)])
    assert result.exit_code != 0
    assert "No such option: --batch-size" in result.output


def test_export_cli_uses_fastmail_api_token_env(monkeypatch, tmp_path) -> None:
    seen = {}

    class FakeClient:
        def __init__(self, token: str) -> None:
            seen["token"] = token

    class FakeExporter:
        def __init__(self, client, page_size: int) -> None:
            del client, page_size

        def export(self, output):
            from fastmail_backup.exporter import ExportSummary

            return ExportSummary(output_dir=output, exported_messages=0, failed_messages=0)

    monkeypatch.setattr("fastmail_backup.cli.FastmailJmapClient", FakeClient)
    monkeypatch.setattr("fastmail_backup.cli.FastmailExporter", FakeExporter)
    monkeypatch.setenv("FASTMAIL_API_TOKEN", "env-secret")

    result = CliRunner().invoke(app, ["export", "--output", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert seen["token"] == "env-secret"
