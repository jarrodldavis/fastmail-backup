from pathlib import Path

import pytest

from fastmail_backup.exporter import (
    FastmailExporter,
    attach_memo_links,
    build_message_record,
    build_dry_run_export,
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
    assert record["memo"]["is_memo"] is True


def test_memo_links_use_references_and_thread() -> None:
    records = [
        {
            "id": "e1",
            "threadId": "t1",
            "messageId": ["<original@example.com>"],
            "inReplyTo": [],
            "references": [],
            "memo": {"is_memo": False, "related_message_ids": []},
        },
        {
            "id": "memo1",
            "threadId": "t1",
            "messageId": ["<memo@example.com>"],
            "inReplyTo": ["<original@example.com>"],
            "references": ["<original@example.com>"],
            "memo": {"is_memo": True, "related_message_ids": []},
        },
    ]
    linked = attach_memo_links(records, {})
    assert linked[1]["memo"]["related_message_ids"] == ["e1"]


def test_exporter_records_size_mismatch_as_error(tmp_path: Path) -> None:
    client = MismatchClient()
    summary = FastmailExporter(client, page_size=10, batch_size=10).export(tmp_path)
    assert summary.exported_messages == 0
    assert summary.failed_messages == 1
    assert "downloaded 5 bytes" in (tmp_path / "errors.ndjson").read_text()


def test_exporter_records_not_found_and_exports_partial_batch(tmp_path: Path) -> None:
    client = PartialNotFoundClient()
    summary = FastmailExporter(client, page_size=10, batch_size=10).export(tmp_path)

    assert summary.exported_messages == 1
    assert summary.failed_messages == 1
    assert len(list((tmp_path / "mail").rglob("*.eml"))) == 1
    errors = (tmp_path / "errors.ndjson").read_text()
    assert '"id": "missing"' in errors
    assert '"reason": "notFound"' in errors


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
        if method == "Email/query":
            return {"ids": ["e1"], "total": 1}
        if method == "Email/get":
            return {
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
            }
        raise AssertionError(method)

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
        if method == "Email/query":
            return {"ids": ["ok", "missing"], "total": 2}
        if method == "Email/get":
            assert arguments["ids"] == ["ok", "missing"]
            return {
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
            }
        raise AssertionError(method)

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        del blob_id, media_type, name
        return self.raw
