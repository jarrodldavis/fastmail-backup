import json
import signal
import threading
import time
from pathlib import Path

import pytest

from fastmail_backup.exporter import (
    ExportInterrupted,
    FastmailExporter,
    MessageExportResult,
    PageExportInterrupted,
    build_message_record,
)
from fastmail_backup.jmap import JmapSession


def test_message_record_maps_labels_pin_snooze_and_memo(tmp_path: Path) -> None:
    mailboxes = {
        "m1": {"id": "m1", "name": "Inbox", "role": "inbox"},
        "m2": {"id": "m2", "name": "Snoozed", "role": None},
        "m3": {"id": "m3", "name": "Memos", "role": None},
    }
    email = {
        "id": "e1",
        "blobId": "b1",
        "threadId": "t1",
        "mailboxIds": {"m1": True, "m2": True, "m3": True},
        "keywords": {"$flagged": True},
        "receivedAt": "2025-01-01T00:00:00Z",
        "messageId": ["<m1@example.com>"],
        "subject": "Pinned snoozed memo",
    }
    record = build_message_record(email, mailboxes, tmp_path / "x.eml", tmp_path / "x.json", b"raw", email_export_time())
    assert record["labels"] == ["Inbox", "Snoozed", "Memos"]
    assert record["pin"]["is_pinned"] is True
    assert record["snooze"] == {"status": "snoozed", "datetime": None}
    assert record["memo"] == {"is_memo": True}


def test_memo_record_preserves_standard_email_association_fields(tmp_path: Path) -> None:
    mailboxes = {"memos": {"id": "memos", "name": "Memos", "role": None}}
    email = {
        "id": "memo1",
        "blobId": "b1",
        "threadId": "t1",
        "mailboxIds": {"memos": True},
        "keywords": {},
        "messageId": ["<memo@example.com>"],
        "inReplyTo": ["<original@example.com>"],
        "references": ["<original@example.com>"],
        "subject": "Memo",
    }
    record = build_message_record(email, mailboxes, tmp_path / "memo.eml", tmp_path / "memo.json", b"raw", email_export_time())
    assert record["memo"] == {"is_memo": True}
    assert record["threadId"] == "t1"
    assert record["inReplyTo"] == ["<original@example.com>"]
    assert record["references"] == ["<original@example.com>"]


def test_exporter_records_size_mismatch_as_error(tmp_path: Path) -> None:
    client = MismatchClient()
    summary = FastmailExporter(client, page_size=10).export(tmp_path)
    assert summary.exported_messages == 0
    assert summary.failed_messages == 1
    assert "downloaded 5 bytes" in (tmp_path / "errors.ndjson").read_text()


def test_exporter_records_failed_blob_download_timing(tmp_path: Path) -> None:
    client = FailingDownloadClient()
    summary = FastmailExporter(client, page_size=10).export(tmp_path)

    assert summary.exported_messages == 0
    assert summary.failed_messages == 1
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["metrics"]["seconds"]["blob_download"] > 0
    assert manifest["metrics"]["counts"].get("downloaded_messages", 0) == 0
    assert manifest["metrics"]["counts"].get("downloaded_bytes", 0) == 0
    assert "download failed" in (tmp_path / "errors.ndjson").read_text()


def test_exporter_records_not_found_and_exports_partial_batch(tmp_path: Path) -> None:
    client = PartialNotFoundClient()
    summary = FastmailExporter(client, page_size=10).export(tmp_path)

    assert summary.exported_messages == 1
    assert summary.failed_messages == 1
    assert len(list((tmp_path / "mail").rglob("*.eml"))) == 1
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"id": "missing"' in errors
    assert '"reason": "notFound"' in errors


def test_exporter_anchors_after_last_returned_email_when_page_ends_with_not_found(tmp_path: Path) -> None:
    client = LastIdNotFoundClient()
    summary = FastmailExporter(client, page_size=2).export(tmp_path)

    assert summary.exported_messages == 2
    assert summary.failed_messages == 1
    assert summary.interrupted is False
    assert client.call_many_queries == [
        {"position": 0, "anchor": None, "anchorOffset": None},
        {"position": None, "anchor": "a", "anchorOffset": 1},
        {"position": None, "anchor": "c", "anchorOffset": 1},
    ]
    ids = [json.loads(line)["id"] for line in (tmp_path / "messages.ndjson").read_text().splitlines()]
    assert ids == ["a", "c"]
    assert '"id": "deleted"' in (tmp_path / "errors.ndjson").read_text()


def test_exporter_marks_all_not_found_page_incomplete(tmp_path: Path) -> None:
    client = AllNotFoundPageClient()
    summary = FastmailExporter(client, page_size=2).export(tmp_path)

    assert summary.exported_messages == 0
    assert summary.interrupted is True
    assert client.call_many_queries == [{"position": 0, "anchor": None, "anchorOffset": None}]
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"id": "deleted-a"' in errors
    assert '"id": "deleted-b"' in errors
    assert '"stage": "Email/query+Email/get"' in errors
    assert "no anchorable messages" in errors


def test_exporter_uses_combined_query_get_pages(tmp_path: Path) -> None:
    client = PagedClient(page_size=1)
    summary = FastmailExporter(client, page_size=1).export(tmp_path)

    assert summary.exported_messages == 2
    assert summary.failed_messages == 0
    assert client.call_many_queries == [
        {"position": 0, "anchor": None, "anchorOffset": None},
        {"position": None, "anchor": "a", "anchorOffset": 1},
        {"position": None, "anchor": "b", "anchorOffset": 1},
    ]
    assert client.single_email_query_calls == 0
    assert len(list((tmp_path / "mail").rglob("*.eml"))) == 2


