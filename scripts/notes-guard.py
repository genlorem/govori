#!/usr/bin/env python3
"""Сторож голосовых заметок Говори без LLM (de-vps).

Сверяет четыре источника:
  1. журнал relay  ~/.config/govori/relay*.log      — пришёл ли запрос /note и чем кончился;
  2. журнал маршрута ~/govori-notes/index/note-routing.jsonl — saved / route / choice / auto_done;
  3. индекс        ~/life/index/recent.jsonl         — заметка попала в индекс;
  4. файлы         ~/life/notes/{year}/{month}/*.md  — файл заметки на диске.

Находки (kind):
  classify_without_note — запрос classify/auto с intent note|do без сохранённой заметки;
  fallback_other        — заметка type=other из-за отказа классификатора (contexts=[default]
                          или ошибка Anthropic в журнале relay рядом);
  other_share           — за сутки ≥ 2 заметок other и их доля ≥ 50 %;
  relay_silent          — нет запросов /note и /dict ≥ 48 ч при обычном потоке ≥ 3 в сутки;
  relay_down            — юнит govori-relay не active или relay не отвечает по HTTP;
  do_save_only          — явная команда (intent=do) ушла в save_only;
  route_missing         — сохранённая заметка без решения маршрута;
  route_failed          — маршрут spawn_failed / error, save_failed, auto job с ошибкой;
  file_missing          — путь из журнала или индекса не существует на диске.

Выход: 0 — норма, 1 — есть новая (не подтверждённая) находка, stdout — что именно; 2 — сбой.
--sm-check инвертирует 0/1 под условие пробуждения крона session-manager (0 = будить).
Подтвердить находку после разбора: --ack <key> … | --ack-all.
Каждый прогон пишет строку в ~/govori-notes/index/notes-guard.jsonl.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

HOME = Path.home()
DEFAULTS = {
    'log_glob': str(HOME / '.config/govori/relay*.log'),
    'journal': str(HOME / 'govori-notes/index/note-routing.jsonl'),
    'index': str(HOME / 'life/index/recent.jsonl'),
    'state': str(HOME / 'govori-notes/index/notes-guard-state.json'),
    'runs': str(HOME / 'govori-notes/index/notes-guard.jsonl'),
    'relay_url': 'http://172.17.0.1:8765/',
    'unit': 'govori-relay',
}

# Пороги (обоснование — docs/design/notes-agent.md §«Пороги»).
LOOKBACK_H = 72            # живой прогон смотрит события за 3 суток
GRACE_MIN = 10             # запрос моложе 10 мин ещё может быть в обработке
MATCH_BEFORE_S = 180       # «✎ saved» / saved пишется до строки classify (до 3 мин)
MATCH_AFTER_S = 900        # execute / async-фон могут сохранить позже (до 15 мин)
REPLAY_DEDUP_S = 600       # повтор шортката с тем же size+dur в окне 10 мин — один запрос
ERROR_NEAR_S = 180         # ошибка классификатора за 3 мин до заметки other
OTHER_MIN = 2
OTHER_SHARE = 0.5
SILENT_H = 48
SILENT_BASELINE_DAYS = 14
SILENT_BASELINE_PER_DAY = 3.0  # replay 28.07–05.12: при 1.0 — 8 тревог, из них 6 на потоке 1–2,6 в сутки

UTC = dt.timezone.utc
LOG_RE = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ \| (\w+)\s*\| (\S+) - (.*)$')
REQ_RE = re.compile(r'^/(note|dict) (?:stage=(\w+) )?(?:async accepted )?size=(\d+)B dur=([\d.]+)s(.*)$')
INTENT_RE = re.compile(r'intent=(\w+)')
ACTION_RE = re.compile(r'action=(\w+)')
ERROR_MARKERS = ('Classify error', 'intent classify error', 'anthropic failover', 'save_failed',
                 'auto job failed', 'transcribe_failed')
LIVE_PATH_PREFIX = str(HOME)
TEST_LATENCY_MS = 50       # мок-запросы pytest (latency 1 мс) писались в боевой relay.log до 05.12.2026
TRANSCRIPT_RE = re.compile(r'^→ (.*)$')
# Копия govori/transcribe.py: WHISPER_HALLUCINATIONS (сторож работает без зависимостей проекта).
HALLUCINATIONS = {
    'продолжение следует', 'спасибо за просмотр', 'спасибо за внимание', 'субтитры создал', 'субтитры сделал',
    'субтитры подготовил', 'субтитры создавал dimatorzok', 'редактор субтитров а.семкин корректор а.кулакова',
    'подписывайтесь на канал', 'подпишитесь на канал', 'до свидания', 'до новых встреч', 'пока',
    'thanks for watching', 'thank you for watching', 'to be continued', 'subscribe', 'like and subscribe',
    'you', 'the end', 'bye', '', 'ご視聴ありがとうございました',
}
LATENCY_RE = re.compile(r'latency=(\d+)ms')


# Копия govori/transcribe.py: _SHORT_HALLUCINATION_RE и _SHORT_HALLUCINATION_MAX. Длинная речь
# с приклеенным хвостом «Субтитры создавал DimaTorzok» (03.10.2026, 867 симв.) — настоящая заметка.
SHORT_HALLUCINATION_RE = re.compile(
    r'dimatorzok|^субтитры\b|^редактор субтитров|^присоединяйтесь к нам\b|^подписывайтесь\b', re.IGNORECASE)
SHORT_HALLUCINATION_MAX = 70


def is_hallucination(text: str) -> bool:
    t = (text or '').lower().strip().rstrip('.!?,;:…').strip()
    if t in HALLUCINATIONS:
        return True
    return len(t) <= SHORT_HALLUCINATION_MAX and bool(SHORT_HALLUCINATION_RE.search(t))


# ── Загрузка ──────────────────────────────────────────────────────────────

def _parse_ts(s: str) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def load_log(pattern: str) -> tuple[list[dict], list[dict]]:
    """(запросы, ошибки). Строки relay.log пишутся дважды (stdout + файл), ротации
    пересекаются — уникальные строки, порядок по времени."""
    seen: set[str] = set()
    lines: list[str] = []
    for path in sorted(glob.glob(os.path.expanduser(pattern))):
        try:
            with open(path, encoding='utf-8', errors='replace') as f:
                for line in f:
                    if line in seen:
                        continue
                    seen.add(line)
                    lines.append(line.rstrip('\n'))
        except OSError:
            continue
    requests, errors = [], []
    heard: list[tuple[dt.datetime, str]] = []   # расшифровки (чанки) с прошлого запроса
    for line in lines:
        m = LOG_RE.match(line)
        if not m:
            continue
        ts = dt.datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S').replace(tzinfo=UTC)
        level, msg = m.group(2), m.group(4)
        t = TRANSCRIPT_RE.match(msg)
        if t and 'transcribe' in m.group(3):
            heard.append((ts, t.group(1)))
            continue
        r = REQ_RE.match(msg)
        if r and level == 'INFO':
            tail = r.group(5)
            lm = LATENCY_RE.search(tail)
            if lm and int(lm.group(1)) < TEST_LATENCY_MS:
                continue
            im, am = INTENT_RE.search(tail), ACTION_RE.search(tail)
            # Галлюцинация — только если все чанки этой записи пустые фразы Whisper: у длинной
            # записи (04.10.2026, 155 с) последний чанк «Субтитры…», а речь в первых.
            chunks = [x for t0, x in heard if (ts - t0).total_seconds() <= 120]
            heard = []
            requests.append({
                'ts': ts, 'endpoint': r.group(1), 'stage': r.group(2) or ('auto' if 'async accepted' in msg else None),
                'size': int(r.group(3)), 'dur': float(r.group(4)),
                'intent': im.group(1) if im else None, 'action': am.group(1) if am else None,
                'async': 'async accepted' in msg,
                'hallucination': bool(chunks) and all(is_hallucination(x) for x in chunks),
            })
            continue
        if any(k in msg for k in ERROR_MARKERS):
            errors.append({'ts': ts, 'msg': msg[:160]})
    requests.sort(key=lambda x: x['ts'])
    errors.sort(key=lambda x: x['ts'])
    return requests, errors


def load_jsonl(path: str) -> list[dict]:
    out = []
    try:
        with open(os.path.expanduser(path), encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except FileNotFoundError:
        pass
    return out


def load_data(cfg: dict) -> dict:
    requests, errors = load_log(cfg['log_glob'])
    journal = load_jsonl(cfg['journal'])
    for e in journal:
        e['_ts'] = _parse_ts(e.get('ts'))
    index = [r for r in load_jsonl(cfg['index']) if 'created' in r]
    # note_recovery пишет заметку задним числом (created = время записи голоса). Для replay
    # она «появилась» в момент восстановления: до него запрос classify был потерей.
    recovered = {e.get('note_id'): e['_ts'] for e in journal
                 if e['_ts'] and e.get('event') == 'saved' and 'recovered' in (e.get('action'), e.get('source'))}
    for r in index:
        r['_ts'] = _parse_ts(r.get('created'))
        r['_recovered_at'] = recovered.get(r.get('id'))
    return {'requests': requests, 'errors': errors, 'journal': [e for e in journal if e['_ts']],
            'index': [r for r in index if r['_ts']], 'saved_log': _saved_log_times(cfg['log_glob'])}


def _saved_log_times(pattern: str) -> list[dt.datetime]:
    """Моменты «✎ saved:» в relay.log — сохранение до появления журнала маршрута (до 30.11)."""
    out = set()
    for path in sorted(glob.glob(os.path.expanduser(pattern))):
        try:
            with open(path, encoding='utf-8', errors='replace') as f:
                for line in f:
                    if '✎ saved:' in line or '⇪ merged' in line:
                        m = LOG_RE.match(line.rstrip('\n'))
                        if m:
                            out.add(dt.datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S').replace(tzinfo=UTC))
        except OSError:
            continue
    return sorted(out)


# ── Проверки ──────────────────────────────────────────────────────────────

def _f(kind: str, key: str, ts: dt.datetime, text: str) -> dict:
    return {'kind': kind, 'key': f'{kind}:{key}', 'ts': ts.isoformat(timespec='seconds'), 'text': text}


def _alm(ts: dt.datetime) -> str:
    return (ts + dt.timedelta(hours=5)).strftime('%d.%m %H:%M')


def collapse_replays(requests: list[dict]) -> list[dict]:
    """Шорткат шлёт одну запись дважды: тот же size+dur в 10 мин — один запрос."""
    out: list[dict] = []
    last: dict[tuple, dt.datetime] = {}
    for r in requests:
        k = (r['endpoint'], r['size'], r['dur'])
        prev = last.get(k)
        last[k] = r['ts']
        if prev and (r['ts'] - prev).total_seconds() <= REPLAY_DEDUP_S:
            continue
        out.append(r)
    return out


def check_classify_without_note(data: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    out = []
    saved_j = [e for e in data['journal'] if e.get('event') in ('saved', 'duplicate')
               and 'recovered' not in (e.get('action'), e.get('source'))]
    auto_done = [e for e in data['journal'] if e.get('event') == 'auto_done']
    index_ts = [(r['_ts'], r['_recovered_at']) for r in data['index']]
    for r in collapse_replays([x for x in data['requests'] if x['endpoint'] == 'note']):
        if not (start <= r['ts'] < end) or r['ts'] > end - dt.timedelta(minutes=GRACE_MIN):
            continue
        if r['intent'] == 'ask' or r['action'] == 'session_ask' or r.get('hallucination'):
            continue
        lo, hi = r['ts'] - dt.timedelta(seconds=MATCH_BEFORE_S), r['ts'] + dt.timedelta(seconds=MATCH_AFTER_S)
        if any(lo <= e['_ts'] <= hi and (e.get('dur') is None or abs(float(e['dur']) - r['dur']) < 0.06)
               for e in saved_j):
            continue
        if any(lo <= t <= hi for t in data['saved_log']):
            continue
        if any(lo <= t <= hi and (rec is None or rec <= end) and (rec is None or rec <= hi)
               for t, rec in index_ts):
            continue
        if r['async']:
            done = [e for e in auto_done if r['ts'] <= e['_ts'] <= hi]
            if any(str(e.get('msg', '')).split('\n')[-1].startswith('🔍') for e in done):
                continue
        out.append(_f('classify_without_note', r['ts'].strftime('%Y%m%dT%H%M%S'), r['ts'],
                      f"{_alm(r['ts'])} запрос /note stage={r['stage']} {r['dur']:.0f} с intent={r['intent']} "
                      f"— заметки нет ни в журнале, ни в индексе"))
    return out


def _is_fallback(rec: dict) -> bool:
    return rec.get('type') == 'other' and rec.get('contexts') == ['default']


def check_fallback_other(data: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    out = []
    for r in data['index']:
        if not (start <= r['_ts'] < end) or r.get('type') != 'other' or r['_recovered_at']:
            continue
        near = [e for e in data['errors']
                if r['_ts'] - dt.timedelta(seconds=ERROR_NEAR_S) <= e['ts'] <= r['_ts'] + dt.timedelta(seconds=5)]
        if not (_is_fallback(r) or near):
            continue
        why = near[0]['msg'][:90] if near else 'contexts=[default] — запасной ответ классификатора'
        out.append(_f('fallback_other', r.get('id', '?'), r['_ts'],
                      f"{_alm(r['_ts'])} заметка {r.get('id')} сохранена как other: {why}"))
    return out


def check_other_share(data: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    """Скользящие сутки на момент прихода новой заметки other. Сутки, где все other —
    запасной ответ классификатора, уже покрыты fallback_other и здесь не дублируются:
    other_share ловит дрейф качества классификатора при живом API."""
    out, seen_days = [], set()
    notes = sorted(data['index'], key=lambda r: r['_ts'])
    for r in notes:
        if not (start <= r['_ts'] < end) or r.get('type') != 'other' or r['_recovered_at']:
            continue
        day = [x for x in notes if not x['_recovered_at'] and r['_ts'] - dt.timedelta(hours=24) < x['_ts'] <= r['_ts']]
        other = [x for x in day if x.get('type') == 'other']
        if all(_is_fallback(x) for x in other):
            continue
        if len(other) >= OTHER_MIN and len(other) / len(day) >= OTHER_SHARE:
            d = r['_ts'].strftime('%Y%m%d')
            if d in seen_days:
                continue
            seen_days.add(d)
            out.append(_f('other_share', d, r['_ts'],
                          f"{_alm(r['_ts'])} за сутки {len(other)} из {len(day)} заметок other "
                          f"(порог ≥ {OTHER_MIN} и ≥ {OTHER_SHARE:.0%})"))
    return out


def check_relay_silent(data: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    times = sorted(r['ts'] for r in data['requests'])
    out = []
    # Каждая пауза ≥ SILENT_H, у которой момент «SILENT_H после последнего запроса» в окне.
    points = list(zip(times, times[1:] + [end]))
    for a, b in points:
        alarm_at = a + dt.timedelta(hours=SILENT_H)
        ongoing = b == end  # тишина длится до «сейчас» — тревога, даже если началась до окна
        if b < alarm_at or not (start <= alarm_at < end or (ongoing and alarm_at < end)):
            continue
        base_from = a - dt.timedelta(days=SILENT_BASELINE_DAYS)
        base = sum(1 for t in times if base_from <= t <= a)
        if base / SILENT_BASELINE_DAYS < SILENT_BASELINE_PER_DAY:
            continue
        out.append(_f('relay_silent', alarm_at.strftime('%Y%m%d'), alarm_at,
                      f"{_alm(alarm_at)} relay молчит {SILENT_H} ч (последний запрос {_alm(a)}), "
                      f"обычный поток {base / SILENT_BASELINE_DAYS:.1f} в сутки"))
    return out


def check_routing(data: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    out = []
    j = data['journal']
    routes = {e.get('note_id'): e for e in j if e.get('event') == 'route'}
    for e in j:
        ts = e['_ts']
        if not (start <= ts < end):
            continue
        ev = e.get('event')
        nid = e.get('note_id') or e.get('audio_sha') or e.get('text_sha') or '?'
        if ev == 'route' and e.get('intent') == 'do' and e.get('decision') == 'save_only':
            out.append(_f('do_save_only', nid, ts,
                          f"{_alm(ts)} команда (intent=do) {nid} ушла в save_only: {e.get('reason')}"))
        elif ev == 'route' and e.get('decision') in ('spawn_failed', 'error'):
            out.append(_f('route_failed', nid, ts, f"{_alm(ts)} маршрут {nid}: {e.get('decision')} {e.get('reason') or ''}".rstrip()))
        elif ev == 'choice' and e.get('decision') == 'spawn_failed':
            out.append(_f('route_failed', f'choice-{nid}', ts, f"{_alm(ts)} кнопка бота по {nid}: spawn_failed"))
        elif ev == 'save_failed':
            out.append(_f('route_failed', f'save-{nid}', ts,
                          f"{_alm(ts)} save_failed — текст в журнале маршрута (text_sha={e.get('text_sha')})"))
        elif ev == 'auto_done' and '✗' in str(e.get('msg', '')):
            out.append(_f('route_failed', f'auto-{nid}', ts, f"{_alm(ts)} auto job: {str(e.get('msg'))[:120]}"))
        elif ev == 'saved' and e.get('source') == 'classify' and e.get('note_id') not in routes \
                and ts <= end - dt.timedelta(minutes=GRACE_MIN):
            out.append(_f('route_missing', nid, ts, f"{_alm(ts)} заметка {nid} сохранена, решения маршрута нет"))
    return out


def check_files(data: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    out = []
    # Только индекс: запись в журнале без записи в индексе и без файла — ручная уборка тестовых
    # заметок (30.11.2026, kitchen-filter ×3); индекс со ссылкой на пропавший файл — потеря.
    paths = [(r['_ts'], r.get('id'), r.get('path')) for r in data['index']]
    seen = set()
    for ts, nid, p in paths:
        if not p or p in seen or not (start <= ts < end) or not str(p).startswith(LIVE_PATH_PREFIX):
            continue
        seen.add(p)
        if not os.path.exists(p):
            out.append(_f('file_missing', nid or p, ts, f"{_alm(ts)} файла заметки нет: {p}"))
    return out


def check_relay_alive(cfg: dict, now: dt.datetime) -> list[dict]:
    out = []
    try:
        r = subprocess.run(['systemctl', '--user', 'is-active', cfg['unit']], capture_output=True, text=True, timeout=10)
        state = r.stdout.strip() or r.stderr.strip()
    except Exception as exc:  # noqa: BLE001
        state = f'systemctl: {exc}'
    if state != 'active':
        out.append(_f('relay_down', now.strftime('%Y%m%dT%H'), now, f"юнит {cfg['unit']}: {state}"))
        return out
    try:
        with urllib.request.urlopen(cfg['relay_url'], timeout=10) as resp:
            code = resp.status
    except Exception as exc:  # noqa: BLE001
        code = str(exc)[:80]
    if code != 200:
        out.append(_f('relay_down', now.strftime('%Y%m%dT%H'), now, f"relay {cfg['relay_url']} ответил {code}"))
    return out


CHECKS = (check_classify_without_note, check_fallback_other, check_other_share, check_relay_silent,
          check_routing, check_files)


def evaluate(data: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    out = []
    for fn in CHECKS:
        out.extend(fn(data, start, end))
    return sorted(out, key=lambda f: f['ts'])


# ── Состояние, журнал прогонов, режимы ───────────────────────────────────

def load_state(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (FileNotFoundError, json.JSONDecodeError):
        return {'acked': {}}


def save_state(path: str, state: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(p)


def append_run(path: str, rec: dict) -> None:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except OSError:
        pass


def run_live(cfg: dict, now: dt.datetime, data: dict | None = None, probe: bool = True) -> tuple[int, str, list[dict]]:
    data = data if data is not None else load_data(cfg)
    found = evaluate(data, now - dt.timedelta(hours=LOOKBACK_H), now)
    if probe:
        found += check_relay_alive(cfg, now)
    state = load_state(cfg['state'])
    fresh = [f for f in found if f['key'] not in state.get('acked', {})]
    append_run(cfg['runs'], {'ts': now.isoformat(timespec='seconds'), 'mode': 'live', 'found': len(found),
                             'new': len(fresh), 'keys': [f['key'] for f in fresh],
                             'kinds': dict(collections.Counter(f['kind'] for f in fresh))})
    if not fresh:
        return 0, '', fresh
    lines = [f"Говори, сторож заметок: {len(fresh)} находк(и) (подтвердить: notes-guard.py --ack <key>)"]
    lines += [f"• [{f['key']}] {f['text']}" for f in fresh]
    return 1, '\n'.join(lines), fresh


def run_replay(cfg: dict, since: dt.datetime, until: dt.datetime, data: dict | None = None) -> dict:
    """Прогон по дням: какие тревоги поднял бы сторож, если бы работал всё окно."""
    data = data if data is not None else load_data(cfg)
    found = evaluate(data, since, until)
    by_kind = collections.Counter(f['kind'] for f in found)
    by_day = collections.Counter(f['ts'][:10] for f in found)
    return {'since': since.date().isoformat(), 'until': until.date().isoformat(), 'total': len(found),
            'alarm_days': len(by_day), 'by_kind': dict(by_kind), 'findings': found}


def run_report(cfg: dict, now: dt.datetime, days: int, data: dict | None = None) -> str:
    data = data if data is not None else load_data(cfg)
    start = now - dt.timedelta(days=days)
    notes = [r for r in data['index'] if start <= r['_ts'] < now]
    routes = [e for e in data['journal'] if e.get('event') == 'route' and start <= e['_ts'] < now]
    choices = [e for e in data['journal'] if e.get('event') == 'choice' and start <= e['_ts'] < now]
    found = evaluate(data, start, now)
    types = collections.Counter(r.get('type') for r in notes)
    dec = collections.Counter(e.get('decision') for e in routes)
    proj = collections.Counter(e.get('project') for e in routes + choices if e.get('decision') == 'spawned')
    kinds = collections.Counter(f['kind'] for f in found)
    lines = [f"Говори · заметки за {days} дн. (до {_alm(now)})",
             f"• заметок: {len(notes)} — " + (', '.join(f'{k} {v}' for k, v in types.most_common()) or 'нет'),
             f"• маршрут: " + (', '.join(f'{k} {v}' for k, v in dec.most_common()) or 'нет')
             + (f"; кнопки бота: {len(choices)}" if choices else ''),
             f"• сессии по проектам: " + (', '.join(f'{k} {v}' for k, v in proj.most_common()) or 'нет'),
             f"• потери и сбои: " + (', '.join(f'{k} {v}' for k, v in kinds.most_common()) or '0')]
    return '\n'.join(lines)


def _cfg_from_args(a: argparse.Namespace) -> dict:
    cfg = dict(DEFAULTS)
    for k in DEFAULTS:
        v = getattr(a, k, None)
        if v:
            cfg[k] = v
    return cfg


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    for k in DEFAULTS:
        ap.add_argument(f"--{k.replace('_', '-')}", dest=k)
    ap.add_argument('--now', help='ISO-время «сейчас» (тесты)')
    ap.add_argument('--no-probe', action='store_true', help='без systemctl/HTTP (тесты, replay)')
    ap.add_argument('--sm-check', action='store_true', help='коды под check крона SM: 0 = будить, 1 = тихо')
    ap.add_argument('--ack', nargs='+', metavar='KEY')
    ap.add_argument('--ack-all', action='store_true')
    ap.add_argument('--replay', action='store_true')
    ap.add_argument('--since')
    ap.add_argument('--until')
    ap.add_argument('--report', action='store_true')
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    cfg = _cfg_from_args(a)
    now = _parse_ts(a.now) if a.now else dt.datetime.now(UTC).replace(microsecond=0)

    if a.ack or a.ack_all:
        state = load_state(cfg['state'])
        keys = a.ack or []
        if a.ack_all:
            _, _, fresh = run_live(cfg, now, probe=not a.no_probe)
            keys = [f['key'] for f in fresh]
        for k in keys:
            state.setdefault('acked', {})[k] = now.isoformat(timespec='seconds')
        save_state(cfg['state'], state)
        print(f'подтверждено: {len(keys)}')
        return 0

    if a.replay:
        since = _parse_ts(a.since) if a.since else now - dt.timedelta(days=30)
        until = _parse_ts(a.until) if a.until else now
        res = run_replay(cfg, since, until)
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=1))
        else:
            print(f"replay {res['since']} … {res['until']}: тревог {res['total']}, дней с тревогой {res['alarm_days']}, "
                  f"по видам {res['by_kind']}")
            for f in res['findings']:
                print(f"• [{f['key']}] {f['text']}")
        return 0

    if a.report:
        print(run_report(cfg, now, a.days))
        return 0

    try:
        code, text, _ = run_live(cfg, now, probe=not a.no_probe)
    except Exception as exc:  # noqa: BLE001
        print(f'notes-guard сбой: {exc}')
        return 2
    if text:
        print(text)
    if a.sm_check:
        return 0 if code == 1 else 1
    return code


if __name__ == '__main__':
    sys.exit(main())
