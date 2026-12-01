"""The event cursor in sync_state.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ion_lan import EventCursor

from ion_opcua.state import StateError, load_cursor, save_cursor


def test_no_file_yet(tmp_path: Path) -> None:
    assert load_cursor(str(tmp_path / "sync_state.json")) is None


def test_a_file_from_an_earlier_version(tmp_path: Path) -> None:
    path = tmp_path / "sync_state.json"
    path.write_text('{"evepqi_idx": 37, "events_idx": 120}', encoding="utf-8")
    assert load_cursor(str(path)) == EventCursor(system=120, power_quality=37)


def test_saving_keeps_the_keys_of_earlier_versions(tmp_path: Path) -> None:
    path = tmp_path / "sync_state.json"
    save_cursor(str(path), EventCursor(system=5, power_quality=2))
    assert json.loads(path.read_text(encoding="utf-8")) == {"events_idx": 5, "evepqi_idx": 2}
    assert load_cursor(str(path)) == EventCursor(5, 2)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sync_state.json"]  # no temporary file left behind


def test_a_missing_key_counts_from_the_first_record(tmp_path: Path) -> None:
    path = tmp_path / "sync_state.json"
    path.write_text('{"events_idx": 9}', encoding="utf-8")
    assert load_cursor(str(path)) == EventCursor(9, 0)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("{", "isn't valid JSON"),
        ("[1, 2]", "must hold a JSON object"),
        ('{"events_idx": -1}', "events_idx must be a whole number"),
        ('{"evepqi_idx": "3"}', "evepqi_idx must be a whole number"),
        ('{"evepqi_idx": true}', "evepqi_idx must be a whole number"),
    ],
)
def test_a_damaged_file_is_explained(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "sync_state.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(StateError, match=message):
        load_cursor(str(path))