def test_exporter_writes_run_history_metadata(tmp_path: Path) -> None:
    client = ManyMessagesClient(message_count=2)

    summary = FastmailExporter(client, page_size=2).export(tmp_path)

    assert summary.run_id
    assert summary.run_dir == tmp_path / "runs" / summary.run_id
    assert (tmp_path / "manifest.json").exists()
    assert (tmp_path / "messages.ndjson").exists()
    assert (tmp_path / "threads.ndjson").exists()
    assert (tmp_path / "errors.ndjson").exists()
    assert not (summary.run_dir / "messages.ndjson").exists()
    assert not (summary.run_dir / "threads.ndjson").exists()
    root_manifest = json.loads((tmp_path / "manifest.json").read_text())
    run_manifest = json.loads((summary.run_dir / "manifest.json").read_text())
    assert root_manifest == run_manifest
    assert root_manifest["run_id"] == summary.run_id
    assert root_manifest["run_dir"] == str(summary.run_dir)
    assert (summary.run_dir / "errors.ndjson").read_text() == (tmp_path / "errors.ndjson").read_text()


def test_exporter_reports_progress_events(tmp_path: Path) -> None:
    messages: list[str] = []
    client = ManyMessagesClient(message_count=100)

    summary = FastmailExporter(client, page_size=100, progress=messages.append).export(tmp_path)

    assert summary.exported_messages == 100
    assert messages[0:2] == [
        "Loaded 1 mailboxes for test@example.com",
        "Fetched page position=0 count=100 total=100",
    ]
    assert messages[2].startswith("Exported 100/100 messages, 100 downloaded, 0 skipped, 0 failures, ")
    assert messages[3] == "Writing indexes..."


def test_exporter_reports_progress_before_full_page_finishes(tmp_path: Path) -> None:
    client = FrontFastBackSlowClient(message_count=200, fast_count=100)
    progress_events: list[tuple[str, int]] = []

    def record_progress(message: str) -> None:
        progress_events.append((message, client.completed_downloads))

    summary = FastmailExporter(client, page_size=200, download_workers=8, progress=record_progress).export(tmp_path)

    assert summary.exported_messages == 200
    first_100 = next(event for event in progress_events if event[0].startswith("Exported 100/200 messages"))
    assert first_100[1] < 200


def test_exporter_records_page_fetch_error_and_writes_partial_indexes(tmp_path: Path) -> None:
    client = FailingSecondPageClient(page_size=1)
    summary = FastmailExporter(client, page_size=1).export(tmp_path)

    assert summary.exported_messages == 1
    assert summary.failed_messages == 2
    assert summary.interrupted is True
    assert (tmp_path / "manifest.json").exists()
    assert (tmp_path / "messages.ndjson").exists()
    assert (tmp_path / "threads.ndjson").exists()
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["interrupted"] is True
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"stage": "Email/query+Email/get"' in errors
    assert '"position": 1' in errors
    assert '"signal": "page-fetch-error"' in errors
    assert "page exploded" in errors


def test_exporter_records_interrupt_and_writes_partial_indexes(tmp_path: Path) -> None:
    client = InterruptingDownloadClient(page_size=2)

    summary = FastmailExporter(client, page_size=2, download_workers=1).export(tmp_path)

    assert summary.interrupted is True
    assert summary.exported_messages == 1
    assert summary.failed_messages == 1
    assert len(list((tmp_path / "mail").rglob("*.eml"))) == 1
    assert (tmp_path / "manifest.json").exists()
    assert (tmp_path / "messages.ndjson").exists()
    assert (tmp_path / "threads.ndjson").exists()
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"stage": "interrupted"' in errors
    assert '"signal": "SIGINT"' in errors
    assert '"failed_messages": 1' in errors
    assert '"exported_messages": 1' in errors
    assert '"interrupted": true' in (tmp_path / "manifest.json").read_text()


def test_exporter_drains_in_flight_downloads_after_keyboard_interrupt(tmp_path: Path) -> None:
    client = SlowOkInterruptingDownloadClient(page_size=2)

    summary = FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)

    assert summary.interrupted is True
    assert summary.exported_messages == 1
    rows = [json.loads(line) for line in (tmp_path / "messages.ndjson").read_text().splitlines()]
    assert [row["id"] for row in rows] == ["a"]
    assert len(list((tmp_path / "mail").rglob("*.eml"))) == 1
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"signal": "SIGINT"' in errors


def test_exporter_drains_in_flight_downloads_after_main_thread_keyboard_interrupt(tmp_path: Path) -> None:
    client = CountingDelayedManyMessagesClient(message_count=4)
    exporter = MainThreadInterruptExporter(client, page_size=4, download_workers=2)

    summary = exporter.export(tmp_path)

    assert summary.interrupted is True
    assert summary.exported_messages == 2
    assert client.download_count == 2
    rows = [json.loads(line) for line in (tmp_path / "messages.ndjson").read_text().splitlines()]
    assert [row["id"] for row in rows] == ["e0", "e1"]
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["attempted_messages"] == 2
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"signal": "SIGINT"' in errors


