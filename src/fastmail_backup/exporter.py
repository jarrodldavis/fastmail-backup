from __future__ import annotations

import json
import signal
import threading
import time
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .jmap import JmapSession
from .storage import atomic_write_bytes, message_path, sha256_bytes, utc_now, write_json, write_ndjson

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
    run_id: str = ""
    run_dir: Path = Path()
    skipped_messages: int = 0
    blob_clients: int = 1
    http2: bool = True
    elapsed_seconds: float = 0.0
    messages_per_second: float = 0.0
    interrupted: bool = False


@dataclass(frozen=True)
class EmailGetResult:
    position: int
    ids: list[str]
    emails: list[dict[str, Any]]
    not_found: list[str]
    count: int
    total: int | None


@dataclass(frozen=True)
class MessageExportResult:
    index: int
    email_id: str
    record: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    skipped: bool = False
    accounted: bool = True


@dataclass
class StopRequested:
    requested: bool = False
    signal_name: str | None = None


class ExportMetrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = defaultdict(int)
        self._seconds: dict[str, float] = defaultdict(float)

    def count(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._counts[name] += amount

    def seconds(self, name: str, elapsed: float) -> None:
        with self._lock:
            self._seconds[name] += elapsed

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "counts": dict(sorted(self._counts.items())),
                "seconds": {key: round(value, 6) for key, value in sorted(self._seconds.items())},
            }


class EmailPageFetchError(RuntimeError):
    def __init__(self, position: int, cause: Exception) -> None:
        self.position = position
        self.cause = cause
        super().__init__(str(cause))


class ExportInterrupted(RuntimeError):
    def __init__(self, signal_name: str) -> None:
        self.signal_name = signal_name
        super().__init__(signal_name)


class PageExportInterrupted(RuntimeError):
    def __init__(self, signal_name: str, results: list[MessageExportResult]) -> None:
        self.signal_name = signal_name
        self.results = results
        super().__init__(signal_name)


