from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable


MISSING_EMAIL_DATE = datetime(1970, 1, 1, tzinfo=UTC)


def utc_now() -> datetime:
    return datetime.now(UTC)


def parse_jmap_datetime(value: str | None, fallback: datetime | None = None) -> datetime:
    if not value:
        return fallback or utc_now()
    normalized = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return fallback or utc_now()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def safe_slug(value: str | None, max_length: int = 80) -> str:
    source = value or "no-subject"
    ascii_text = (
        unicodedata.normalize("NFKD", source)
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        slug = "no-subject"
    return slug[:max_length].strip("-") or "no-subject"


def safe_id(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", value) or "id"
    if safe == value:
        return safe
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    return f"{safe}-{digest}"


def message_basename(email: dict[str, Any], exported_at: datetime | None = None) -> str:
    del exported_at
    stamp = parse_jmap_datetime(
        email.get("receivedAt") or email.get("sentAt"),
        fallback=MISSING_EMAIL_DATE,
    ).strftime("%Y-%m-%dT%H%M%SZ")
    return f"{stamp}__{safe_id(email['id'])}__{safe_slug(email.get('subject'))}"


def message_path(root: Path, email: dict[str, Any], exported_at: datetime | None = None) -> Path:
    del exported_at
    dt = parse_jmap_datetime(email.get("receivedAt") or email.get("sentAt"), fallback=MISSING_EMAIL_DATE)
    return root / "mail" / f"{dt.year:04d}" / f"{dt.month:02d}" / f"{message_basename(email)}.eml"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_json(path: Path, data: Any) -> None:
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    atomic_write_text(path, payload)


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
            temp_name = handle.name
            handle.write(payload)
        Path(temp_name).replace(path)
    except Exception:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
        raise


def write_ndjson(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temp_name = handle.name
            for row in rows:
                handle.write(json.dumps(row, sort_keys=True) + "\n")
        Path(temp_name).replace(path)
    except Exception:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
        raise


def atomic_write_text(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temp_name = handle.name
            handle.write(payload)
        Path(temp_name).replace(path)
    except Exception:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
        raise