def test_exporter_does_not_count_cancelled_page_order_placeholders(tmp_path: Path) -> None:
    client = ManyMessagesClient(message_count=3)
    exporter = PlaceholderInterruptExporter(client, page_size=3, download_workers=2)

    summary = exporter.export(tmp_path)

    assert summary.interrupted is True
    assert summary.exported_messages == 2
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["attempted_messages"] == 2
    assert len((tmp_path / "messages.ndjson").read_text().splitlines()) == 2
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"signal": "SIGINT"' in errors


def test_exporter_records_sigterm_and_writes_partial_indexes(tmp_path: Path) -> None:
    client = SigtermRequestingDownloadClient(page_size=2)

    summary = FastmailExporter(client, page_size=2).export(tmp_path)

    assert summary.interrupted is True
    assert summary.exported_messages == 2
    assert summary.failed_messages == 1
    assert len(list((tmp_path / "mail").rglob("*.eml"))) == 2
    assert client.download_count == 2
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["interrupted"] is True
    assert manifest["checkpoint"] is False
    assert json.loads((summary.run_dir / "manifest.json").read_text())["interrupted"] is True
    assert '"signal": "SIGTERM"' in (summary.run_dir / "errors.ndjson").read_text()
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"stage": "interrupted"' in errors
    assert '"signal": "SIGTERM"' in errors
    assert '"failed_messages": 1' in errors


def test_exporter_checkpoints_indexes_before_final_write(tmp_path: Path) -> None:
    messages: list[str] = []
    client = ManyMessagesClient(message_count=1001)
    exporter = RecordingExporter(client, page_size=1000, progress=messages.append, checkpoint_interval=1000)

    summary = exporter.export(tmp_path)

    assert summary.exported_messages == 1001
    assert "Checkpointing indexes..." in messages
    assert messages.index("Checkpointing indexes...") < messages.index("Writing indexes...")
    assert exporter.checkpoint_writes == [True, False]
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["checkpoint"] is False
    assert manifest["attempted_messages"] == 1001
    assert manifest["skipped_messages"] == 0
    assert manifest["download_workers"] == 8
    assert manifest["elapsed_seconds"] >= 0
    assert manifest["messages_per_second"] >= 0
    assert manifest["metrics"]["counts"]["checkpoint_writes"] == 1
    assert manifest["metrics"]["counts"]["final_index_writes"] == 1
    assert manifest["metrics"]["counts"]["index_writes"] == 2
    assert manifest["metrics"]["seconds"]["checkpoint_write"] >= 0
    assert manifest["metrics"]["seconds"]["final_index_write"] >= 0
    run_manifest = json.loads((summary.run_dir / "manifest.json").read_text())
    assert run_manifest["checkpoint"] is False
    assert run_manifest["run_id"] == summary.run_id


def test_exporter_honors_sigterm_after_checkpoint_boundary(tmp_path: Path) -> None:
    messages: list[str] = []
    client = ManyMessagesClient(message_count=1001)
    exporter = SigtermAfterCheckpointExporter(client, page_size=1001, progress=messages.append, checkpoint_interval=1000)

    summary = exporter.export(tmp_path)

    assert summary.interrupted is True
    assert summary.exported_messages == 1001
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["checkpoint"] is False
    assert manifest["interrupted"] is True
    assert manifest["attempted_messages"] == 1001
    json.loads((tmp_path / "manifest.json").read_text())
    assert len((tmp_path / "messages.ndjson").read_text().splitlines()) == 1001
    assert "Checkpointing indexes..." in messages
    assert "Writing indexes..." in messages


def test_exporter_writes_manifest_last_as_index_commit_marker(monkeypatch, tmp_path: Path) -> None:
    client = ManyMessagesClient(message_count=1)
    exporter = FastmailExporter(client, page_size=1)
    exporter.export(tmp_path)
    original_manifest = json.loads((tmp_path / "manifest.json").read_text())

    client.messages.append(
        sample_test_email("e1", "b-1", "t1", b"Message-ID: <1@example.com>\r\nSubject: 1\r\n\r\nBody\r\n")
    )

    def failing_write_ndjson(path: Path, rows) -> None:
        if path.name == "errors.ndjson":
            raise OSError("index write interrupted")
        from fastmail_backup.storage import write_ndjson

        write_ndjson(path, rows)

    monkeypatch.setattr("fastmail_backup.exporter.write_ndjson", failing_write_ndjson)

    with pytest.raises(OSError, match="index write interrupted"):
        exporter.export(tmp_path)

    assert json.loads((tmp_path / "manifest.json").read_text()) == original_manifest


def test_exporter_honors_sigterm_before_next_page_fetch(tmp_path: Path) -> None:
    client = PagedClient(page_size=1)
    exporter = FastmailExporter(client, page_size=1)
    page_fetches = 0

    def stop_before_second_fetch() -> None:
        nonlocal page_fetches
        page_fetches += 1
        if page_fetches == 2:
            raise ExportInterrupted("SIGTERM")

    pages = exporter.iter_email_pages(client.session, before_page_fetch=stop_before_second_fetch)

    first_page = next(iter(pages))
    assert first_page.position == 0
    with pytest.raises(ExportInterrupted):
        next(pages)
    assert client.call_many_queries == [{"position": 0, "anchor": None, "anchorOffset": None}]


