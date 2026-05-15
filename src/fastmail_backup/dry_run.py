from __future__ import annotations

from pathlib import Path
from typing import Any

from .exporter import ExportSummary, FastmailExporter
from .jmap import JmapSession


class DryRunJmapClient:
    """Focused fake JMAP client used only for the user-facing dry run."""

    def __init__(self) -> None:
        self.session = JmapSession(
            raw={"capabilities": {"urn:ietf:params:jmap:mail": {}}},
            api_url="https://example.invalid/jmap/api",
            download_url="https://example.invalid/download/{accountId}/{blobId}/{name}?type={type}",
            username="dry-run@example.com",
            account_id="dry-account",
        )
        self.mailboxes = {
            "inbox": {"id": "inbox", "name": "Inbox", "role": "inbox"},
            "archive": {"id": "archive", "name": "Archive", "role": "archive"},
            "snoozed": {"id": "snoozed", "name": "Snoozed", "role": None},
            "memos": {"id": "memos", "name": "Memos", "role": None},
        }
        self.messages = [
            sample_email("e1", "b1", "t1", {"inbox": True}, {"$seen": True, "$flagged": True}, "Quarterly tickets", "<m1@example.com>"),
            sample_email("e2", "b2", "t1", {"memos": True}, {"$seen": True}, "Memo: Quarterly tickets", "<memo1@example.com>", ["<m1@example.com>"]),
            sample_email("e3", "b3", "t2", {"snoozed": True}, {}, "Renew passport", "<m3@example.com>"),
        ]

    def get_session(self) -> JmapSession:
        return self.session

    def call(self, method: str, arguments: dict[str, Any], method_call_id: str = "0") -> dict[str, Any]:
        del method_call_id
        if method == "Mailbox/get":
            return {"list": list(self.mailboxes.values())}
        raise AssertionError(method)

    def call_many(self, method_calls: list[list[Any]], using: list[str] | None = None) -> dict[str, tuple[str, dict[str, Any]]]:
        del using
        query_method, query_arguments, query_call_id = method_calls[0]
        get_method, _get_arguments, get_call_id = method_calls[1]
        assert query_method == "Email/query"
        assert get_method == "Email/get"

        limit = query_arguments.get("limit", 100)
        ids = [message["id"] for message in self.messages]
        if "anchor" in query_arguments:
            try:
                position = ids.index(query_arguments["anchor"]) + query_arguments.get("anchorOffset", 0)
            except ValueError as exc:
                raise RuntimeError("anchorNotFound") from exc
        else:
            position = query_arguments.get("position", 0)
        page_ids = ids[position : position + limit]
        wanted = set(page_ids)
        return {
            query_call_id: ("Email/query", {"ids": page_ids, "total": len(ids)}),
            get_call_id: ("Email/get", {"list": [message for message in self.messages if message["id"] in wanted]}),
        }

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        del media_type, name
        message = next(item for item in self.messages if item["blobId"] == blob_id)
        return message["_raw"]


def build_dry_run_export(output_dir: Path) -> ExportSummary:
    return FastmailExporter(DryRunJmapClient()).export(output_dir)


def sample_email(
    email_id: str,
    blob_id: str,
    thread_id: str,
    mailbox_ids: dict[str, bool],
    keywords: dict[str, bool],
    subject: str,
    message_id: str,
    references: list[str] | None = None,
) -> dict[str, Any]:
    raw = (
        f"Message-ID: {message_id}\r\n"
        "From: Example <example@example.com>\r\n"
        "To: You <you@example.com>\r\n"
        f"Subject: {subject}\r\n"
        "Date: Wed, 01 Jan 2025 10:00:00 +0000\r\n"
        "\r\n"
        f"Sample body for {subject}.\r\n"
    ).encode()
    return {
        "id": email_id,
        "blobId": blob_id,
        "threadId": thread_id,
        "mailboxIds": mailbox_ids,
        "keywords": keywords,
        "size": len(raw),
        "receivedAt": "2025-01-01T10:00:00Z",
        "sentAt": "2025-01-01T10:00:00Z",
        "messageId": [message_id],
        "inReplyTo": references or [],
        "references": references or [],
        "sender": [],
        "from": [{"name": "Example", "email": "example@example.com"}],
        "to": [{"name": "You", "email": "you@example.com"}],
        "cc": [],
        "bcc": [],
        "replyTo": [],
        "subject": subject,
        "hasAttachment": False,
        "preview": f"Sample body for {subject}.",
        "bodyStructure": None,
        "textBody": [],
        "htmlBody": [],
        "attachments": [],
        "_raw": raw,
    }
