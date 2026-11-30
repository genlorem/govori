"""Восстановление голосовых заметок, потерянных relay, из relay.log.

С 29.07.2026 шорткат iPhone не доходил до stage=execute, и заметка не
сохранялась; текст оставался только в логе (строки «→ <текст>» от
transcribe_with_fallback). Парсер собирает текст каждого запроса /note между
«/note received» и строкой итога classify.

Ограничения лога: запись длиннее 30 с режется на куски, куски идут
параллельно, и в логе они в порядке завершения — порядок абзацев может
слегка плыть (такие заметки помечаются review). Правка глоссария
(correct_transcript) в лог не попадает — текст сырой.

Запуск на de-vps (venv relay, окружение relay):
    python -m govori.note_recovery --log ~/.config/govori/relay.log --since 2026-07-29T14:36 [--apply]
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
from pathlib import Path

_TS = r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})'
_RECEIVED = re.compile(_TS + r' \|.*/note received (\d+) bytes')
_CHUNKED = re.compile(_TS + r' \|.*Long audio [\d.]+s → (\d+) chunks')
_TEXT = re.compile(_TS + r' \|.*transcribe_with_fallback:\d+ - → (.*)$')
_CLASSIFY = re.compile(
    _TS + r' \|.*/note stage=classify size=(\d+)B dur=([\d.]+)s latency=(\d+)ms'
    r' -> intent=(\w+) target=(\S+)(?: action=(\S+))?')


def _ts(s: str) -> datetime.datetime:
    return datetime.datetime.strptime(s, '%Y-%m-%d %H:%M:%S.%f').replace(tzinfo=datetime.timezone.utc)


def parse_log(lines) -> list[dict]:
    """Запросы /note stage=classify с текстом. Повторы строк (двойной хендлер) схлопнуты."""
    out: list[dict] = []
    cur: dict | None = None
    seen: set = set()
    for raw in lines:
        line = raw.rstrip('\n')
        if line in seen:
            continue  # каждая строка loguru в relay.log продублирована
        m = _RECEIVED.match(line)
        if m:
            cur = {'started': m.group(1), 'texts': [], 'chunks': 1}
            seen = {line}
            continue
        if cur is None:
            continue
        seen.add(line)
        m = _CHUNKED.match(line)
        if m:
            cur['chunks'] = int(m.group(2))
            continue
        m = _TEXT.match(line)
        if m:
            cur['texts'].append(m.group(2).strip())
            continue
        m = _CLASSIFY.match(line)
        if m:
            target = m.group(6)
            out.append({
                'ts': _ts(m.group(1)).isoformat(timespec='seconds'),
                'size': int(m.group(2)), 'dur': float(m.group(3)), 'latency_ms': int(m.group(4)),
                'intent': m.group(5), 'target': None if target == 'None' else target,
                'action': None if m.group(7) in (None, 'None') else m.group(7),
                'chunks': cur['chunks'],
                'text': ' '.join(t for t in cur['texts'] if t).strip(),
            })
            cur = None
            seen = set()
    return out


def select(records: list[dict], since: datetime.datetime, is_junk=None) -> list[dict]:
    """Только потерянные заметки: после since, intent note (или do без session_ask),
    без тестовых прогонов (latency < 100 мс) и без повтора шортката."""
    picked: list[dict] = []
    for r in records:
        ts = datetime.datetime.fromisoformat(r['ts'])
        if ts < since or not r['text'] or r['latency_ms'] < 100:
            continue
        if r['intent'] == 'ask' or r['action'] == 'session_ask':
            continue
        if is_junk and is_junk(r['text']):
            continue  # галлюцинация Whisper на тишине
        prev = picked[-1] if picked else None
        if prev and prev['size'] == r['size'] and \
                (ts - datetime.datetime.fromisoformat(prev['ts'])).total_seconds() < 300:
            continue  # шорткат шлёт одну запись дважды
        picked.append(r)
    return picked


def apply(records: list[dict]) -> list[dict]:
    """Сохранить заметки с исходным временем. Идемпотентно по text_sha в журнале."""
    from govori import config as cfg  # noqa: PLC0415
    from govori import note_routing, notes  # noqa: PLC0415

    if not cfg.NOTES_CFG:  # вне relay конфиг и плагины не загружены
        cfg.install_runtime_config(cfg.load_config(), cfg.load_plugins())
    if not cfg.NOTES_CFG:
        raise SystemExit('notes plugin not configured (NOTES_CFG пуст)')
    results = []
    for r in records:
        t_sha = note_routing.text_sha(r['text'])
        if note_routing.find_duplicate(t_sha, None, window_sec=10 ** 9):
            results.append({**r, 'status': 'already'})
            continue
        meta = notes.classify_note(r['text'])
        if r['chunks'] > 1:
            meta['review'] = True  # порядок кусков по логу может плыть
        created = datetime.datetime.fromisoformat(r['ts']).astimezone()
        path, note_id = notes._save_note_with_meta(r['text'], r['dur'], meta, now=created,
                                                    source='voice-recovered')
        note_routing.journal({'event': 'saved', 'note_id': note_id, 'path': path, 'action': 'recovered',
                              'text_sha': t_sha, 'chars': len(r['text']), 'dur': r['dur'],
                              'type': meta.get('type'), 'intent': r['intent'], 'source': 'recovered',
                              'orig_ts': r['ts']})
        results.append({**r, 'status': 'saved', 'note_id': note_id, 'path': path, 'type': meta.get('type')})
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--log', action='append', required=True, help='relay.log (можно несколько)')
    ap.add_argument('--since', default='2026-07-29T14:36:00+00:00')
    ap.add_argument('--until', default=None, help='ISO-время: записи позже уже сохраняет сам classify')
    ap.add_argument('--apply', action='store_true', help='сохранить (без флага — только список)')
    args = ap.parse_args()
    since = datetime.datetime.fromisoformat(args.since)
    if since.tzinfo is None:
        since = since.replace(tzinfo=datetime.timezone.utc)
    records: list[dict] = []
    for p in args.log:
        with Path(p).expanduser().open(encoding='utf-8', errors='replace') as f:
            records.extend(parse_log(f))
    records.sort(key=lambda r: r['ts'])
    from govori.transcribe import _is_hallucination  # noqa: PLC0415

    if args.until:
        until = datetime.datetime.fromisoformat(args.until)
        until = until if until.tzinfo else until.replace(tzinfo=datetime.timezone.utc)
        records = [r for r in records if datetime.datetime.fromisoformat(r['ts']) < until]
    picked = select(records, since, is_junk=_is_hallucination)
    # Ротированный и текущий лог перекрываются — схлопнуть одинаковые запросы.
    uniq = {(r['ts'], r['size']): r for r in picked}
    picked = sorted(uniq.values(), key=lambda r: r['ts'])
    if args.apply:
        picked = apply(picked)
    for r in picked:
        print(json.dumps({k: (v[:120] + '…' if k == 'text' and len(v) > 120 else v)
                          for k, v in r.items()}, ensure_ascii=False))
    print(f'# итого: {len(picked)}')


if __name__ == '__main__':
    main()