def test_exporter_uses_anchor_paging_when_mailbox_moves(tmp_path: Path) -> None:
    client = MovingMailboxClient()

    summary = FastmailExporter(client, page_size=2).export(tmp_path)

    assert summary.exported_messages == 4
    rows = [json.loads(line) for line in (tmp_path / "messages.ndjson").read_text().splitlines()]
    assert [row["id"] for row in rows] == ["a", "b", "c", "d"]
    assert client.call_many_queries == [
        {"position": 0, "anchor": None, "anchorOffset": None},
        {"position": None, "anchor": "b", "anchorOffset": 1},
        {"position": None, "anchor": "d", "anchorOffset": 1},
    ]


def test_exporter_does_not_stop_anchor_paging_when_total_shrinks(tmp_path: Path) -> None:
    client = ShrinkingTotalClient()

    summary = FastmailExporter(client, page_size=2).export(tmp_path)

    assert summary.exported_messages == 4
    rows = [json.loads(line) for line in (tmp_path / "messages.ndjson").read_text().splitlines()]
    assert [row["id"] for row in rows] == ["a", "b", "c", "d"]
    assert client.call_many_queries == [
        {"position": 0, "anchor": None, "anchorOffset": None},
        {"position": None, "anchor": "b", "anchorOffset": 1},
        {"position": None, "anchor": "d", "anchorOffset": 1},
    ]


def test_exporter_records_anchor_not_found_as_page_fetch_error(tmp_path: Path) -> None:
    client = AnchorNotFoundClient(page_size=1)

    summary = FastmailExporter(client, page_size=1).export(tmp_path)

    assert summary.exported_messages == 1
    assert summary.interrupted is True
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"stage": "Email/query+Email/get"' in errors
    assert '"position": 1' in errors
    assert "anchorNotFound" in errors


def test_exporter_downloads_page_concurrently_and_keeps_index_order(tmp_path: Path) -> None:
    client = DelayedManyMessagesClient(message_count=8)

    summary = FastmailExporter(client, page_size=8, download_workers=4).export(tmp_path)

    assert summary.exported_messages == 8
    assert client.max_active_downloads > 1
    rows = [json.loads(line) for line in (tmp_path / "messages.ndjson").read_text().splitlines()]
    assert [row["id"] for row in rows] == [f"e{index}" for index in range(8)]


def test_exporter_orders_out_of_order_get_results_by_query_ids(tmp_path: Path) -> None:
    client = OutOfOrderGetClient()

    summary = FastmailExporter(client, page_size=3, download_workers=2).export(tmp_path)

    assert summary.exported_messages == 3
    rows = [json.loads(line) for line in (tmp_path / "messages.ndjson").read_text().splitlines()]
    assert [row["id"] for row in rows] == ["a", "b", "c"]


def test_exporter_orders_found_get_results_and_records_missing_ids(tmp_path: Path) -> None:
    client = OutOfOrderGetClient(include_missing=True)

    summary = FastmailExporter(client, page_size=4, download_workers=2).export(tmp_path)

    assert summary.exported_messages == 3
    assert summary.failed_messages == 1
    rows = [json.loads(line) for line in (tmp_path / "messages.ndjson").read_text().splitlines()]
    assert [row["id"] for row in rows] == ["a", "b", "c"]
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"id": "missing"' in errors
    assert '"reason": "notFound"' in errors


def test_exporter_resumes_valid_existing_message_without_download(tmp_path: Path) -> None:
    client = CountingClient(page_size=2)
    first = FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)
    assert first.exported_messages == 2
    assert client.download_count == 2
    first_manifest = json.loads((tmp_path / "manifest.json").read_text())
    expected_bytes = sum(len(message["_raw"]) for message in client.messages)
    assert first_manifest["metrics"]["counts"]["downloaded_messages"] == 2
    assert first_manifest["metrics"]["counts"]["downloaded_bytes"] == expected_bytes
    assert first_manifest["metrics"]["seconds"]["blob_download"] >= 0
    assert first_manifest["metrics"]["seconds"]["raw_write"] >= 0
    assert first_manifest["metrics"]["seconds"]["sidecar_write"] >= 0

    client.download_count = 0
    second = FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)

    assert second.exported_messages == 2
    assert second.skipped_messages == 2
    assert second.messages_per_second == 0
    assert client.download_count == 0
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["skipped_messages"] == 2
    assert manifest["messages_per_second"] == 0
    assert manifest["metrics"]["counts"]["resume_hits"] == 2
    assert manifest["metrics"]["counts"]["skipped_messages"] == 2
    assert manifest["metrics"]["counts"].get("downloaded_messages", 0) == 0
    assert manifest["metrics"]["counts"].get("downloaded_bytes", 0) == 0
    assert manifest["metrics"]["seconds"]["resume_validation"] >= 0
    assert manifest["metrics"]["seconds"]["resume_refresh"] >= 0


def test_exporter_refreshes_metadata_when_resuming_existing_message(tmp_path: Path) -> None:
    client = CountingClient(page_size=2)
    FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)

    client.messages[0]["keywords"] = {"$flagged": True}
    client.download_count = 0
    summary = FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)

    assert summary.skipped_messages == 2
    assert client.download_count == 0
    rows = [json.loads(line) for line in (tmp_path / "messages.ndjson").read_text().splitlines()]
    refreshed = next(row for row in rows if row["id"] == "a")
    assert refreshed["keywords"] == {"$flagged": True}
    assert refreshed["pin"] == {"is_pinned": True}
    sidecar = Path(refreshed["export"]["sidecar_path"])
    assert json.loads(sidecar.read_text())["pin"] == {"is_pinned": True}


