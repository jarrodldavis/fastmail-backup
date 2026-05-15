from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from .jmap import JmapSession
from .storage import message_path, sha256_bytes, utc_now, write_json, write_ndjson

EMAIL_PROPERTIES = [
    "id",
    "blobId",
    "threadId",
    "mailboxIds",
    "keywords",
    "size",
    "receivedAt",
    "sentAt",
    "messageId",
    "inReplyTo",
    "references",
    "sender",
    "from",
    "to",
    "cc",
    "bcc",
    "replyTo",
    "subject",
    "hasAttachment",
    "preview",
    "bodyStructure",
    "textBody",
    "htmlBody",
    "attachments",
]


@dataclass(frozen=True)
class ExportSummary:
    output_dir: Path
    exported_messages: int
    failed_messages: int


@dataclass(frozen=True)
class EmailGetResult:
    ids: list[str]
    emails: list[dict[str, Any]]
    not_found: list[str]


class FastmailExporter:
    def __init__(self, client: Any, page_size: int = 100, batch_size: int = 50) -> None:
        self.client = client
        self.page_size = page_size
        self.batch_size = batch_size

    def export(self, output_dir: Path) -> ExportSummary:
        started_at = utc_now()
        output_dir.mkdir(parents=True, exist_ok=True)

        session = self.client.get_session()
        mailboxes = self.fetch_mailboxes(session)

        records: list[dict[str, Any]] = []
        thread_rows: dict[str, list[str]] = defaultdict(list)
        errors: list[dict[str, Any]] = []
        for email_result in self.iter_email_pages(session):
            batch_ids = email_result.ids
            try:
                returned_ids = {email["id"] for email in email_result.emails}
                missing_ids = sorted(set(batch_ids) - returned_ids - set(email_result.not_found))
                for email_id in [*email_result.not_found, *missing_ids]:
                    errors.append({"stage": "Email/get", "id": email_id, "reason": "notFound"})

                for email in email_result.emails:
                    try:
                        record = self.export_email(output_dir, session, mailboxes, email, started_at)
                        records.append(record)
                        if record.get("threadId"):
                            thread_rows[record["threadId"]].append(record["id"])
                    except Exception as exc:  # noqa: BLE001
                        errors.append({"stage": "download", "id": email.get("id"), "error": str(exc)})
            except Exception as exc:  # noqa: BLE001 - keep export moving and record context.
                errors.append({"stage": "Email/query+Email/get", "ids": batch_ids, "error": str(exc)})
                continue

        self.write_indexes(output_dir, session, mailboxes, records, thread_rows, errors, started_at)
        return ExportSummary(output_dir=output_dir, exported_messages=len(records), failed_messages=len(errors))

    def fetch_mailboxes(self, session: JmapSession) -> dict[str, dict[str, Any]]:
        result = self.client.call("Mailbox/get", {"accountId": session.account_id, "ids": None}, "mailboxes")
        return {mailbox["id"]: mailbox for mailbox in result.get("list", [])}

    def iter_email_pages(self, session: JmapSession) -> Iterable[EmailGetResult]:
        position = 0
        while True:
            query_call_id = f"query-{position}"
            get_call_id = f"emails-{position}"
            responses = self.client.call_many(
                [
                    [
                        "Email/query",
                        {
                            "accountId": session.account_id,
                            "collapseThreads": False,
                            "position": position,
                            "limit": self.page_size,
                            "calculateTotal": True,
                            "sort": [{"property": "receivedAt", "isAscending": False}],
                        },
                        query_call_id,
                    ],
                    [
                        "Email/get",
                        {
                            "accountId": session.account_id,
                            "#ids": {"resultOf": query_call_id, "name": "Email/query", "path": "/ids"},
                            "properties": EMAIL_PROPERTIES,
                        },
                        get_call_id,
                    ],
                ]
            )
            _query_name, query_result = responses[query_call_id]
            _get_name, get_result = responses[get_call_id]
            page_ids = query_result.get("ids", [])
            if page_ids:
                yield EmailGetResult(
                    ids=page_ids,
                    emails=get_result.get("list", []),
                    not_found=get_result.get("notFound", []),
                )
            position += len(page_ids)
            total = query_result.get("total")
            if not page_ids or (total is not None and position >= total):
                break

    def fetch_emails(self, session: JmapSession, ids: list[str]) -> EmailGetResult:
        result = self.client.call(
            "Email/get",
            {"accountId": session.account_id, "ids": ids, "properties": EMAIL_PROPERTIES},
            "emails",
        )
        return EmailGetResult(ids=ids, emails=result.get("list", []), not_found=result.get("notFound", []))

    def export_email(
        self,
        output_dir: Path,
        session: JmapSession,
        mailboxes: dict[str, dict[str, Any]],
        email: dict[str, Any],
        exported_at: datetime,
    ) -> dict[str, Any]:
        path = message_path(output_dir, email, exported_at)
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = self.client.download_blob(email["blobId"], "message/rfc822", f"{email['id']}.eml")
        expected_size = email.get("size")
        if expected_size is not None and len(raw) != expected_size:
            raise ValueError(f"downloaded {len(raw)} bytes but JMAP size is {expected_size}")
        path.write_bytes(raw)

        sidecar_path = path.with_suffix(".json")
        record = build_message_record(
            email=email,
            mailboxes=mailboxes,
            eml_path=path,
            sidecar_path=sidecar_path,
            raw=raw,
            exported_at=exported_at,
        )
        write_json(sidecar_path, record)
        return record

    def write_indexes(
        self,
        output_dir: Path,
        session: JmapSession,
        mailboxes: dict[str, dict[str, Any]],
        records: list[dict[str, Any]],
        thread_rows: dict[str, list[str]],
        errors: list[dict[str, Any]],
        started_at: datetime,
    ) -> None:
        finished_at = utc_now()
        manifest = {
            "export_version": 1,
            "started_at": started_at.isoformat().replace("+00:00", "Z"),
            "finished_at": finished_at.isoformat().replace("+00:00", "Z"),
            "username": session.username,
            "account_id": session.account_id,
            "capabilities": session.raw.get("capabilities", {}),
            "total_messages": len(records),
            "failed_messages": len(errors),
        }
        write_json(output_dir / "manifest.json", manifest)
        write_json(output_dir / "mailboxes.json", mailboxes)
        write_ndjson(output_dir / "messages.ndjson", records)
        write_ndjson(output_dir / "threads.ndjson", build_thread_rows(thread_rows))
        write_ndjson(output_dir / "errors.ndjson", errors)


