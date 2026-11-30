"""Голосовая заметка: сохранение на stage=classify, дедуп, маршрут в session-manager.

Шорткат iPhone шлёт запись на /note?stage=classify дважды и до stage=execute
не доходит (relay.log 29.07–30.11.2026: 42 classify, 0 execute) — заметки
терялись. Тесты фиксируют: classify сам сохраняет заметку ровно один раз и
отдаёт маршрутизацию в фон.
"""
from __future__ import annotations

import datetime
import json
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from tests.test_endpoints import AUTH, make_wav_bytes

FAKE_AUDIO = np.ones(16000, dtype=np.float32) * 0.1

IDEA_TEXT = ("У меня появилась идея: апгрейднуть Говори, чтобы диктовка шла стримингом "
             "и агенты разбирали текст параллельно, пока оператор говорит.")

_NOTE_META = {
    "title": "govori-streaming", "contexts": ["indie_fabric"], "type": "idea", "urgency": "medium",
    "tags": [], "related_stuck": [], "intent": "note", "target": "indie_fabric",
    "summary": "Стриминговый режим Говори", "confidence": "high",
}

_SAVED = {"action": "saved", "meta": {"title": "govori-streaming"},
          "path": "/home/gen/life/notes/2026/11/x.md", "note_id": "2026-11-30_1000_govori-streaming"}


@pytest.fixture()
def journal(tmp_path, monkeypatch):
    from govori import note_routing

    path = tmp_path / "note-routing.jsonl"
    monkeypatch.setattr(note_routing, "JOURNAL", path)
    return path


def _rows(path):
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _classify(client, body: bytes, text: str = IDEA_TEXT, meta: dict | None = None):
    """POST classify; returns (response, transcribe_mock, save_mock, route_mock)."""
    save = MagicMock(return_value=dict(_SAVED))
    transcribe = MagicMock(return_value=text)
    with patch("govori.server._decode_audio", return_value=(FAKE_AUDIO, 12.0)), \
         patch("govori.server._check_audio_quality", return_value=None), \
         patch("govori.transcribe.transcribe_with_fallback", transcribe), \
         patch("govori.correct.correct_transcript", side_effect=lambda t, **kw: (t, [])), \
         patch("govori.notes._is_hallucination", return_value=False), \
         patch("govori.notes.save_or_merge_note", save), \
         patch("govori.intents.classify_intent", return_value=dict(meta or _NOTE_META)), \
         patch("govori.note_routing.route_note") as route:
        r = client.post("/note?stage=classify", content=body,
                        headers={**AUTH, "Content-Type": "application/octet-stream"})
    return r, transcribe, save, route


def test_classify_note_saves_immediately_and_routes_in_background(client, journal):
    r, _tr, save, route = _classify(client, make_wav_bytes(1.0))
    assert r.status_code == 200
    data = r.json()
    assert data["saved"] is True
    assert data["note_id"] == _SAVED["note_id"]
    assert data["line"].startswith("✓ сохранено")
    save.assert_called_once()
    # meta из classify передан в сохранение — второй Haiku не нужен
    assert save.call_args.kwargs["meta"]["type"] == "idea"
    route.assert_called_once()
    assert route.call_args.kwargs["note_id"] == _SAVED["note_id"]
    saved = [x for x in _rows(journal) if x["event"] == "saved"]
    assert len(saved) == 1 and saved[0]["source"] == "classify"


def test_shortcut_double_classify_same_audio_is_replayed(client, journal):
    body = make_wav_bytes(1.3)
    _classify(client, body)
    r2, tr2, save2, route2 = _classify(client, body)
    assert r2.status_code == 200
    assert r2.json()["saved"] is True
    tr2.assert_not_called()      # без второго Whisper
    save2.assert_not_called()    # без второго сохранения
    route2.assert_not_called()   # без второй сессии


def test_same_text_from_different_audio_is_not_saved_twice(client, journal):
    _classify(client, make_wav_bytes(1.0))
    r2, _tr, save2, route2 = _classify(client, make_wav_bytes(1.7))
    assert r2.json()["saved"] is True
    save2.assert_not_called()
    route2.assert_not_called()
    assert [x["event"] for x in _rows(journal)] == ["saved", "duplicate"]


def test_execute_after_classify_does_not_save_again(client, journal):
    r, *_ = _classify(client, make_wav_bytes(1.1))
    token = r.json()["token"]
    with patch("govori.notes.save_or_merge_note") as save, \
         patch("govori.intents.log_intent_decision"):
        r2 = client.post(f"/note?stage=execute&token={token}&intent=note", headers=AUTH)
    assert r2.status_code == 200
    assert r2.json()["line"].startswith("✓ сохранено")
    save.assert_not_called()