def test_exporter_resumes_undated_message_at_epoch_path(tmp_path: Path) -> None:
    client = CountingClient(page_size=2)
    for message in client.messages:
        message.pop("receivedAt", None)
        message.pop("sentAt", None)

    FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)
    eml_paths = sorted((tmp_path / "mail").rglob("*.eml"))
    assert len(eml_paths) == 2
    assert all("/mail/1970/01/" in str(path) for path in eml_paths)
    assert any(path.name.startswith("1970-01-01T000000Z__a__") for path in eml_paths)

    client.download_count = 0
    summary = FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)

    assert summary.skipped_messages == 2
    assert client.download_count == 0
    assert sorted((tmp_path / "mail").rglob("*.eml")) == eml_paths


def test_exporter_redownloads_stale_sidecar_and_no_resume_always_downloads(tmp_path: Path) -> None:
    client = CountingClient(page_size=2)
    FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)
    sidecar = next((tmp_path / "mail").rglob("*__a__*.json"))
    data = json.loads(sidecar.read_text())
    data["blobId"] = "stale"
    sidecar.write_text(json.dumps(data), encoding="utf-8")

    client.download_count = 0
    stale = FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)
    assert stale.skipped_messages == 1
    assert client.download_count == 1

    client.download_count = 0
    forced = FastmailExporter(client, page_size=2, download_workers=2, resume=False).export(tmp_path)
    assert forced.skipped_messages == 0
    assert client.download_count == 2


def test_exporter_redownloads_same_size_corrupt_eml_when_sidecar_has_sha256(tmp_path: Path) -> None:
    client = CountingClient(page_size=2)
    FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)
    path = next((tmp_path / "mail").rglob("*__a__*.eml"))
    original = path.read_bytes()
    path.write_bytes(b"X" * len(original))

    client.download_count = 0
    summary = FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)

    assert summary.skipped_messages == 1
    assert client.download_count == 1
    assert path.read_bytes() == original


def test_exporter_resumes_same_size_eml_when_sidecar_has_no_sha256(tmp_path: Path) -> None:
    client = CountingClient(page_size=2)
    FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)
    sidecar = next((tmp_path / "mail").rglob("*__a__*.json"))
    data = json.loads(sidecar.read_text())
    data["export"].pop("sha256")
    sidecar.write_text(json.dumps(data), encoding="utf-8")
    client.download_count = 0

    summary = FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)

    assert summary.skipped_messages == 2
    assert client.download_count == 0


def test_exporter_records_failed_resume_sidecar_write_timing(monkeypatch, tmp_path: Path) -> None:
    client = CountingClient(page_size=2)
    FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)
    sidecar = next((tmp_path / "mail").rglob("*__a__*.json"))

    def failing_write_json(path: Path, data) -> None:
        if path == sidecar:
            time.sleep(0.001)
            raise OSError("sidecar write failed")
        from fastmail_backup.storage import write_json

        write_json(path, data)

    monkeypatch.setattr("fastmail_backup.exporter.write_json", failing_write_json)
    client.download_count = 0

    summary = FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)

    assert summary.exported_messages == 1
    assert summary.failed_messages == 1
    assert summary.skipped_messages == 1
    assert client.download_count == 0
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["metrics"]["seconds"]["sidecar_write"] > 0
    assert "sidecar write failed" in (tmp_path / "errors.ndjson").read_text()


def test_exporter_no_resume_preserves_existing_eml_when_atomic_replace_fails(monkeypatch, tmp_path: Path) -> None:
    client = CountingClient(page_size=2)
    FastmailExporter(client, page_size=2, download_workers=2).export(tmp_path)
    path = next((tmp_path / "mail").rglob("*__a__*.eml"))
    old_raw = path.read_bytes()

    def failing_atomic_write_bytes(candidate: Path, raw: bytes) -> None:
        if candidate == path:
            raise OSError("replace failed")
        candidate.write_bytes(raw)

    monkeypatch.setattr("fastmail_backup.exporter.atomic_write_bytes", failing_atomic_write_bytes)
    client.download_count = 0

    summary = FastmailExporter(client, page_size=2, download_workers=2, resume=False).export(tmp_path)

    assert summary.exported_messages == 1
    assert summary.failed_messages == 1
    assert client.download_count == 2
    assert path.read_bytes() == old_raw
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["metrics"]["seconds"]["raw_write"] > 0
    assert "replace failed" in (tmp_path / "errors.ndjson").read_text()


def email_export_time():
    from datetime import UTC, datetime

    return datetime(2025, 1, 1, tzinfo=UTC)


class MismatchClient:
    def __init__(self) -> None:
        self.session = JmapSession(
            raw={"capabilities": {}},
            api_url="https://example.invalid/api",
            download_url="https://example.invalid/download/{accountId}/{blobId}/{name}?type={type}",
            username="test@example.com",
            account_id="account",
        )

    def get_session(self) -> JmapSession:
        return self.session

    def call(self, method: str, arguments: dict, call_id: str = "0") -> dict:
        del arguments, call_id
        if method == "Mailbox/get":
            return {"list": [{"id": "inbox", "name": "Inbox", "role": "inbox"}]}
        raise AssertionError(method)

    def call_many(self, method_calls: list[list], using=None) -> dict:
        del using
        query_arguments = method_calls[0][1]
        query_call_id = method_calls[0][2]
        get_call_id = method_calls[1][2]
        page_ids = [] if "anchor" in query_arguments else ["e1"]
        return {
            query_call_id: ("Email/query", {"ids": page_ids, "total": 1}),
            get_call_id: (
                "Email/get",
                {
                    "list": [
                        {
                            "id": "e1",
                            "blobId": "b1",
                            "threadId": "t1",
                            "mailboxIds": {"inbox": True},
                            "keywords": {},
                            "size": 4,
                            "receivedAt": "2025-01-01T00:00:00Z",
                            "subject": "Mismatch",
                        }
                    ]
                    if page_ids
                    else []
                },
            ),
        }

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        del blob_id, media_type, name
        return b"wrong"