class FastmailExporter:
    def __init__(
        self,
        client: Any,
        page_size: int = 500,
        progress: Callable[[str], None] | None = None,
        download_workers: int = 8,
        resume: bool = True,
        checkpoint_interval: int = 1000,
    ) -> None:
        self.client = client
        self.page_size = page_size
        self.progress = progress or noop_progress
        self.download_workers = max(1, download_workers)
        self.resume = resume
        self.checkpoint_interval = checkpoint_interval
        self.metrics = ExportMetrics()

    def export(self, output_dir: Path) -> ExportSummary:
        self.metrics = ExportMetrics()
        started_at = utc_now()
        run_id = run_id_from_datetime(started_at)
        run_dir = output_dir / "runs" / run_id
        started_monotonic = time.monotonic()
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
        skipped_messages = 0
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

                page_results: dict[int, MessageExportResult] = {}
                next_page_index = 0

                def account_result(result: MessageExportResult) -> None:
                    nonlocal attempted_messages, skipped_messages
                    if not result.accounted:
                        return
                    if result.error is not None:
                        errors.append(result.error)
                    elif result.record is not None:
                        records.append(result.record)
                        if result.record.get("threadId"):
                            thread_rows[result.record["threadId"]].append(result.record["id"])
                        if result.skipped:
                            skipped_messages += 1
                    attempted_messages += 1
                    if attempted_messages % 100 == 0:
                        self.progress(
                            format_export_progress(
                                records=len(records),
                                total=latest_total,
                                attempted=attempted_messages,
                                skipped=skipped_messages,
                                failures=len(errors),
                                elapsed_seconds=time.monotonic() - started_monotonic,
                                downloaded_bytes=self.metrics.snapshot()["counts"].get("downloaded_bytes", 0),
                            )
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
                            run_id=run_id,
                            interrupted=False,
                            checkpoint=True,
                            attempted_messages=attempted_messages,
                            skipped_messages=skipped_messages,
                            elapsed_seconds=time.monotonic() - started_monotonic,
                        )

                def flush_page_results() -> None:
                    nonlocal next_page_index
                    while next_page_index in page_results:
                        account_result(page_results.pop(next_page_index))
                        next_page_index += 1

                try:
                    for result in self.export_email_page(
                        output_dir=output_dir,
                        session=session,
                        mailboxes=mailboxes,
                        emails=email_result.emails,
                        exported_at=started_at,
                        stop_requested=stop_requested,
                    ):
                        page_results[result.index] = result
                        flush_page_results()
                    page_interrupt_signal = None
                except PageExportInterrupted as exc:
                    page_interrupt_signal = exc.signal_name
                    for result in exc.results:
                        page_results[result.index] = result
                    flush_page_results()
                if page_interrupt_signal is not None:
                    raise ExportInterrupted(page_interrupt_signal)
                raise_if_stop_requested(stop_requested)
        except EmailPageFetchError as exc:
            errors.append({"stage": "Email/query+Email/get", "position": exc.position, "error": str(exc.cause)})
            interrupted = True
            interrupt_signal = "page-fetch-error"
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
                    "skipped_messages": skipped_messages,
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
            run_id=run_id,
            interrupted=interrupted,
            checkpoint=False,
            attempted_messages=attempted_messages,
            skipped_messages=skipped_messages,
            elapsed_seconds=time.monotonic() - started_monotonic,
        )
        elapsed_seconds = time.monotonic() - started_monotonic
        return ExportSummary(
            output_dir=output_dir,
            run_id=run_id,
            run_dir=run_dir,
            exported_messages=len(records),
            failed_messages=len(errors),
            skipped_messages=skipped_messages,
            blob_clients=client_blob_clients(self.client),
            http2=client_http2(self.client),
            elapsed_seconds=elapsed_seconds,
            messages_per_second=messages_per_second(attempted_messages - skipped_messages, elapsed_seconds),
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
        anchor: str | None = None
        while True:
            query_call_id = f"query-{position}"
            get_call_id = f"emails-{position}"
            query_arguments: dict[str, Any] = {
                "accountId": session.account_id,
                "collapseThreads": False,
                "limit": self.effective_page_size(session),
                "calculateTotal": True,
                "sort": [{"property": "receivedAt", "isAscending": True}],
            }
            if anchor is None:
                query_arguments["position"] = 0
            else:
                query_arguments["anchor"] = anchor
                query_arguments["anchorOffset"] = 1
            method_calls = [
                [
                    "Email/query",
                    query_arguments,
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
            page_fetch_started = time.monotonic()
            try:
                responses = self.client.call_many(method_calls)
                _query_name, query_result = responses[query_call_id]
                _get_name, get_result = responses[get_call_id]
                page_ids = query_result.get("ids", [])
                emails_by_id = {email["id"]: email for email in get_result.get("list", [])}
                ordered_emails = [emails_by_id[email_id] for email_id in page_ids if email_id in emails_by_id]
            except Exception as exc:  # noqa: BLE001
                self.metrics.count("jmap_page_fetch_failures")
                raise EmailPageFetchError(position=position, cause=exc) from exc
            finally:
                self.metrics.count("jmap_page_fetches")
                self.metrics.seconds("jmap_page_fetch", time.monotonic() - page_fetch_started)
            if page_ids:
                yield EmailGetResult(
                    position=position,
                    ids=page_ids,
                    emails=ordered_emails,
                    not_found=get_result.get("notFound", []),
                    count=len(page_ids),
                    total=query_result.get("total"),
                )
                anchor = page_ids[-1]
            position += len(page_ids)
            if not page_ids:
                break

    def effective_page_size(self, session: JmapSession) -> int:
        max_objects = (
            session.raw.get("capabilities", {})
            .get("urn:ietf:params:jmap:core", {})
            .get("maxObjectsInGet")
        )
        if isinstance(max_objects, int) and max_objects > 0:
            return min(self.page_size, max_objects)
        return self.page_size

    def export_email_page(
        self,
        output_dir: Path,
        session: JmapSession,
        mailboxes: dict[str, dict[str, Any]],
        emails: list[dict[str, Any]],
        exported_at: datetime,
        stop_requested: StopRequested,
    ) -> Iterator[MessageExportResult]:
        email_iter = iter(enumerate(emails))
        pending: dict[Future[MessageExportResult], int] = {}

        def submit_next(executor: ThreadPoolExecutor) -> bool:
            if stop_requested.requested:
                return False
            try:
                index, email = next(email_iter)
            except StopIteration:
                return False
            future = executor.submit(
                self.export_email_result,
                output_dir,
                session,
                mailboxes,
                email,
                exported_at,
                index,
            )
            pending[future] = index
            return True

        with ThreadPoolExecutor(max_workers=self.download_workers) as executor:
            for _ in range(min(self.download_workers, len(emails))):
                if not submit_next(executor):
                    break

            interrupt_signal = None
            interrupt_cause: BaseException | None = None
            while pending:
                try:
                    done, _not_done = self.wait_for_page_futures(pending)
                except KeyboardInterrupt as exc:
                    interrupt_signal = "SIGINT"
                    interrupt_cause = exc
                    stop_requested.requested = True
                    stop_requested.signal_name = "SIGINT"
                    for future in pending:
                        future.cancel()
                    continue
                for future in done:
                    index = pending.pop(future)
                    if future.cancelled():
                        yield MessageExportResult(index=index, email_id="", accounted=False)
                        continue
                    try:
                        yield future.result()
                    except KeyboardInterrupt as exc:
                        yield MessageExportResult(index=index, email_id="", accounted=False)
                        interrupt_signal = "SIGINT"
                        interrupt_cause = exc
                        stop_requested.requested = True
                        stop_requested.signal_name = "SIGINT"
                        for pending_future in pending:
                            pending_future.cancel()
                    if interrupt_signal is None:
                        submit_next(executor)

            if interrupt_signal is not None:
                raise PageExportInterrupted(interrupt_signal, []) from interrupt_cause

    def wait_for_page_futures(
        self,
        pending: dict[Future[MessageExportResult], None],
    ) -> tuple[set[Future[MessageExportResult]], set[Future[MessageExportResult]]]:
        return wait(pending, return_when=FIRST_COMPLETED)

    def export_email_result(
        self,
        output_dir: Path,
        session: JmapSession,
        mailboxes: dict[str, dict[str, Any]],
        email: dict[str, Any],
        exported_at: datetime,
        index: int,
    ) -> MessageExportResult:
        try:
            if self.resume:
                resume_validation_started = time.monotonic()
                record = self.load_existing_record(output_dir, email, exported_at)
                self.metrics.seconds("resume_validation", time.monotonic() - resume_validation_started)
                if record is not None:
                    self.metrics.count("resume_hits")
                    refresh_started = time.monotonic()
                    refreshed = self.refresh_existing_record(email, mailboxes, record, exported_at)
                    self.metrics.seconds("resume_refresh", time.monotonic() - refresh_started)
                    sidecar_write_started = time.monotonic()
                    try:
                        write_json(Path(refreshed["export"]["sidecar_path"]), refreshed)
                    finally:
                        self.metrics.seconds("sidecar_write", time.monotonic() - sidecar_write_started)
                    self.metrics.count("skipped_messages")
                    return MessageExportResult(index=index, email_id=email["id"], record=refreshed, skipped=True)
                self.metrics.count("resume_misses")
            record = self.export_email(output_dir, session, mailboxes, email, exported_at)
            return MessageExportResult(index=index, email_id=email["id"], record=record)
        except Exception as exc:  # noqa: BLE001
            self.metrics.count("message_errors")
            return MessageExportResult(
                index=index,
                email_id=email.get("id", ""),
                error={"stage": "download", "id": email.get("id"), "error": str(exc)},
            )

    def load_existing_record(
        self,
        output_dir: Path,
        email: dict[str, Any],
        exported_at: datetime,
    ) -> dict[str, Any] | None:
        eml_path = message_path(output_dir, email, exported_at)
        sidecar_path = eml_path.with_suffix(".json")
        if not eml_path.exists() or not sidecar_path.exists():
            return None
        try:
            record = json.loads(sidecar_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

        expected_size = email.get("size")
        export_meta = record.get("export") or {}
        if record.get("id") != email.get("id"):
            return None
        if record.get("blobId") != email.get("blobId"):
            return None
        if expected_size is not None and export_meta.get("size") != expected_size:
            return None
        if expected_size is not None and eml_path.stat().st_size != expected_size:
            return None
        expected_sha256 = export_meta.get("sha256")
        if expected_sha256 is not None and sha256_bytes(eml_path.read_bytes()) != expected_sha256:
            return None
        record["export"] = {
            **export_meta,
            "eml_path": str(eml_path),
            "sidecar_path": str(sidecar_path),
        }
        return record

    def refresh_existing_record(
        self,
        email: dict[str, Any],
        mailboxes: dict[str, dict[str, Any]],
        existing_record: dict[str, Any],
        exported_at: datetime,
    ) -> dict[str, Any]:
        export_meta = existing_record.get("export") or {}
        eml_path = Path(export_meta.get("eml_path") or message_path(Path("."), email, exported_at))
        sidecar_path = Path(export_meta.get("sidecar_path") or eml_path.with_suffix(".json"))
        refreshed = build_message_record(
            email=email,
            mailboxes=mailboxes,
            eml_path=eml_path,
            sidecar_path=sidecar_path,
            raw=b"",
            exported_at=exported_at,
        )
        size = export_meta.get("size")
        if size is None:
            size = eml_path.stat().st_size
        sha256 = export_meta.get("sha256")
        if sha256 is None:
            sha256 = sha256_bytes(eml_path.read_bytes())
        refreshed["export"] = {
            "eml_path": str(eml_path),
            "sidecar_path": str(sidecar_path),
            "size": size,
            "sha256": sha256,
            "exported_at": export_meta.get("exported_at") or exported_at.isoformat().replace("+00:00", "Z"),
        }
        return refreshed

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
        download_started = time.monotonic()
        try:
            raw = self.client.download_blob(email["blobId"], "message/rfc822", f"{email['id']}.eml")
        finally:
            self.metrics.seconds("blob_download", time.monotonic() - download_started)
        expected_size = email.get("size")
        if expected_size is not None and len(raw) != expected_size:
            raise ValueError(f"downloaded {len(raw)} bytes but JMAP size is {expected_size}")
        self.metrics.count("downloaded_messages")
        self.metrics.count("downloaded_bytes", len(raw))
        raw_write_started = time.monotonic()
        try:
            atomic_write_bytes(path, raw)
        finally:
            self.metrics.seconds("raw_write", time.monotonic() - raw_write_started)

        sidecar_path = path.with_suffix(".json")
        record_build_started = time.monotonic()
        record = build_message_record(
            email=email,
            mailboxes=mailboxes,
            eml_path=path,
            sidecar_path=sidecar_path,
            raw=raw,
            exported_at=exported_at,
        )
        self.metrics.seconds("record_build", time.monotonic() - record_build_started)
        sidecar_write_started = time.monotonic()
        try:
            write_json(sidecar_path, record)
        finally:
            self.metrics.seconds("sidecar_write", time.monotonic() - sidecar_write_started)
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
        run_id: str,
        interrupted: bool = False,
        checkpoint: bool = False,
        attempted_messages: int = 0,
        skipped_messages: int = 0,
        elapsed_seconds: float = 0.0,
    ) -> None:
        finished_at = utc_now()
        index_write_started = time.monotonic()
        write_json(output_dir / "mailboxes.json", mailboxes)
        write_ndjson(output_dir / "messages.ndjson", records)
        write_ndjson(output_dir / "threads.ndjson", build_thread_rows(thread_rows))
        write_ndjson(output_dir / "errors.ndjson", errors)
        write_ndjson(output_dir / "runs" / run_id / "errors.ndjson", errors)
        elapsed_index_write = time.monotonic() - index_write_started
        self.metrics.count("index_writes")
        self.metrics.seconds("index_write", elapsed_index_write)
        if checkpoint:
            self.metrics.count("checkpoint_writes")
            self.metrics.seconds("checkpoint_write", elapsed_index_write)
        else:
            self.metrics.count("final_index_writes")
            self.metrics.seconds("final_index_write", elapsed_index_write)
        manifest = {
            "export_version": 1,
            "run_id": run_id,
            "run_dir": str(output_dir / "runs" / run_id),
            "started_at": started_at.isoformat().replace("+00:00", "Z"),
            "finished_at": finished_at.isoformat().replace("+00:00", "Z"),
            "username": session.username,
            "account_id": session.account_id,
            "capabilities": session.raw.get("capabilities", {}),
            "total_messages": len(records),
            "failed_messages": len(errors),
            "skipped_messages": skipped_messages,
            "interrupted": interrupted,
            "checkpoint": checkpoint,
            "attempted_messages": attempted_messages,
            "download_workers": self.download_workers,
            "blob_clients": client_blob_clients(self.client),
            "http2": client_http2(self.client),
            "elapsed_seconds": round(elapsed_seconds, 3),
            "messages_per_second": round(messages_per_second(attempted_messages - skipped_messages, elapsed_seconds), 3),
            "metrics": self.metrics.snapshot(),
        }
        write_json(output_dir / "runs" / run_id / "manifest.json", manifest)
        write_json(output_dir / "manifest.json", manifest)


def client_blob_clients(client: Any) -> int:
    value = getattr(client, "blob_clients", 1)
    return value if isinstance(value, int) and value > 0 else 1


def client_http2(client: Any) -> bool:
    value = getattr(client, "http2", True)
    return value if isinstance(value, bool) else True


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


def run_id_from_datetime(value: datetime) -> str:
    return value.strftime("%Y%m%dT%H%M%S%fZ")


def messages_per_second(attempted_messages: int, elapsed_seconds: float) -> float:
    if elapsed_seconds <= 0:
        return 0.0
    return max(attempted_messages, 0) / elapsed_seconds


def format_export_progress(
    records: int,
    total: int | None,
    attempted: int,
    skipped: int,
    failures: int,
    elapsed_seconds: float,
    downloaded_bytes: int = 0,
) -> str:
    measured_messages = max(attempted - skipped, 0)
    rate = messages_per_second(measured_messages, elapsed_seconds)
    eta = "?"
    if total is not None and rate > 0:
        remaining = max(total - attempted, 0)
        eta = format_duration(remaining / rate)
    downloaded = max(records - skipped, 0)
    byte_rate = ""
    if downloaded_bytes > 0 and elapsed_seconds > 0:
        byte_rate = f", {downloaded_bytes / elapsed_seconds / 1_000_000:.2f} MB/s"
    return (
        f"Exported {records}/{format_total(total)} messages, "
        f"{downloaded} downloaded, {skipped} skipped, {failures} failures, "
        f"{rate:.2f} msg/s{byte_rate}, elapsed {format_duration(elapsed_seconds)}, eta {eta}"
    )


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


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
