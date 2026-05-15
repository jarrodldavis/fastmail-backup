from pathlib import Path

import pytest

from fastmail_backup.storage import atomic_write_bytes, message_path, safe_slug, write_json, write_ndjson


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
    assert path == tmp_path / "mail" / "2025" / "02" / "2025-02-03T040506Z__abc%2F123__a-subject.eml"


def test_message_path_percent_encodes_ids_to_avoid_collisions(tmp_path: Path) -> None:
    first = {
        "id": "a/b",
        "receivedAt": "2025-02-03T04:05:06Z",
        "subject": "Same",
    }
    second = {
        "id": "a_b",
        "receivedAt": "2025-02-03T04:05:06Z",
        "subject": "Same",
    }
    third = {
        "id": "a%2Fb",
        "receivedAt": "2025-02-03T04:05:06Z",
        "subject": "Same",
    }

    assert message_path(tmp_path, first) != message_path(tmp_path, second)
    assert message_path(tmp_path, first) != message_path(tmp_path, third)
    assert message_path(tmp_path, second) != message_path(tmp_path, third)
    assert message_path(tmp_path, first).name == "2025-02-03T040506Z__a%2Fb__same.eml"
    assert message_path(tmp_path, second).name == "2025-02-03T040506Z__a_b__same.eml"
    assert message_path(tmp_path, third).name == "2025-02-03T040506Z__a%252Fb__same.eml"


def test_message_path_uses_id_to_avoid_missing_date_subject_collisions(tmp_path: Path) -> None:
    first = {"id": "one", "subject": "Same"}
    second = {"id": "two", "subject": "Same"}

    assert message_path(tmp_path, first) != message_path(tmp_path, second)
    assert message_path(tmp_path, first) == tmp_path / "mail" / "1970" / "01" / "1970-01-01T000000Z__one__same.eml"


def test_message_path_uses_epoch_for_invalid_dates(tmp_path: Path) -> None:
    email = {"id": "bad-date", "receivedAt": "not-a-date", "subject": "Broken date"}

    assert message_path(tmp_path, email) == tmp_path / "mail" / "1970" / "01" / "1970-01-01T000000Z__bad-date__broken-date.eml"


def test_write_json_replaces_destination_atomically(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    write_json(path, {"version": 1})

    write_json(path, {"version": 2})

    assert '"version": 2' in path.read_text()


def test_atomic_write_bytes_replaces_destination_atomically(tmp_path: Path) -> None:
    path = tmp_path / "message.eml"
    atomic_write_bytes(path, b"old")

    atomic_write_bytes(path, b"new")

    assert path.read_bytes() == b"new"


def test_atomic_write_bytes_keeps_previous_file_on_replace_failure(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "message.eml"
    atomic_write_bytes(path, b"old")
    before = {item.name for item in tmp_path.iterdir()}

    original_replace = Path.replace

    def failing_replace(self: Path, target: Path) -> Path:
        if target == path:
            raise OSError("replace failed")
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)

    with pytest.raises(OSError):
        atomic_write_bytes(path, b"new")

    assert path.read_bytes() == b"old"
    assert {item.name for item in tmp_path.iterdir()} == before


def test_write_json_keeps_previous_file_on_serialization_failure(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    write_json(path, {"version": 1})

    with pytest.raises(TypeError):
        write_json(path, {"bad": {1, 2, 3}})

    assert '"version": 1' in path.read_text()


def test_write_ndjson_keeps_previous_file_on_row_failure(tmp_path: Path) -> None:
    path = tmp_path / "rows.ndjson"
    write_ndjson(path, [{"version": 1}])
    before = {item.name for item in tmp_path.iterdir()}

    with pytest.raises(TypeError):
        write_ndjson(path, [{"version": 2}, {"bad": {1, 2, 3}}])

    assert path.read_text() == '{"version": 1}\n'
    assert {item.name for item in tmp_path.iterdir()} == before