class FailingDownloadClient(MismatchClient):
    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        del blob_id, media_type, name
        time.sleep(0.001)
        raise RuntimeError("download failed")


class PartialNotFoundClient:
    def __init__(self) -> None:
        self.session = JmapSession(
            raw={"capabilities": {}},
            api_url="https://example.invalid/api",
            download_url="https://example.invalid/download/{accountId}/{blobId}/{name}?type={type}",
            username="test@example.com",
            account_id="account",
        )
        self.raw = b"Message-ID: <ok@example.com>\r\nSubject: OK\r\n\r\nBody\r\n"

    def get_session(self) -> JmapSession:
        return self.session

    def call(self, method: str, arguments: dict, call_id: str = "0") -> dict:
        del call_id
        if method == "Mailbox/get":
            return {"list": [{"id": "inbox", "name": "Inbox", "role": "inbox"}]}
        raise AssertionError(method)

    def call_many(self, method_calls: list[list], using=None) -> dict:
        del using
        query_arguments = method_calls[0][1]
        query_call_id = method_calls[0][2]
        get_call_id = method_calls[1][2]
        page_ids = [] if "anchor" in query_arguments else ["ok", "missing"]
        return {
            query_call_id: ("Email/query", {"ids": page_ids, "total": 2}),
            get_call_id: (
                "Email/get",
                {
                    "list": [
                        {
                            "id": "ok",
                            "blobId": "b-ok",
                            "threadId": "t1",
                            "mailboxIds": {"inbox": True},
                            "keywords": {},
                            "size": len(self.raw),
                            "receivedAt": "2025-01-01T00:00:00Z",
                            "subject": "OK",
                        }
                    ]
                    if page_ids
                    else [],
                    "notFound": ["missing"] if page_ids else [],
                },
            ),
        }

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        del blob_id, media_type, name
        return self.raw


class PagedClient:
    def __init__(self, page_size: int) -> None:
        self.session = JmapSession(
            raw={"capabilities": {}},
            api_url="https://example.invalid/api",
            download_url="https://example.invalid/download/{accountId}/{blobId}/{name}?type={type}",
            username="test@example.com",
            account_id="account",
        )
        self.messages = [
            sample_test_email("a", "b-a", "t1", b"Message-ID: <a@example.com>\r\nSubject: A\r\n\r\nA\r\n"),
            sample_test_email("b", "b-b", "t2", b"Message-ID: <b@example.com>\r\nSubject: B\r\n\r\nB\r\n"),
        ]
        self.page_size = page_size
        self.call_many_queries = []
        self.single_email_query_calls = 0

    def get_session(self) -> JmapSession:
        return self.session

    def call(self, method: str, arguments: dict, call_id: str = "0") -> dict:
        del arguments, call_id
        if method == "Mailbox/get":
            return {"list": [{"id": "inbox", "name": "Inbox", "role": "inbox"}]}
        if method == "Email/query":
            self.single_email_query_calls += 1
        raise AssertionError(method)

    def call_many(self, method_calls: list[list], using=None) -> dict:
        del using
        query_arguments = method_calls[0][1]
        query_call_id = method_calls[0][2]
        get_arguments = method_calls[1][1]
        get_call_id = method_calls[1][2]
        assert query_arguments["sort"] == [{"property": "receivedAt", "isAscending": True}]
        self.call_many_queries.append(
            {
                "position": query_arguments.get("position"),
                "anchor": query_arguments.get("anchor"),
                "anchorOffset": query_arguments.get("anchorOffset"),
            }
        )
        assert get_arguments["#ids"] == {"resultOf": query_call_id, "name": "Email/query", "path": "/ids"}
        if "anchor" in query_arguments:
            start = next(index + 1 for index, message in enumerate(self.messages) if message["id"] == query_arguments["anchor"])
        else:
            start = query_arguments["position"]
        page = self.messages[start : start + self.page_size]
        return {
            query_call_id: ("Email/query", {"ids": [message["id"] for message in page], "total": len(self.messages)}),
            get_call_id: ("Email/get", {"list": page}),
        }

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        del media_type, name
        return next(message["_raw"] for message in self.messages if message["blobId"] == blob_id)


class FailingSecondPageClient(PagedClient):
    def call_many(self, method_calls: list[list], using=None) -> dict:
        if method_calls[0][1].get("anchor") == "a":
            raise RuntimeError("page exploded")
        return super().call_many(method_calls, using)


