from __future__ import annotations

import signal
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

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
    interrupted: bool = False


@dataclass(frozen=True)
class EmailGetResult:
    position: int
    ids: list[str]
    emails: list[dict[str, Any]]
    not_found: list[str]
    count: int
    total: int | None


@dataclass
class StopRequested:
    requested: bool = False
    signal_name: str | None = None


class EmailPageFetchError(RuntimeError):
    def __init__(self, position: int, cause: Exception) -> None:
        self.position = position
        self.cause = cause
        super().__init__(str(cause))


class ExportInterrupted(RuntimeError):
    def __init__(self, signal_name: str) -> None:
        self.signal_name = signal_name
        super().__init__(signal_name)


class FastmailExporter:
    def __init__(
        self,
        client: Any,
        page_size: int = 100,
        progress: Callable[[str], None] | None = None,
        checkpoint_interval: int = 1000,
    ) -> None:
        self.client = client
        self.page_size = page_size
        self.progress = progress or noop_progress
        self.checkpoint_interval = checkpoint_interval

    def export(self, output_dir: Path) -> ExportSummary:
        started_at = utc_now()
        output_dir.mkdir(parents=True, exist_ok=True)

        session = self.client.get_session()
        mailboxes = self.fetch_mailboxes(session)
        self.progress(f"Loaded {len(mailboxes)} mailboxes for {session.username}")
        stop_requested = StopRequested()
        previous_sigterm_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, stop_request_handler(stop_requested))

        records: list[dict[str, Any]] = []
        thread_rows: dict[str, list[str]] = defaultdict(list)
        errors: list[dict[str, Any]] = []
        attempted_messages = 0
        latest_total: int | None = None
        interrupted = False
        interrupt_signal: str | None = None
        try:
            for email_result in self.iter_email_pages(
                session,
                before_page_fetch=lambda: raise_if_stop_requested(stop_requested),
            ):
                raise_if_stop_requested(stop_requested)
                latest_total = email_result.total
                self.progress(
                    "Fetched page "
                    f"position={email_result.position} "
                    f"count={email_result.count} "
                    f"total={format_total(email_result.total)}"
                )
                batch_ids = email_result.ids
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
                    attempted_messages += 1
                    raise_if_stop_requested(stop_requested)
                    if attempted_messages % 100 == 0:
                        self.progress(
                            f"Exported {len(records)}/{format_total(latest_total)} messages, "
                            f"{len(errors)} failures"
                        )
                    if self.should_checkpoint(attempted_messages):
                        self.progress("Checkpointing indexes...")
                        self.write_indexes(
                            output_dir,
                            session,
                            mailboxes,
                            records,
                            thread_rows,
                            errors,
                            started_at,
                            interrupted=False,
                            checkpoint=True,
                            attempted_messages=attempted_messages,
                        )
                        raise_if_stop_requested(stop_requested)
        except EmailPageFetchError as exc:
            errors.append({"stage": "Email/query+Email/get", "position": exc.position, "error": str(exc.cause)})
        except ExportInterrupted as exc:
            interrupted = True
            interrupt_signal = exc.signal_name
        except KeyboardInterrupt:
            interrupted = True
            interrupt_signal = "SIGINT"
        finally:
            signal.signal(signal.SIGTERM, previous_sigterm_handler)

        if interrupted:
            errors.append(
                {
                    "stage": "interrupted",
                    "signal": interrupt_signal,
                    "exported_messages": len(records),
                    "failed_messages": len(errors) + 1,
                    "attempted_messages": attempted_messages,
                }
            )

        self.progress("Writing indexes...")
        self.write_indexes(
            output_dir,
            session,
            mailboxes,
            records,
            thread_rows,
            errors,
            started_at,
            interrupted=interrupted,
            checkpoint=False,
            attempted_messages=attempted_messages,
        )
        return ExportSummary(
            output_dir=output_dir,
            exported_messages=len(records),
            failed_messages=len(errors),
            interrupted=interrupted,
        )

    def should_checkpoint(self, attempted_messages: int) -> bool:
        return self.checkpoint_interval > 0 and attempted_messages % self.checkpoint_interval == 0

    def fetch_mailboxes(self, session: JmapSession) -> dict[str, dict[str, Any]]:
        result = self.client.call("Mailbox/get", {"accountId": session.account_id, "ids": None}, "mailboxes")
        return {mailbox["id"]: mailbox for mailbox in result.get("list", [])}

    def iter_email_pages(
        self,
        session: JmapSession,
        before_page_fetch: Callable[[], None] | None = None,
    ) -> Iterable[EmailGetResult]:
        position = 0
        while True:
            query_call_id = f"query-{position}"
            get_call_id = f"emails-{position}"
            method_calls = [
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
            if before_page_fetch is not None:
                before_page_fetch()
            try:
                responses = self.client.call_many(method_calls)
                _query_name, query_result = responses[query_call_id]
                _get_name, get_result = responses[get_call_id]
                page_ids = query_result.get("ids", [])
            except Exception as exc:  # noqa: BLE001
                raise EmailPageFetchError(position=position, cause=exc) from exc
            if page_ids:
                yield EmailGetResult(
                    position=position,
                    ids=page_ids,
                    emails=get_result.get("list", []),
                    not_found=get_result.get("notFound", []),
                    count=len(page_ids),
                    total=query_result.get("total"),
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
        return EmailGetResult(
            position=0,
            ids=ids,
            emails=result.get("list", []),
            not_found=result.get("notFound", []),
            count=len(ids),
            total=None,
        )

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
        interrupted: bool = False,
        checkpoint: bool = False,
        attempted_messages: int = 0,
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
            "interrupted": interrupted,
            "checkpoint": checkpoint,
            "attempted_messages": attempted_messages,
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


def noop_progress(message: str) -> None:
    del message


def stop_request_handler(stop_requested: StopRequested) -> Callable[[int, Any], None]:
    def handler(signum: int, frame: Any) -> None:
        del signum, frame
        stop_requested.requested = True
        stop_requested.signal_name = "SIGTERM"

    return handler


def raise_if_stop_requested(stop_requested: StopRequested) -> None:
    if stop_requested.requested:
        raise ExportInterrupted(stop_requested.signal_name or "SIGTERM")


def format_total(total: int | None) -> str:
    return str(total) if total is not None else "?"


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