def test_classify_ask_does_not_save(client, journal):
    meta = {**_NOTE_META, "intent": "ask"}
    r, _tr, save, route = _classify(client, make_wav_bytes(0.9), text="сколько стоит relay", meta=meta)
    assert r.json()["saved"] is False
    save.assert_not_called()
    route.assert_not_called()


def test_classify_save_failure_is_reported_and_journaled(client, journal):
    with patch("govori.server._decode_audio", return_value=(FAKE_AUDIO, 5.0)), \
         patch("govori.server._check_audio_quality", return_value=None), \
         patch("govori.transcribe.transcribe_with_fallback", return_value=IDEA_TEXT), \
         patch("govori.correct.correct_transcript", side_effect=lambda t, **kw: (t, [])), \
         patch("govori.notes._is_hallucination", return_value=False), \
         patch("govori.notes.save_or_merge_note", return_value=None), \
         patch("govori.intents.classify_intent", return_value=dict(_NOTE_META)), \
         patch("govori.note_routing.route_note") as route:
        r = client.post("/note?stage=classify", content=make_wav_bytes(0.8),
                        headers={**AUTH, "Content-Type": "application/octet-stream"})
    assert r.json()["line"].startswith("✗ не сохранено")
    route.assert_not_called()
    rows = _rows(journal)
    assert rows[-1]["event"] == "save_failed" and rows[-1]["text"] == IDEA_TEXT


# ── route_note ────────────────────────────────────────────────────────────

def _settings(**over):
    from govori import note_routing

    return {**note_routing.DEFAULTS, "enabled": True, "sm_url": "http://sm.test", **over}


PROJECTS = [{"id": "life", "name": "Life"}, {"id": "govori", "name": "Govori"},
            {"id": "vipzal", "name": "Vipzal"}]


def _route(settings, *, pick="govori", spawn=("govori__golos-x", None), text=IDEA_TEXT, meta=None):
    from govori import note_routing

    llm = MagicMock()
    llm.messages.create.return_value.content = [MagicMock(text=json.dumps({"project": pick}))]
    with patch.object(note_routing, "settings", return_value=settings), \
         patch.object(note_routing, "list_projects", return_value=PROJECTS), \
         patch.object(note_routing, "_llm_client", return_value=llm), \
         patch.object(note_routing.cfg, "NOTES_CFG", {"classifier_model": "haiku"}), \
         patch.object(note_routing, "spawn_session", return_value=spawn) as sp:
        rec = note_routing.route_note(text, dict(meta or _NOTE_META), note_id="n1", note_path="/p.md")
    return rec, sp


def test_route_disabled_only_saves(journal):
    rec, sp = _route(_settings(enabled=False))
    assert rec["decision"] == "save_only" and rec["reason"] == "disabled"
    sp.assert_not_called()


def test_route_fact_and_short_note_only_save(journal):
    rec, sp = _route(_settings(), meta={**_NOTE_META, "type": "observation"})
    assert rec["decision"] == "save_only"
    rec2, _ = _route(_settings(), text="купить молоко")
    assert rec2["decision"] == "save_only" and rec2["reason"] == "short"
    sp.assert_not_called()


def test_route_spawns_in_picked_project_and_journals_sid(journal):
    rec, sp = _route(_settings())
    assert rec["decision"] == "spawned" and rec["project"] == "govori" and rec["sid"] == "govori__golos-x"
    project, prompt, name = sp.call_args.args[1], sp.call_args.args[2], sp.call_args.args[3]
    assert project == "govori"
    assert IDEA_TEXT in prompt and "без «да» владельца" in prompt
    assert name == "golos-govori-streaming"
    rows = _rows(journal)
    assert len(rows) == 1 and rows[0]["sid"] == "govori__golos-x" and rows[0]["note_id"] == "n1"


def test_route_team_or_unknown_project_falls_back_to_life(journal):
    rec, sp = _route(_settings(), pick="vipzal")
    assert rec["project"] == "life" and rec["project_source"].startswith("fallback:llm_unknown")
    rec2, _ = _route(_settings(), pick="nope")
    assert rec2["project"] == "life"


def test_route_rate_limit(journal):
    s = _settings(max_spawns_per_hour=2)
    _route(s)
    _route(s)
    rec, sp = _route(s)
    assert rec["decision"] == "rate_limited"
    sp.assert_not_called()


def test_route_spawn_failure_is_journaled(journal):
    rec, _ = _route(_settings(), spawn=(None, "http 500: boom"))
    assert rec["decision"] == "spawn_failed" and "boom" in rec["error"]
    assert _rows(journal)[-1]["decision"] == "spawn_failed"