class LastIdNotFoundClient(PagedClient):
    def __init__(self) -> None:
        super().__init__(page_size=2)
        self.messages = [
            sample_test_email("a", "b-a", "t1", b"Message-ID: <a@example.com>\r\nSubject: A\r\n\r\nA\r\n"),
            sample_test_email("c", "b-c", "t3", b"Message-ID: <c@example.com>\r\nSubject: C\r\n\r\nC\r\n"),
        ]

    def call_many(self, method_calls: list[list], using=None) -> dict:
        del using
        query_arguments = method_calls[0][1]
        query_call_id = method_calls[0][2]
        get_call_id = method_calls[1][2]
        self.call_many_queries.append(
            {
                "position": query_arguments.get("position"),
                "anchor": query_arguments.get("anchor"),
                "anchorOffset": query_arguments.get("anchorOffset"),
            }
        )
        by_id = {message["id"]: message for message in self.messages}
        if query_arguments.get("anchor") == "deleted":
            raise RuntimeError("anchorNotFound")
        if query_arguments.get("anchor") == "a":
            ids = ["c"]
        elif query_arguments.get("anchor") == "c":
            ids = []
        else:
            ids = ["a", "deleted"]
        get_result = {"list": [by_id[email_id] for email_id in ids if email_id in by_id]}
        if "deleted" in ids:
            get_result["notFound"] = ["deleted"]
        return {
            query_call_id: ("Email/query", {"ids": ids, "total": 3}),
            get_call_id: ("Email/get", get_result),
        }


class AllNotFoundPageClient(PagedClient):
    def __init__(self) -> None:
        super().__init__(page_size=2)
        self.messages = []

    def call_many(self, method_calls: list[list], using=None) -> dict:
        del using
        query_arguments = method_calls[0][1]
        query_call_id = method_calls[0][2]
        get_call_id = method_calls[1][2]
        self.call_many_queries.append(
            {
                "position": query_arguments.get("position"),
                "anchor": query_arguments.get("anchor"),
                "anchorOffset": query_arguments.get("anchorOffset"),
            }
        )
        return {
            query_call_id: ("Email/query", {"ids": ["deleted-a", "deleted-b"], "total": 2}),
            get_call_id: ("Email/get", {"list": [], "notFound": ["deleted-a", "deleted-b"]}),
        }


class ManyMessagesClient(PagedClient):
    def __init__(self, message_count: int) -> None:
        super().__init__(page_size=message_count)
        self.messages = [
            sample_test_email(
                f"e{index}",
                f"b-{index}",
                f"t{index}",
                f"Message-ID: <{index}@example.com>\r\nSubject: {index}\r\n\r\nBody\r\n".encode(),
            )
            for index in range(message_count)
        ]


class CountingClient(PagedClient):
    def __init__(self, page_size: int) -> None:
        super().__init__(page_size)
        self.download_count = 0
        self.download_lock = threading.Lock()

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        with self.download_lock:
            self.download_count += 1
        return super().download_blob(blob_id, media_type, name)


class DelayedManyMessagesClient(ManyMessagesClient):
    def __init__(self, message_count: int) -> None:
        super().__init__(message_count)
        self.active_downloads = 0
        self.max_active_downloads = 0
        self.lock = threading.Lock()

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        with self.lock:
            self.active_downloads += 1
            self.max_active_downloads = max(self.max_active_downloads, self.active_downloads)
        try:
            index = int(blob_id.removeprefix("b-"))
            time.sleep(0.004 * (8 - (index % 8)))
            return super().download_blob(blob_id, media_type, name)
        finally:
            with self.lock:
                self.active_downloads -= 1


class OutOfOrderGetClient(PagedClient):
    def __init__(self, include_missing: bool = False) -> None:
        super().__init__(page_size=4 if include_missing else 3)
        self.include_missing = include_missing
        self.messages = [
            sample_test_email("a", "b-a", "t1", b"Message-ID: <a@example.com>\r\nSubject: A\r\n\r\nA\r\n"),
            sample_test_email("b", "b-b", "t2", b"Message-ID: <b@example.com>\r\nSubject: B\r\n\r\nB\r\n"),
            sample_test_email("c", "b-c", "t3", b"Message-ID: <c@example.com>\r\nSubject: C\r\n\r\nC\r\n"),
        ]

    def call_many(self, method_calls: list[list], using=None) -> dict:
        del using
        query_arguments = method_calls[0][1]
        query_call_id = method_calls[0][2]
        get_call_id = method_calls[1][2]
        if "anchor" in query_arguments:
            ids = []
        elif self.include_missing:
            ids = ["a", "missing", "b", "c"]
        else:
            ids = ["a", "b", "c"]
        by_id = {message["id"]: message for message in self.messages}
        get_list = [by_id[email_id] for email_id in ["c", "a", "b"] if email_id in ids]
        get_result = {"list": get_list}
        if self.include_missing and ids:
            get_result["notFound"] = ["missing"]
        return {
            query_call_id: ("Email/query", {"ids": ids, "total": len(ids)}),
            get_call_id: ("Email/get", get_result),
        }


class MovingMailboxClient(PagedClient):
    def __init__(self) -> None:
        super().__init__(page_size=2)
        self.messages = [
            sample_test_email("a", "b-a", "t1", b"Message-ID: <a@example.com>\r\nSubject: A\r\n\r\nA\r\n"),
            sample_test_email("b", "b-b", "t2", b"Message-ID: <b@example.com>\r\nSubject: B\r\n\r\nB\r\n"),
            sample_test_email("c", "b-c", "t3", b"Message-ID: <c@example.com>\r\nSubject: C\r\n\r\nC\r\n"),
            sample_test_email("d", "b-d", "t4", b"Message-ID: <d@example.com>\r\nSubject: D\r\n\r\nD\r\n"),
        ]

    def call_many(self, method_calls: list[list], using=None) -> dict:
        query_arguments = method_calls[0][1]
        if query_arguments.get("anchor") == "b":
            inserted = sample_test_email("new", "b-new", "t-new", b"Message-ID: <new@example.com>\r\nSubject: New\r\n\r\nNew\r\n")
            if self.messages[0]["id"] != "new":
                self.messages.insert(0, inserted)
        return super().call_many(method_calls, using)


