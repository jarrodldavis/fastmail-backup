from typer.testing import CliRunner

from fastmail_backup.cli import app


def test_export_cli_uses_fastmail_api_token_env(monkeypatch, tmp_path) -> None:
    seen = {}

    class FakeClient:
        def __init__(self, token: str, **kwargs) -> None:
            seen["token"] = token

    class FakeExporter:
        def __init__(self, client, **kwargs) -> None:
            del client, kwargs

        def export(self, output):
            from fastmail_backup.exporter import ExportSummary

            return ExportSummary(output_dir=output, exported_messages=0, failed_messages=0)

    monkeypatch.setattr("fastmail_backup.cli.FastmailJmapClient", FakeClient)
    monkeypatch.setattr("fastmail_backup.cli.FastmailExporter", FakeExporter)
    monkeypatch.setenv("FASTMAIL_API_TOKEN", "env-secret")

    result = CliRunner().invoke(app, ["export", "--output", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert seen["token"] == "env-secret"


def test_export_cli_wires_progress_by_default(monkeypatch, tmp_path) -> None:
    seen = {}

    class FakeClient:
        def __init__(self, token: str, **kwargs) -> None:
            del token, kwargs

    class FakeExporter:
        def __init__(self, client, **kwargs) -> None:
            del client
            seen["progress"] = kwargs.get("progress")

        def export(self, output):
            from fastmail_backup.exporter import ExportSummary

            return ExportSummary(output_dir=output, exported_messages=0, failed_messages=0)

    monkeypatch.setattr("fastmail_backup.cli.FastmailJmapClient", FakeClient)
    monkeypatch.setattr("fastmail_backup.cli.FastmailExporter", FakeExporter)
    monkeypatch.setenv("FASTMAIL_API_TOKEN", "env-secret")

    result = CliRunner().invoke(app, ["export", "--output", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert seen["progress"] is not None


def test_export_cli_quiet_uses_no_progress(monkeypatch, tmp_path) -> None:
    seen = {}

    class FakeClient:
        def __init__(self, token: str, **kwargs) -> None:
            del token, kwargs

    class FakeExporter:
        def __init__(self, client, **kwargs) -> None:
            del client
            seen["progress"] = kwargs.get("progress")

        def export(self, output):
            from fastmail_backup.exporter import ExportSummary

            return ExportSummary(output_dir=output, exported_messages=0, failed_messages=0)

    monkeypatch.setattr("fastmail_backup.cli.FastmailJmapClient", FakeClient)
    monkeypatch.setattr("fastmail_backup.cli.FastmailExporter", FakeExporter)
    monkeypatch.setenv("FASTMAIL_API_TOKEN", "env-secret")

    result = CliRunner().invoke(app, ["export", "--quiet", "--output", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert seen["progress"] is None


def test_export_cli_uses_1password_lookup(monkeypatch, tmp_path) -> None:
    seen = {}

    class FakeClient:
        def __init__(self, token: str, **kwargs) -> None:
            seen["token"] = token

    class FakeExporter:
        def __init__(self, client, **kwargs) -> None:
            del client, kwargs

        def export(self, output):
            from fastmail_backup.exporter import ExportSummary

            return ExportSummary(output_dir=output, exported_messages=0, failed_messages=0)

    def fake_read_1password_field(item_name: str, field_name: str) -> str:
        seen["op"] = (item_name, field_name)
        return "op-secret"

    monkeypatch.setattr("fastmail_backup.cli.FastmailJmapClient", FakeClient)
    monkeypatch.setattr("fastmail_backup.cli.FastmailExporter", FakeExporter)
    monkeypatch.setattr("fastmail_backup.cli.read_1password_field", fake_read_1password_field)
    monkeypatch.delenv("FASTMAIL_API_TOKEN", raising=False)
    monkeypatch.setenv("FASTMAIL_API_TOKEN_1PASSWORD_ITEM", "Fastmail")
    monkeypatch.setenv("FASTMAIL_API_TOKEN_1PASSWORD_FIELD", "api token")

    result = CliRunner().invoke(app, ["export", "--output", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert seen["op"] == ("Fastmail", "api token")
    assert seen["token"] == "op-secret"


def test_export_cli_requires_complete_1password_lookup(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("FASTMAIL_API_TOKEN", raising=False)
    monkeypatch.setenv("FASTMAIL_API_TOKEN_1PASSWORD_ITEM", "Fastmail")
    monkeypatch.delenv("FASTMAIL_API_TOKEN_1PASSWORD_FIELD", raising=False)

    result = CliRunner().invoke(app, ["export", "--output", str(tmp_path)])

    assert result.exit_code != 0
    assert "must be set together" in result.output


def test_export_cli_requires_configured_api_token(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("FASTMAIL_API_TOKEN", raising=False)
    monkeypatch.delenv("FASTMAIL_API_TOKEN_1PASSWORD_ITEM", raising=False)
    monkeypatch.delenv("FASTMAIL_API_TOKEN_1PASSWORD_FIELD", raising=False)

    result = CliRunner().invoke(app, ["export", "--output", str(tmp_path)])

    assert result.exit_code != 0
    assert "FASTMAIL_API_TOKEN is required" in result.output


def test_export_cli_passes_performance_options(monkeypatch, tmp_path) -> None:
    seen = {}

    class FakeClient:
        def __init__(self, token: str, **kwargs) -> None:
            del token
            seen["client"] = kwargs

    class FakeExporter:
        def __init__(self, client, **kwargs) -> None:
            del client
            seen["exporter"] = kwargs

        def export(self, output):
            from fastmail_backup.exporter import ExportSummary

            return ExportSummary(output_dir=output, exported_messages=0, failed_messages=0)

    monkeypatch.setattr("fastmail_backup.cli.FastmailJmapClient", FakeClient)
    monkeypatch.setattr("fastmail_backup.cli.FastmailExporter", FakeExporter)
    monkeypatch.setenv("FASTMAIL_API_TOKEN", "env-secret")

    result = CliRunner().invoke(
        app,
        [
            "export",
            "--output",
            str(tmp_path),
            "--page-size",
            "321",
            "--download-workers",
            "4",
            "--blob-clients",
            "3",
            "--no-http2",
            "--checkpoint-interval",
            "777",
            "--no-resume",
        ],
    )

    assert result.exit_code == 0, result.output
    assert seen["client"]["blob_clients"] == 3
    assert seen["client"]["http2"] is False
    assert seen["exporter"]["page_size"] == 321
    assert seen["exporter"]["download_workers"] == 4
    assert seen["exporter"]["checkpoint_interval"] == 777
    assert seen["exporter"]["resume"] is False


def test_export_cli_rejects_invalid_blob_clients(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("FASTMAIL_API_TOKEN", "env-secret")

    result = CliRunner().invoke(app, ["export", "--output", str(tmp_path), "--blob-clients", "0"])

    assert result.exit_code != 0
    assert "--blob-clients" in result.output


def test_export_cli_exits_nonzero_when_export_has_failures(monkeypatch, tmp_path) -> None:
    class FakeClient:
        def __init__(self, token: str, **kwargs) -> None:
            del token, kwargs

    class FakeExporter:
        def __init__(self, client, **kwargs) -> None:
            del client, kwargs

        def export(self, output):
            from fastmail_backup.exporter import ExportSummary

            return ExportSummary(output_dir=output, exported_messages=1, failed_messages=1)

    monkeypatch.setattr("fastmail_backup.cli.FastmailJmapClient", FakeClient)
    monkeypatch.setattr("fastmail_backup.cli.FastmailExporter", FakeExporter)
    monkeypatch.setenv("FASTMAIL_API_TOKEN", "env-secret")

    result = CliRunner().invoke(app, ["export", "--output", str(tmp_path)])

    assert result.exit_code == 1
    assert "1 failures" in result.output


def test_export_cli_exits_nonzero_when_export_is_interrupted(monkeypatch, tmp_path) -> None:
    class FakeClient:
        def __init__(self, token: str, **kwargs) -> None:
            del token, kwargs

    class FakeExporter:
        def __init__(self, client, **kwargs) -> None:
            del client, kwargs

        def export(self, output):
            from fastmail_backup.exporter import ExportSummary

            return ExportSummary(output_dir=output, exported_messages=1, failed_messages=0, interrupted=True)

    monkeypatch.setattr("fastmail_backup.cli.FastmailJmapClient", FakeClient)
    monkeypatch.setattr("fastmail_backup.cli.FastmailExporter", FakeExporter)
    monkeypatch.setenv("FASTMAIL_API_TOKEN", "env-secret")

    result = CliRunner().invoke(app, ["export", "--output", str(tmp_path)])

    assert result.exit_code == 1
    assert "Export interrupted" in result.output