def test_env_kill_switch(monkeypatch):
    from govori import note_routing

    monkeypatch.setattr(note_routing.cfg, "CONFIG", MagicMock(note_routing={"enabled": True}))
    assert note_routing.settings()["enabled"] is True
    monkeypatch.setenv("GOVORI_NOTE_ROUTING", "off")
    assert note_routing.settings()["enabled"] is False


def test_find_duplicate_respects_window(journal):
    from govori import note_routing

    old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)).isoformat()
    journal.write_text(json.dumps({"ts": old, "event": "saved", "text_sha": "abc", "note_id": "o"}) + "\n")
    assert note_routing.find_duplicate("abc", None, window_sec=1800) is None
    note_routing.journal({"event": "saved", "text_sha": "abc", "note_id": "n"})
    assert note_routing.find_duplicate("abc", None, window_sec=1800)["note_id"] == "n"


def test_classify_do_command_is_saved_but_session_ask_is_not(client, journal):
    meta = {**_NOTE_META, "intent": "do", "type": "todo"}
    with patch("govori.intents.classify_do_action",
               return_value={"action": "other", "message": None, "candidates": []}):
        r, _tr, save, route = _classify(client, make_wav_bytes(1.4), meta=meta)
    assert r.json()["saved"] is True
    save.assert_called_once()
    route.assert_called_once()
    token = r.json()["token"]
    with patch("govori.intents.dispatch_command") as dispatch, patch("govori.intents.log_intent_decision"):
        r2 = client.post(f"/note?stage=execute&token={token}&intent=do", headers=AUTH)
    assert "сохранена" in r2.json()["answer"]
    dispatch.assert_not_called()   # второй раз не сохраняет

    with patch("govori.intents.classify_do_action",
               return_value={"action": "session_ask", "message": "x", "candidates": ["a"]}):
        r3, _tr, save3, _route = _classify(client, make_wav_bytes(1.6), text="спроси у сессии статус", meta=meta)
    assert r3.json()["saved"] is False
    save3.assert_not_called()


# ── stage=auto: один запрос шортката ──────────────────────────────────────

def _auto(client, body: bytes, meta: dict, text: str = IDEA_TEXT, headers=None):
    save = MagicMock(return_value=dict(_SAVED))
    with patch("govori.server._decode_audio", return_value=(FAKE_AUDIO, 12.0)), \
         patch("govori.server._check_audio_quality", return_value=None), \
         patch("govori.transcribe.transcribe_with_fallback", return_value=text), \
         patch("govori.correct.correct_transcript", side_effect=lambda t, **kw: (t, [])), \
         patch("govori.notes._is_hallucination", return_value=False), \
         patch("govori.notes.save_or_merge_note", save), \
         patch("govori.intents.classify_intent", return_value=dict(meta)), \
         patch("govori.intents.brain_answer", return_value="Relay стоит 0 ₽") as brain, \
         patch("govori.intents.log_intent_decision"), \
         patch("govori.note_routing.route_note"):
        r = client.post("/note?stage=auto&text=1", content=body,
                        headers={**(headers or AUTH), "Content-Type": "application/octet-stream"})
    return r, save, brain


def test_auto_note_saves_and_returns_plain_line(client, journal):
    r, save, brain = _auto(client, make_wav_bytes(1.0), _NOTE_META)
    assert r.status_code == 200 and "text/plain" in r.headers["content-type"]
    assert r.text.startswith("✓ сохранено")
    save.assert_called_once()
    brain.assert_not_called()


def test_auto_ask_answers_from_brain_once(client, journal):
    meta = {**_NOTE_META, "intent": "ask"}
    body = make_wav_bytes(1.2)
    r, save, brain = _auto(client, body, meta, text="сколько стоит relay")
    assert r.text == "🔍 Relay стоит 0 ₽"
    save.assert_not_called()
    r2, _save, brain2 = _auto(client, body, meta, text="сколько стоит relay")
    assert r2.text == "🔍 Relay стоит 0 ₽"
    brain2.assert_not_called()   # повтор шортката — ответ из кэша


def test_customer_token_cannot_ask(client, journal, customer_token):
    meta = {**_NOTE_META, "intent": "ask"}
    r, save, brain = _auto(client, make_wav_bytes(0.7), meta,
                           headers={"X-Govori-Token": customer_token, "X-Device-Id": "dev-1"})
    assert r.status_code == 200
    assert r.text.startswith("✓ сохранено")
    brain.assert_not_called()
    save.assert_called_once()
