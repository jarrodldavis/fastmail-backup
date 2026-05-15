from pathlib import Path

from fastmail_backup.storage import message_path, safe_slug


def test_safe_slug_handles_empty_and_symbols() -> None:
    assert safe_slug(None) == "no-subject"
    assert safe_slug("Hello: tickets / renewal?") == "hello-tickets-renewal"
    assert safe_slug("☃") == "no-subject"


def test_message_path_is_stable_and_partitioned(tmp_path: Path) -> None:
    email = {
        "id": "abc/123",
        "receivedAt": "2025-02-03T04:05:06Z",
        "subject": "A subject",
    }
    path = message_path(tmp_path, email)
    assert path == tmp_path / "mail" / "2025" / "02" / "2025-02-03T040506Z__abc_123__a-subject.eml"


def test_message_path_uses_id_to_avoid_missing_date_subject_collisions(tmp_path: Path) -> None:
    first = {"id": "one", "subject": "Same"}
    second = {"id": "two", "subject": "Same"}

    assert message_path(tmp_path, first) != message_path(tmp_path, second)
