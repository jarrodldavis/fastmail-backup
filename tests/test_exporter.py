import json
import signal
from pathlib import Path

import pytest

from fastmail_backup.exporter import (
    ExportInterrupted,
    FastmailExporter,
    build_message_record,
)
from fastmail_backup.dry_run import build_dry_run_export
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


def test_exporter_records_not_found_and_exports_partial_batch(tmp_path: Path) -> None:
    client = PartialNotFoundClient()
    summary = FastmailExporter(client, page_size=10).export(tmp_path)

    assert summary.exported_messages == 1
    assert summary.failed_messages == 1
    assert len(list((tmp_path / "mail").rglob("*.eml"))) == 1
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"id": "missing"' in errors
    assert '"reason": "notFound"' in errors


def test_exporter_uses_combined_query_get_pages(tmp_path: Path) -> None:
    client = PagedClient(page_size=1)
    summary = FastmailExporter(client, page_size=1).export(tmp_path)

    assert summary.exported_messages == 2
    assert summary.failed_messages == 0
    assert client.call_many_positions == [0, 1]
    assert client.single_email_query_calls == 0
    assert len(list((tmp_path / "mail").rglob("*.eml"))) == 2


def test_exporter_reports_progress_events(tmp_path: Path) -> None:
    messages: list[str] = []
    client = ManyMessagesClient(message_count=100)

    summary = FastmailExporter(client, page_size=100, progress=messages.append).export(tmp_path)

    assert summary.exported_messages == 100
    assert messages == [
        "Loaded 1 mailboxes for test@example.com",
        "Fetched page position=0 count=100 total=100",
        "Exported 100/100 messages, 0 failures",
        "Writing indexes...",
    ]


def test_exporter_records_page_fetch_error_and_writes_partial_indexes(tmp_path: Path) -> None:
    client = FailingSecondPageClient(page_size=1)
    summary = FastmailExporter(client, page_size=1).export(tmp_path)

    assert summary.exported_messages == 1
    assert summary.failed_messages == 1
    assert (tmp_path / "manifest.json").exists()
    assert (tmp_path / "messages.ndjson").exists()
    assert (tmp_path / "threads.ndjson").exists()
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"stage": "Email/query+Email/get"' in errors
    assert '"position": 1' in errors
    assert "page exploded" in errors


def test_exporter_records_interrupt_and_writes_partial_indexes(tmp_path: Path) -> None:
    client = InterruptingDownloadClient(page_size=2)

    summary = FastmailExporter(client, page_size=2).export(tmp_path)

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


def test_exporter_honors_sigterm_after_checkpoint_boundary(tmp_path: Path) -> None:
    messages: list[str] = []
    client = ManyMessagesClient(message_count=1001)
    exporter = SigtermAfterCheckpointExporter(client, page_size=1000, progress=messages.append, checkpoint_interval=1000)

    summary = exporter.export(tmp_path)

    assert summary.interrupted is True
    assert summary.exported_messages == 1000
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["checkpoint"] is False
    assert manifest["interrupted"] is True
    assert manifest["attempted_messages"] == 1000
    json.loads((tmp_path / "manifest.json").read_text())
    assert len((tmp_path / "messages.ndjson").read_text().splitlines()) == 1000
    assert "Checkpointing indexes..." in messages
    assert "Writing indexes..." in messages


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
    assert client.call_many_positions == [0]


def test_dry_run_writes_expected_tree(tmp_path: Path) -> None:
    summary = build_dry_run_export(tmp_path)
    assert summary.exported_messages == 3
    assert (tmp_path / "manifest.json").exists()
    assert (tmp_path / "mailboxes.json").exists()
    assert (tmp_path / "messages.ndjson").exists()
    assert len(list((tmp_path / "mail").rglob("*.eml"))) == 3
    assert len(list((tmp_path / "mail").rglob("*.json"))) == 3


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
        query_call_id = method_calls[0][2]
        get_call_id = method_calls[1][2]
        return {
            query_call_id: ("Email/query", {"ids": ["e1"], "total": 1}),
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
                },
            ),
        }

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        del blob_id, media_type, name
        return b"wrong"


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
        query_call_id = method_calls[0][2]
        get_call_id = method_calls[1][2]
        return {
            query_call_id: ("Email/query", {"ids": ["ok", "missing"], "total": 2}),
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
                    ],
                    "notFound": ["missing"],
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
        self.call_many_positions = []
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
        position = query_arguments["position"]
        self.call_many_positions.append(position)
        assert get_arguments["#ids"] == {"resultOf": query_call_id, "name": "Email/query", "path": "/ids"}
        page = self.messages[position : position + self.page_size]
        return {
            query_call_id: ("Email/query", {"ids": [message["id"] for message in page], "total": len(self.messages)}),
            get_call_id: ("Email/get", {"list": page}),
        }

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        del media_type, name
        return next(message["_raw"] for message in self.messages if message["blobId"] == blob_id)


class FailingSecondPageClient(PagedClient):
    def call_many(self, method_calls: list[list], using=None) -> dict:
        position = method_calls[0][1]["position"]
        if position == 1:
            raise RuntimeError("page exploded")
        return super().call_many(method_calls, using)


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


class InterruptingDownloadClient(PagedClient):
    def __init__(self, page_size: int) -> None:
        super().__init__(page_size)
        self.download_count = 0

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        self.download_count += 1
        if self.download_count == 2:
            raise KeyboardInterrupt
        return super().download_blob(blob_id, media_type, name)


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