class ShrinkingTotalClient(PagedClient):
    def __init__(self) -> None:
        super().__init__(page_size=2)
        self.messages = [
            sample_test_email("a", "b-a", "t1", b"Message-ID: <a@example.com>\r\nSubject: A\r\n\r\nA\r\n"),
            sample_test_email("b", "b-b", "t2", b"Message-ID: <b@example.com>\r\nSubject: B\r\n\r\nB\r\n"),
            sample_test_email("c", "b-c", "t3", b"Message-ID: <c@example.com>\r\nSubject: C\r\n\r\nC\r\n"),
            sample_test_email("d", "b-d", "t4", b"Message-ID: <d@example.com>\r\nSubject: D\r\n\r\nD\r\n"),
        ]

    def call_many(self, method_calls: list[list], using=None) -> dict:
        responses = super().call_many(method_calls, using)
        query_arguments = method_calls[0][1]
        if query_arguments.get("anchor") == "b":
            query_call_id = method_calls[0][2]
            query_name, query_result = responses[query_call_id]
            responses[query_call_id] = (query_name, {**query_result, "total": 2})
        return responses


class AnchorNotFoundClient(PagedClient):
    def call_many(self, method_calls: list[list], using=None) -> dict:
        if method_calls[0][1].get("anchor") == "a":
            raise RuntimeError("anchorNotFound")
        return super().call_many(method_calls, using)


class CountingDelayedManyMessagesClient(ManyMessagesClient):
    def __init__(self, message_count: int) -> None:
        super().__init__(message_count)
        self.download_count = 0
        self.download_lock = threading.Lock()

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        with self.download_lock:
            self.download_count += 1
        time.sleep(0.03)
        return super().download_blob(blob_id, media_type, name)


class FrontFastBackSlowClient(ManyMessagesClient):
    def __init__(self, message_count: int, fast_count: int) -> None:
        super().__init__(message_count)
        self.fast_count = fast_count
        self.completed_downloads = 0
        self.completed_lock = threading.Lock()

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        index = int(blob_id.removeprefix("b-"))
        if index >= self.fast_count:
            time.sleep(0.02)
        try:
            return super().download_blob(blob_id, media_type, name)
        finally:
            with self.completed_lock:
                self.completed_downloads += 1


class InterruptingDownloadClient(PagedClient):
    def __init__(self, page_size: int) -> None:
        super().__init__(page_size)
        self.download_count = 0

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        self.download_count += 1
        if self.download_count == 2:
            raise KeyboardInterrupt
        return super().download_blob(blob_id, media_type, name)


class SlowOkInterruptingDownloadClient(PagedClient):
    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        if blob_id == "b-a":
            time.sleep(0.03)
            return super().download_blob(blob_id, media_type, name)
        if blob_id == "b-b":
            raise KeyboardInterrupt
        raise AssertionError(blob_id)


class SigtermRequestingDownloadClient(PagedClient):
    def __init__(self, page_size: int) -> None:
        super().__init__(page_size)
        self.download_count = 0

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        self.download_count += 1
        if self.download_count == 2:
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)
        return super().download_blob(blob_id, media_type, name)


class RecordingExporter(FastmailExporter):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.checkpoint_writes: list[bool] = []

    def write_indexes(self, *args, **kwargs) -> None:
        self.checkpoint_writes.append(kwargs["checkpoint"])
        super().write_indexes(*args, **kwargs)


class MainThreadInterruptExporter(FastmailExporter):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.interrupted_wait = False

    def wait_for_page_futures(self, pending):
        if not self.interrupted_wait:
            self.interrupted_wait = True
            deadline = time.monotonic() + 1
            while self.client.download_count < 2 and time.monotonic() < deadline:
                time.sleep(0.001)
            raise KeyboardInterrupt
        return super().wait_for_page_futures(pending)


class PlaceholderInterruptExporter(FastmailExporter):
    def export_email_page(self, output_dir, session, mailboxes, emails, exported_at, stop_requested):
        yield self.export_email_result(output_dir, session, mailboxes, emails[0], exported_at, 0)
        yield MessageExportResult(index=1, email_id="", accounted=False)
        yield self.export_email_result(output_dir, session, mailboxes, emails[2], exported_at, 2)
        raise PageExportInterrupted("SIGINT", [])


class SigtermAfterCheckpointExporter(RecordingExporter):
    def write_indexes(self, *args, **kwargs) -> None:
        super().write_indexes(*args, **kwargs)
        if kwargs["checkpoint"]:
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)


def sample_test_email(email_id: str, blob_id: str, thread_id: str, raw: bytes) -> dict:
    return {
        "id": email_id,
        "blobId": blob_id,
        "threadId": thread_id,
        "mailboxIds": {"inbox": True},
        "keywords": {},
        "size": len(raw),
        "receivedAt": "2025-01-01T00:00:00Z",
        "subject": email_id.upper(),
        "_raw": raw,
    }
