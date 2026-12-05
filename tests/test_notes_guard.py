"""Сторож заметок scripts/notes-guard.py: каждая проверка — позитив (тревога) и негатив (норма).

Случаи взяты из истории de-vps: потеря записи шортката (classify без execute, 29.07–30.11.2026),
429 у классификатора (01–02.12), команда intent=do в save_only (05.12), галлюцинации Whisper,
мок-запросы pytest в боевом relay.log, восстановленные задним числом заметки.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "notes_guard", Path(__file__).resolve().parents[1] / "scripts" / "notes-guard.py")
ng = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ng)

NOW = dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.timezone.utc)


def _log(ts: dt.datetime, msg: str, mod: str = "govori.server:_note_classify_or_auto:1055") -> str:
    return f"{ts:%Y-%m-%d %H:%M:%S}.123 | INFO     | {mod} - {msg}"


def _classify(ts, dur=12.0, size=200000, intent="note", action="None", latency=5000):
    return _log(ts, f"/note stage=classify size={size}B dur={dur:.2f}s latency={latency}ms "
                    f"-> intent={intent} target=None action={action}")


def _heard(ts, text):
    return _log(ts, f"→ {text}", "govori.transcribe:transcribe_with_fallback:376")


class Env:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.notes = tmp / "notes"
        self.notes.mkdir()
        self.log_lines: list[str] = []
        self.journal: list[dict] = []
        self.index: list[dict] = []
        self.cfg = {
            "log_glob": str(tmp / "relay*.log"), "journal": str(tmp / "note-routing.jsonl"),
            "index": str(tmp / "recent.jsonl"), "state": str(tmp / "state.json"),
            "runs": str(tmp / "runs.jsonl"), "relay_url": "http://127.0.0.1:9/", "unit": "x",
        }

    def note(self, ts, nid, type_="idea", contexts=("work",), file=True, journal=True, **extra):
        path = self.notes / f"{nid}.md"
        if file:
            path.write_text("---\n---\nтекст\n", encoding="utf-8")
        self.index.append({"id": nid, "created": ts.isoformat(), "path": str(path), "contexts": list(contexts),
                           "type": type_, "urgency": "low", "summary": "x"})
        if journal:
            self.journal.append({"ts": ts.isoformat(), "event": "saved", "note_id": nid, "path": str(path),
                                 "action": "saved", "dur": extra.get("dur", 12.0), "type": type_,
                                 "intent": extra.get("intent", "note"), "source": "classify"})
        return path

    def ev(self, ts, **rec):
        self.journal.append({"ts": ts.isoformat(), **rec})

    def flush(self):
        (self.tmp / "relay.log").write_text("\n".join(self.log_lines) + "\n", encoding="utf-8")
        for name, rows in (("note-routing.jsonl", self.journal), ("recent.jsonl", self.index)):
            (self.tmp / name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                                         encoding="utf-8")
        return ng.load_data(self.cfg)

    def kinds(self, start=None, end=NOW):
        data = self.flush()
        return [f["kind"] for f in ng.evaluate(data, start or NOW - dt.timedelta(days=3), end)]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ng, "LIVE_PATH_PREFIX", str(tmp_path))
    return Env(tmp_path)


def _t(h, m=0, day=5):
    return dt.datetime(2026, 12, day, h, m, tzinfo=dt.timezone.utc)


# ── classify_without_note ────────────────────────────────────────────────

def test_classify_without_saved_note_alarms(env):
    env.log_lines += [_heard(_t(9), "Купить фильтр для воды на кухню"), _classify(_t(9))]
    assert env.kinds() == ["classify_without_note"]


def test_classify_with_saved_note_and_shortcut_replay_is_quiet(env):
    env.log_lines += [_classify(_t(9)), _classify(_t(9) + dt.timedelta(seconds=3), latency=600)]
    env.note(_t(9), "2026-12-05_0900_x", dur=12.0)
    env.ev(_t(9), event="route", note_id="2026-12-05_0900_x", decision="spawned", intent="note")
    assert env.kinds() == []


def test_classify_ask_hallucination_and_test_traffic_are_quiet(env):
    env.log_lines += [
        _classify(_t(8), intent="ask"),
        _heard(_t(9), "Субтитры сделал DimaTorzok"), _classify(_t(9), dur=2.0),
        _classify(_t(10), dur=1.0, size=32044, latency=1),          # мок pytest
    ]
    assert env.kinds() == []


def test_long_speech_with_glued_hallucination_tail_is_a_loss(env):
    text = "Я хочу купить ещё один мини-сервер в Казахстан, домой. " * 5 + "Субтитры создавал DimaTorzok"
    env.log_lines += [_heard(_t(9), text), _classify(_t(9), dur=154.7)]
    assert env.kinds() == ["classify_without_note"]


def test_request_in_flight_is_not_judged_yet(env):
    env.log_lines += [_classify(NOW - dt.timedelta(minutes=3))]
    assert env.kinds() == []


def test_note_recovered_later_still_counts_as_loss_at_request_time(env):
    env.log_lines += [_classify(_t(9, day=1))]
    env.note(_t(9, day=1), "2026-12-01_0900_r", journal=False)
    env.ev(_t(11), event="saved", note_id="2026-12-01_0900_r", action="recovered", source="recovered")
    found = env.kinds(start=_t(0, day=1), end=_t(0, day=2))
    assert found == ["classify_without_note"]


# ── fallback_other / other_share ─────────────────────────────────────────

def test_other_from_classifier_429_alarms(env):
    env.log_lines += [_log(_t(9) - dt.timedelta(seconds=20),
                           "Classify error: Error code: 429 - rate_limit_error", "govori.notes:classify_note:338")]
    env.note(_t(9), "2026-12-05_0900_note", type_="other", contexts=("default",))
    env.ev(_t(9), event="route", note_id="2026-12-05_0900_note", decision="save_only", intent="note")
    assert env.kinds() == ["fallback_other"]


def test_regular_other_is_quiet(env):
    env.note(_t(9), "2026-12-05_0900_fragment", type_="other", contexts=("personal",))
    env.note(_t(10), "2026-12-05_1000_idea", type_="idea")
    for nid in ("2026-12-05_0900_fragment", "2026-12-05_1000_idea"):
        env.ev(_t(10), event="route", note_id=nid, decision="save_only", intent="note")
    assert env.kinds() == []


def test_other_share_drift_alarms_without_api_errors(env):
    for i, nid in enumerate(("a", "b", "c")):
        env.note(_t(8 + i), f"2026-12-05_0{8 + i}00_{nid}", type_="other" if i < 2 else "idea",
                 contexts=("personal",))
        env.ev(_t(8 + i), event="route", note_id=f"2026-12-05_0{8 + i}00_{nid}", decision="save_only")
    assert env.kinds() == ["other_share"]


# ── маршрут ──────────────────────────────────────────────────────────────

def test_command_in_save_only_alarms_and_note_in_save_only_is_quiet(env):
    env.note(_t(4, 46), "cmd", type_="todo", intent="do")
    env.ev(_t(4, 46), event="route", note_id="cmd", intent="do", decision="save_only", reason="short")
    env.note(_t(5), "plain", type_="observation")
    env.ev(_t(5), event="route", note_id="plain", intent="note", decision="save_only", reason="type:observation")
    assert env.kinds() == ["do_save_only"]


def test_saved_without_route_and_spawn_failed_alarm(env):
    env.note(_t(9), "no-route")
    env.note(_t(10), "failed")
    env.ev(_t(10), event="route", note_id="failed", intent="note", decision="spawn_failed", reason="503")
    assert sorted(env.kinds()) == ["route_failed", "route_missing"]


# ── файлы ────────────────────────────────────────────────────────────────

def test_index_entry_without_file_alarms(env):
    env.note(_t(9), "gone", file=False)
    env.ev(_t(9), event="route", note_id="gone", decision="save_only", intent="note")
    assert env.kinds() == ["file_missing"]


def test_journal_only_test_note_deleted_by_hand_is_quiet(env):
    env.ev(_t(9), event="saved", note_id="test", path=str(env.notes / "test.md"), action="saved", source="classify")
    env.ev(_t(9), event="route", note_id="test", decision="save_only", intent="note")
    assert env.kinds() == []


# ── тишина relay ─────────────────────────────────────────────────────────

def _dict(ts):
    return _log(ts, "/dict size=100000B dur=6.00s latency=1300ms -> ok", "govori.server:dict_endpoint:633")


def test_relay_silent_after_busy_flow_alarms(env):
    start = NOW - dt.timedelta(days=17)
    env.log_lines += [_dict(start + dt.timedelta(hours=4 * i)) for i in range(14 * 6)]  # 6 в сутки
    assert "relay_silent" in env.kinds()


def test_relay_quiet_flow_without_requests_is_not_silent_alarm(env):
    start = NOW - dt.timedelta(days=17)
    env.log_lines += [_dict(start + dt.timedelta(days=i)) for i in range(14)]  # 1 в сутки
    assert env.kinds() == []


# ── режимы: коды выхода, ack, журнал прогонов, отчёт ─────────────────────

def test_exit_codes_ack_and_run_journal(env, capsys):
    env.log_lines += [_classify(_t(9))]
    env.flush()
    args = [f"--{k.replace('_', '-')}={v}" for k, v in env.cfg.items()] + ["--now", NOW.isoformat(), "--no-probe"]
    assert ng.main(args) == 1
    out = capsys.readouterr().out
    key = out.split("[", 1)[1].split("]", 1)[0]
    assert key.startswith("classify_without_note:")
    assert ng.main(args + ["--sm-check"]) == 0            # SM: 0 = будить
    assert ng.main(args + ["--ack", key]) == 0
    assert ng.main(args) == 0                              # подтверждённое не будит
    assert ng.main(args + ["--sm-check"]) == 1
    runs = [json.loads(x) for x in Path(env.cfg["runs"]).read_text().splitlines()]
    assert [r["new"] for r in runs] == [1, 1, 0, 0]


def test_weekly_report_counts(env):
    env.note(_t(9), "a", type_="idea")
    env.ev(_t(9), event="route", note_id="a", decision="spawned", project="govori", intent="note")
    env.note(_t(10), "b", type_="todo", intent="do")
    env.ev(_t(10), event="route", note_id="b", decision="save_only", intent="do", reason="short")
    text = ng.run_report(env.cfg, NOW, 7, env.flush())
    assert "заметок: 2" in text and "spawned 1" in text and "govori 1" in text and "do_save_only 1" in text
