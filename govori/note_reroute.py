"""Доклассификация и повтор маршрута одной сохранённой заметки (инструмент агента govori-notes).

Случаи из сторожа scripts/notes-guard.py:
  fallback_other — классификатор отказал (429), заметка легла как other/[default]:
      --reclassify заново зовёт Haiku, правит frontmatter и строку индекса, затем маршрут;
  do_save_only / route_failed / route_missing — заметка сохранена, сессия не поднялась:
      маршрут повторяется с той же классификацией.

Без --apply только печатает план (тип, intent, решение should_spawn). Повтор маршрута
пишет в журнал обычное событие route и событие reroute (by=notes-agent).

Запуск на de-vps (venv и окружение relay):
    cd ~/Projects/govori && set -a && . ~/.config/govori/env && set +a
    .venv/bin/python -m govori.note_reroute <note_id> [--reclassify] [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path

FM_LIST_KEYS = ('contexts', 'tags', 'related_stuck')


def read_note(path: Path) -> tuple[dict, str]:
    """(frontmatter, текст). Frontmatter пишет notes._save_note_with_meta: `key: value`, списки — JSON."""
    raw = path.read_text(encoding='utf-8')
    if not raw.startswith('---\n'):
        return {}, raw.strip()
    head, _, body = raw[4:].partition('\n---\n')
    fm: dict = {}
    for line in head.splitlines():
        key, sep, val = line.partition(': ')
        if not sep:
            continue
        val = val.strip()
        if key in FM_LIST_KEYS:
            try:
                val = json.loads(val)
            except json.JSONDecodeError:
                val = [val]
        fm[key] = val
    return fm, body.strip()


def write_meta(path: Path, meta: dict) -> None:
    """Обновить type/contexts/urgency/tags/related_stuck во frontmatter, снять review."""
    raw = path.read_text(encoding='utf-8')
    head, _, body = raw[4:].partition('\n---\n')
    out = []
    for line in head.splitlines():
        key = line.partition(': ')[0]
        if key == 'review':
            continue
        if key in ('type', 'urgency'):
            line = f'{key}: {meta[key]}'
        elif key in FM_LIST_KEYS:
            line = f'{key}: {json.dumps(meta.get(key) or [], ensure_ascii=False)}'
        out.append(line)
    out.append('reclassified: true')
    _atomic_write(path, '---\n' + '\n'.join(out) + '\n---\n' + body)


def update_index(index_path: Path, note_id: str, meta: dict) -> bool:
    if not index_path.exists():
        return False
    lines, hit = [], False
    for line in index_path.read_text(encoding='utf-8').splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            lines.append(line)
            continue
        if rec.get('id') == note_id:
            hit = True
            rec.update({k: meta[k] for k in ('contexts', 'type', 'urgency', 'related_stuck') if k in meta})
            line = json.dumps(rec, ensure_ascii=False)
        lines.append(line)
    if hit:
        _atomic_write(index_path, '\n'.join(lines) + '\n')
    return hit


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f'.{path.name}.')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(tmp, path)


def find_note(note_id: str, index_path: Path) -> tuple[Path | None, dict | None]:
    if index_path.exists():
        for line in index_path.read_text(encoding='utf-8').splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get('id') == note_id:
                return Path(rec['path']), rec
    return None, None


def last_saved_event(note_id: str) -> dict:
    from govori import note_routing  # noqa: PLC0415

    for rec in reversed(note_routing._journal_tail(5000)):
        if rec.get('event') == 'saved' and rec.get('note_id') == note_id:
            return rec
    return {}


def run(note_id: str, *, reclassify: bool, apply: bool, intent: str | None = None) -> dict:
    from govori import config as cfg  # noqa: PLC0415
    from govori import note_routing, notes  # noqa: PLC0415

    if not cfg.NOTES_CFG:
        cfg.install_runtime_config(cfg.load_config(), cfg.load_plugins())
    if not cfg.NOTES_CFG:
        raise SystemExit('notes plugin not configured (NOTES_CFG пуст)')
    index_path = Path(os.path.expanduser(cfg.NOTES_CFG['index_file']))
    path, _entry = find_note(note_id, index_path)
    if not path or not path.exists():
        raise SystemExit(f'заметка {note_id} не найдена в индексе {index_path} или файла нет')
    fm, text = read_note(path)
    saved = last_saved_event(note_id)
    meta = {'title': note_id.split('_', 2)[-1], 'contexts': fm.get('contexts') or ['default'],
            'type': fm.get('type') or 'other', 'urgency': fm.get('urgency') or 'low',
            'tags': fm.get('tags') or [], 'related_stuck': fm.get('related_stuck') or [],
            'intent': intent or saved.get('intent') or 'note',
            'confidence': 'high' if intent else (saved.get('confidence') or 'high')}
    result: dict = {'note_id': note_id, 'path': str(path), 'chars': len(text), 'before': {
        'type': meta['type'], 'contexts': meta['contexts'], 'intent': meta['intent']}}
    if reclassify:
        fresh = notes.classify_note(text)
        if fresh.get('classify_failed') or fresh.get('review'):
            result['error'] = 'классификатор снова отказал — заметка не тронута'
            return result
        meta.update({k: fresh[k] for k in ('title', 'contexts', 'type', 'urgency', 'tags', 'related_stuck')})
        result['after'] = {'type': meta['type'], 'contexts': meta['contexts']}
    ok, reason = note_routing.should_spawn(text, meta)
    result['plan'] = 'spawn' if ok else f'save_only:{reason}'
    if not apply:
        result['dry_run'] = True
        return result
    if reclassify:
        write_meta(path, meta)
        result['index_updated'] = update_index(index_path, note_id, meta)
    rec = note_routing.route_note(text, meta, note_id=note_id, note_path=str(path))
    note_routing.journal({'event': 'reroute', 'note_id': note_id, 'by': 'notes-agent', 'reclassified': reclassify,
                          'decision': rec.get('decision'), 'project': rec.get('project'), 'sid': rec.get('sid')})
    result.update(decision=rec.get('decision'), project=rec.get('project'), sid=rec.get('sid'),
                  reason=rec.get('reason'))
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('note_id')
    ap.add_argument('--reclassify', action='store_true', help='заново классифицировать (после отказа Haiku)')
    ap.add_argument('--intent', choices=('note', 'do'), help='задать intent (команда, распознанная как заметка)')
    ap.add_argument('--apply', action='store_true', help='выполнить (без флага — только план)')
    a = ap.parse_args()
    print(json.dumps(run(a.note_id, reclassify=a.reclassify, apply=a.apply, intent=a.intent),
                     ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
