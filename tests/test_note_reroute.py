"""govori.note_reroute: доклассификация заметки после отказа Haiku и повтор маршрута."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

import govori
from govori import note_reroute


def _p(path, **kw):
    """patch.object по атрибуту пакета: note_reroute делает `from govori import notes`, а другие тесты
    сьюта подменяют govori.notes в sys.modules — строковый patch() попал бы в другой объект."""
    mod, attr = path.rsplit(".", 1)
    return patch.object(getattr(govori, mod), attr, **kw)

NOTE_ID = "2026-12-02_1513_note"
TEXT = "Нужно перенести сторож заметок Говори на агента и поставить крон."


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    import govori.config  # noqa: F401
    import govori.note_routing  # noqa: F401

    note = tmp_path / f"{NOTE_ID}.md"
    note.write_text(
        "---\n"
        f"id: {NOTE_ID}\ncreated: 2026-12-02T20:13:24+05:00\nsource: voice\nduration_sec: 69\n"
        'contexts: ["default"]\ntype: other\nurgency: low\ntags: []\nrelated_stuck: []\nreview: true\n'
        f"---\n\n{TEXT}\n", encoding="utf-8")
    index = tmp_path / "recent.jsonl"
    index.write_text(
        json.dumps({"id": "other", "path": "/x.md", "type": "idea"}) + "\n"
        + json.dumps({"id": NOTE_ID, "created": "2026-12-02T20:13:24+05:00", "path": str(note),
                      "contexts": ["default"], "type": "other", "urgency": "low", "related_stuck": [],
                      "summary": TEXT}, ensure_ascii=False) + "\n", encoding="utf-8")
    journal = tmp_path / "note-routing.jsonl"
    journal.write_text(json.dumps({"ts": "2026-12-02T15:13:24+00:00", "event": "saved", "note_id": NOTE_ID,
                                   "intent": "note", "confidence": "high"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(govori.note_routing, "JOURNAL", journal)
    monkeypatch.setattr(govori.config, "NOTES_CFG", {"index_file": str(index), "classifier_model": "m",
                                           "valid_contexts": {"indie_fabric"}, "valid_stuck": set()})
    return note, index, journal


FRESH = {"title": "notes-guard-agent", "contexts": ["indie_fabric"], "type": "todo", "urgency": "medium",
         "tags": ["govori"], "related_stuck": []}


def test_dry_run_changes_nothing(setup):
    note, index, journal = setup
    before = (note.read_text(), index.read_text(), journal.read_text())
    with _p("notes.classify_note", return_value=dict(FRESH)), \
         _p("note_routing.route_note") as route:
        res = note_reroute.run(NOTE_ID, reclassify=True, apply=False)
    assert res["dry_run"] and res["after"]["type"] == "todo" and res["before"]["type"] == "other"
    route.assert_not_called()
    assert (note.read_text(), index.read_text(), journal.read_text()) == before


def test_reclassify_apply_updates_file_index_and_routes(setup):
    note, index, journal = setup
    with _p("notes.classify_note", return_value=dict(FRESH)), \
         _p("note_routing.route_note", return_value={"decision": "spawned", "project": "govori",
                                                                "sid": "govori__golos-x"}) as route:
        res = note_reroute.run(NOTE_ID, reclassify=True, apply=True)
    assert res["decision"] == "spawned" and res["index_updated"] is True
    fm, text = note_reroute.read_note(note)
    assert fm["type"] == "todo" and fm["contexts"] == ["indie_fabric"] and "review" not in fm
    assert text == TEXT
    rows = [json.loads(x) for x in index.read_text().splitlines()]
    assert rows[0]["id"] == "other" and rows[1]["type"] == "todo"
    assert route.call_args.kwargs["note_id"] == NOTE_ID
    assert json.loads(journal.read_text().splitlines()[-1])["event"] == "reroute"


def test_reclassify_refused_again_leaves_note_untouched(setup):
    note, index, _ = setup
    before = note.read_text()
    with _p("notes.classify_note", return_value={**FRESH, "classify_failed": True, "review": True}), \
         _p("note_routing.route_note") as route:
        res = note_reroute.run(NOTE_ID, reclassify=True, apply=True)
    assert "error" in res
    route.assert_not_called()
    assert note.read_text() == before


def test_intent_do_override_bypasses_short_text(setup):
    with _p("note_routing.settings", return_value={
            "enabled": True, "spawn_types": ["todo"], "min_chars": 500}):
        with _p("notes.classify_note", return_value=dict(FRESH)):
            res = note_reroute.run(NOTE_ID, reclassify=True, apply=False, intent="do")
            res2 = note_reroute.run(NOTE_ID, reclassify=True, apply=False)
    assert res["plan"] == "spawn" and res2["plan"] == "save_only:short"