def build_message_record(
    email: dict[str, Any],
    mailboxes: dict[str, dict[str, Any]],
    eml_path: Path,
    sidecar_path: Path,
    raw: bytes,
    exported_at: datetime,
) -> dict[str, Any]:
    mailbox_ids = sorted((email.get("mailboxIds") or {}).keys())
    mailbox_names = [mailboxes.get(mailbox_id, {}).get("name", mailbox_id) for mailbox_id in mailbox_ids]
    keywords = email.get("keywords") or {}
    # Fastmail documents memos as regular replies in a "Memos" folder and
    # snoozed messages as visible in a "Snoozed" mailbox for third-party apps.
    is_memo = has_named_mailbox(mailbox_ids, mailboxes, {"memo", "memos"})
    is_snoozed = has_named_mailbox(mailbox_ids, mailboxes, {"snoozed"})
    return {
        "id": email["id"],
        "blobId": email.get("blobId"),
        "threadId": email.get("threadId"),
        "messageId": email.get("messageId") or [],
        "inReplyTo": email.get("inReplyTo") or [],
        "references": email.get("references") or [],
        "subject": email.get("subject"),
        "receivedAt": email.get("receivedAt"),
        "sentAt": email.get("sentAt"),
        "participants": {
            "sender": email.get("sender") or [],
            "from": email.get("from") or [],
            "to": email.get("to") or [],
            "cc": email.get("cc") or [],
            "bcc": email.get("bcc") or [],
            "replyTo": email.get("replyTo") or [],
        },
        "mailboxes": [{"id": mailbox_id, "name": mailboxes.get(mailbox_id, {}).get("name", mailbox_id)} for mailbox_id in mailbox_ids],
        "labels": mailbox_names,
        "keywords": keywords,
        "pin": {"is_pinned": keywords.get("$flagged") is True},
        "snooze": {"status": "snoozed" if is_snoozed else "none", "datetime": None},
        "memo": {"is_memo": is_memo},
        "hasAttachment": email.get("hasAttachment"),
        "preview": email.get("preview"),
        "body": {
            "bodyStructure": email.get("bodyStructure"),
            "textBody": email.get("textBody") or [],
            "htmlBody": email.get("htmlBody") or [],
            "attachments": email.get("attachments") or [],
        },
        "export": {
            "eml_path": str(eml_path),
            "sidecar_path": str(sidecar_path),
            "size": len(raw),
            "sha256": sha256_bytes(raw),
            "exported_at": exported_at.isoformat().replace("+00:00", "Z"),
        },
    }


def build_thread_rows(thread_rows: dict[str, list[str]]) -> list[dict[str, Any]]:
    return [{"threadId": thread_id, "messageIds": ids} for thread_id, ids in sorted(thread_rows.items())]


def has_named_mailbox(
    mailbox_ids: Iterable[str],
    mailboxes: dict[str, dict[str, Any]],
    normalized_names: set[str],
) -> bool:
    for mailbox_id in mailbox_ids:
        name = str(mailboxes.get(mailbox_id, {}).get("name", "")).strip().lower()
        role = str(mailboxes.get(mailbox_id, {}).get("role", "")).strip().lower()
        if name in normalized_names or role in normalized_names:
            return True
    return False


def build_dry_run_export(output_dir: Path) -> ExportSummary:
    class DryRunClient:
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

        def call(self, method: str, arguments: dict[str, Any], call_id: str = "0") -> dict[str, Any]:
            del call_id
            if method == "Mailbox/get":
                return {"list": list(self.mailboxes.values())}
            raise AssertionError(method)

        def call_many(self, method_calls: list[list[Any]], using: list[str] | None = None) -> dict[str, tuple[str, dict[str, Any]]]:
            del using
            query_method, query_arguments, query_call_id = method_calls[0]
            get_method, _get_arguments, get_call_id = method_calls[1]
            assert query_method == "Email/query"
            assert get_method == "Email/get"
            position = query_arguments.get("position", 0)
            limit = query_arguments.get("limit", 100)
            ids = [message["id"] for message in self.messages]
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

    return FastmailExporter(DryRunClient()).export(output_dir)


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
