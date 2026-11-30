"""Выбор проекта с вероятностями (Jev) и подтверждение в боте Говори.

Проект с вероятностью ≥ confirm_threshold поднимает сессию сразу. Ниже порога
(или без Jev) владелец получает кнопки в своём боте и выбирает проект до
старта сессии. Relay — единственный поллер getUpdates этого бота.

Секреты в env relay: GOVORI_BOT_TOKEN, GOVORI_BOT_CHAT_ID, TYPESAFE_API_KEY.
Токен бота входит в URL Bot API, поэтому тексты ошибок проходят через _mask.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import re
import threading
import uuid

import httpx
from loguru import logger

from . import note_routing as nr

# httpx на INFO печатает URL запроса целиком — вместе с токеном бота.
logging.getLogger('httpx').setLevel(logging.WARNING)

JEV_URL = 'https://api.typesafe.ai/v1/systemone'
TOP_N = 3
MORE_N = 10
PENDING_KEEP = 200
# Как часто обновлять «⏳ Запускаю…», пока session-manager поднимает сессию.
PROGRESS_SEC = 3.0

# Чтение и запись файла ожидающих заметок; он же не даёт двум нажатиям поднять
# две сессии.
_pending_lock = threading.Lock()
_poller: threading.Thread | None = None
_stop = threading.Event()


def _mask(s: object) -> str:
    out = str(s)
    for name in ('GOVORI_BOT_TOKEN', 'TYPESAFE_API_KEY'):
        v = os.environ.get(name)
        if v:
            out = out.replace(v, '***')
    return out[:200]


def bot_credentials() -> tuple[str, str]:
    return (os.environ.get('GOVORI_BOT_TOKEN', '').strip(),
            os.environ.get('GOVORI_BOT_CHAT_ID', '').strip())


def enabled(s: dict) -> bool:
    return bool(s.get('confirm_enabled')) and all(bot_credentials())


# ── Bot API ───────────────────────────────────────────────────────────────

def api(method: str, payload: dict, timeout: float = 20.0) -> dict | None:
    """result ответа Bot API или None. Никогда не бросает."""
    token, _ = bot_credentials()
    if not token:
        return None
    try:
        r = httpx.post(f'https://api.telegram.org/bot{token}/{method}', json=payload, timeout=timeout)
        data = r.json()
        if not data.get('ok'):
            logger.warning('govori-bot {} -> {}', method, _mask(data.get('description')))
            return None
        res = data.get('result')
        return res if isinstance(res, dict) else {'items': res}
    except Exception as exc:
        logger.warning('govori-bot {} failed: {}', method, _mask(exc))
        return None


def send_message(text: str, keyboard: list | None = None) -> dict | None:
    """Обычный текст без разметки: имена сессий с «__» ломают Markdown."""
    _, chat_id = bot_credentials()
    if not chat_id:
        return None
    payload: dict = {'chat_id': chat_id, 'text': text[:4000], 'disable_web_page_preview': True}
    if keyboard:
        payload['reply_markup'] = {'inline_keyboard': keyboard}
    return api('sendMessage', payload)


# ── Выбор проекта ─────────────────────────────────────────────────────────

def _jev_rules() -> str:
    return (
        'В каком проекте нужно разобрать эту голосовую заметку владельца?\n'
        'Заметка про продукт, код или сервис из списка — его id (Говори/диктовка/relay → govori; '
        'сам session-manager, сессии, спарки → session-manager; одежда SKVO — skvo2 для сайта, '
        'skvo-controller для операций, заказов и цен; Marquiz — marquiz или marquiz-reports для '
        'отчётов и бухгалтерии). Личное, семья, здоровье, быт, финансы владельца, неясно к чему '
        'относится — life.'
    )


def jev_rank(text: str, allowed: dict[str, dict], s: dict) -> tuple[list[tuple[str, float]], str]:
    """([(project_id, вероятность)] по убыванию, причина отказа)."""
    key = os.environ.get('TYPESAFE_API_KEY', '').strip()
    if not key:
        return [], 'no_key'
    # Длинные ряды цифр (ИИН, паспорт, карта) во внешний классификатор не уходят.
    if re.search(r'\d(?:[ -]?\d){8,}', text):
        return [], 'digits'
    body = {
        'model': s['jev_model'],
        'state': {'note': text[:4000]},
        'questions': {'project': {
            'type': 'choice', 'instructions': _jev_rules(),
            'criteria': {pid: f"{p.get('name') or pid} ({p.get('path') or ''})" for pid, p in allowed.items()},
        }},
    }
    try:
        r = httpx.post(JEV_URL, json=body, headers={'Authorization': f'Bearer {key}'}, timeout=8.0)
        r.raise_for_status()
        probs = r.json()['answers']['project']['probabilities']
        ranked = sorted(((pid, float(p)) for pid, p in probs.items() if pid in allowed), key=lambda x: -x[1])
        return ranked, '' if ranked else 'empty'
    except Exception as exc:
        logger.warning('note-routing jev failed: {}', _mask(exc))
        return [], 'error'


def rank_projects(text: str, meta: dict, projects: list[dict], s: dict) -> dict:
    """{ranked: [[pid, p|None]], source, confident}."""
    deny = set(s['deny_projects'])
    allowed = {p['id']: p for p in projects if p['id'] not in deny}
    if allowed:
        ranked, why = jev_rank(text, allowed, s)
        if ranked:
            return {'ranked': [[pid, round(p, 4)] for pid, p in ranked], 'source': 'jev',
                    'confident': ranked[0][1] >= float(s['confirm_threshold'])}
    else:
        why = 'no_projects'
    # Без вероятностей уверенности нет: первым идёт выбор Haiku, дальше решает владелец.
    pid, source = nr.pick_project(text, meta, projects, s)
    ids = [pid] + [x for x in [s['fallback_project'], *allowed] if x != pid]
    ids = list(dict.fromkeys(ids))
    return {'ranked': [[x, None] for x in ids], 'source': f'{source};jev:{why}', 'confident': False}


# ── Ожидающие заметки ─────────────────────────────────────────────────────

def _pending_path():
    return nr.JOURNAL.with_name('note-pending.json')


def _load_pending() -> dict:
    try:
        data = json.loads(_pending_path().read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning('note-pending read failed: {}', exc)
        return {}


def _save_pending(data: dict) -> None:
    path = _pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    keep = dict(sorted(data.items(), key=lambda kv: kv[1].get('created', ''))[-PENDING_KEEP:])
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(keep, ensure_ascii=False), encoding='utf-8')
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _label(pid: str, p: float | None) -> str:
    return pid if p is None else f'{pid} {round(p * 100)}%'


def keyboard(key: str, ranked: list, page: int = 0) -> list:
    """page 0 — три лучших; page 1 — следующие десять."""
    bottom = []
    if page == 0:
        rows = [[{'text': _label(pid, p), 'callback_data': f'gv:{key}:p:{i}'}]
                for i, (pid, p) in enumerate(ranked[:TOP_N])]
        if len(ranked) > TOP_N:
            bottom.append({'text': 'Другой…', 'callback_data': f'gv:{key}:more'})
    else:
        extra = [{'text': _label(pid, p), 'callback_data': f'gv:{key}:p:{i}'}
                 for i, (pid, p) in enumerate(ranked[TOP_N:TOP_N + MORE_N], start=TOP_N)]
        rows = [extra[i:i + 2] for i in range(0, len(extra), 2)]
        bottom.append({'text': '← Назад', 'callback_data': f'gv:{key}:back'})
    bottom.append({'text': 'Только сохранить', 'callback_data': f'gv:{key}:skip'})
    return [*rows, bottom]


def ask(text: str, meta: dict, ranking: dict, *, note_id: str | None, note_path: str | None,
        created: datetime.datetime | None = None) -> str | None:
    """Отправить кнопки. key при успехе, None — сообщение не ушло."""
    key = uuid.uuid4().hex[:10]
    created = created or datetime.datetime.now(datetime.timezone.utc)
    entry = {
        'status': 'waiting', 'created': created.isoformat(timespec='seconds'), 'text': text,
        'meta': {k: meta.get(k) for k in ('title', 'type', 'summary', 'contexts')},
        'note_id': note_id, 'note_path': note_path, 'ranked': ranking['ranked'],
    }
    summary = str(meta.get('summary') or meta.get('title') or 'заметка')
    # Запись раньше отправки: нажатие может прийти до возврата sendMessage.
    with _pending_lock:
        data = _load_pending()
        data[key] = entry
        _save_pending(data)
    sent = send_message(f'🎙 Сохранено: {summary}\n\n❓ В каком проекте разобрать?',
                        keyboard(key, ranking['ranked']))
    if sent is None:
        with _pending_lock:
            data = _load_pending()
            data.pop(key, None)
            _save_pending(data)
        return None
    return key


def _set_status(key: str, status: str, **extra) -> None:
    with _pending_lock:
        data = _load_pending()
        if key in data:
            data[key].update(status=status, **extra)
            _save_pending(data)


def _claim(key: str) -> tuple[dict | None, str]:
    """Забрать ожидающую заметку под обработку: второе нажатие её уже не получит."""
    with _pending_lock:
        data = _load_pending()
        entry = data.get(key)
        if not entry:
            return None, 'Заметка не найдена'
        if entry['status'] != 'waiting':
            return None, 'Уже обработана'
        entry['status'] = 'busy'
        _save_pending(data)
        return dict(entry), ''


def _age_sec(entry: dict) -> int | None:
    try:
        created = datetime.datetime.fromisoformat(entry['created'])
        return int((datetime.datetime.now(datetime.timezone.utc) - created).total_seconds())
    except Exception:
        return None


def _show(where: dict, head: str, line: str, kb: list | None = None) -> bool:
    """Переписать сообщение с кнопками. Пустой kb убирает кнопки."""
    return api('editMessageText', {**where, 'text': f'{head}\n\n{line}', 'disable_web_page_preview': True,
                                   'reply_markup': {'inline_keyboard': kb or []}}) is not None


def _show_result(where: dict, head: str, line: str, kb: list | None = None) -> None:
    """Итог обязан дойти: сообщение не переписалось — приходит новым."""
    if not _show(where, head, line, kb):
        send_message(f'{head}\n\n{line}', kb)


def _run_bg(fn) -> None:
    # Запуск сессии идёт вне поллера: следующие нажатия получают ответ сразу.
    threading.Thread(target=fn, name='govori-spawn', daemon=True).start()


def _spawn_with_progress(where: dict, head: str, project: str, spawn) -> tuple[str | None, str | None]:
    done = threading.Event()
    step = PROGRESS_SEC

    def tick() -> None:
        n = 0
        while not done.wait(step):
            n += 1
            _show(where, head, f'⏳ Запускаю сессию в {project}… {round(n * step)} с')

    ticker = threading.Thread(target=tick, daemon=True)
    ticker.start()
    try:
        return spawn()
    except Exception as exc:
        logger.exception('govori-bot spawn failed: {}', _mask(exc))
        return None, _mask(exc)
    finally:
        done.set()
        # Иначе запоздавший «⏳» перетрёт итог.
        ticker.join()


def _start_session(key: str, entry: dict, rank: int, project: str, log: dict, where: dict, head: str) -> None:
    def spawn() -> tuple[str | None, str | None]:
        s = nr.settings()
        try:
            created = datetime.datetime.fromisoformat(entry['created'])
        except ValueError:
            created = None
        return nr.spawn_session(
            s['sm_url'], project, nr.build_prompt(entry['text'], entry['meta'], entry.get('note_path'), created),
            nr._session_name(entry['meta']), s)

    sid, err = _spawn_with_progress(where, head, project, spawn)
    if not sid:
        _set_status(key, 'waiting')
        nr.journal({**log, 'decision': 'spawn_failed', 'project': project, 'rank': rank, 'error': err})
        _show_result(where, head, f'✗ Сессию в {project} поднять не удалось. Нажми ещё раз позже.',
                     keyboard(key, entry['ranked']))
        return
    _set_status(key, 'done', sid=sid, project=project)
    nr.journal({**log, 'decision': 'spawned', 'project': project, 'rank': rank, 'sid': sid})
    url = nr.session_url(sid)
    _show_result(where, head, f'✓ {project}: сессия {sid}' + (f'\n{url}' if url else ''))


def handle_callback(cq: dict) -> None:
    """Нажатие кнопки. Чужие чаты игнорируются."""
    _, chat_id = bot_credentials()
    msg = cq.get('message') or {}
    parts = str(cq.get('data') or '').split(':')
    if str((cq.get('from') or {}).get('id')) != chat_id or len(parts) < 3 or parts[0] != 'gv':
        return
    key, action = parts[1], parts[2]
    where = {'chat_id': chat_id, 'message_id': msg.get('message_id')}

    def answer(text: str = '') -> None:
        api('answerCallbackQuery', {'callback_query_id': cq.get('id'), 'text': text})

    head = str(msg.get('text') or '').split('\n\n')[0]

    if action in ('more', 'back'):
        with _pending_lock:
            entry = _load_pending().get(key)
        if not entry or entry['status'] != 'waiting':
            return answer('Уже обработана')
        answer()
        api('editMessageReplyMarkup', {**where, 'reply_markup': {
            'inline_keyboard': keyboard(key, entry['ranked'], 1 if action == 'more' else 0)}})
        return

    entry, why = _claim(key)
    if entry is None:
        return answer(why)
    log = {'event': 'choice', 'note_id': entry.get('note_id'), 'suggested': entry['ranked'][0][0],
           'suggested_p': entry['ranked'][0][1], 'wait_sec': _age_sec(entry)}
    if action == 'skip':
        _set_status(key, 'skipped')
        nr.journal({**log, 'decision': 'save_only'})
        answer('Сохранено без сессии')
        _show_result(where, head, '✓ Без сессии: заметка сохранена.')
        return
    try:
        rank = int(parts[3])
        project = entry['ranked'][rank][0]
    except (IndexError, ValueError):
        _set_status(key, 'waiting')
        return answer('Не понял кнопку')

    # Отклик до запуска: всплывашка и сообщение без кнопок с «⏳».
    answer(f'Принял: {project}')
    _show(where, head, f'⏳ Запускаю сессию в {project}…')
    _set_status(key, 'busy', message_id=where['message_id'], head=head)
    _run_bg(lambda: _start_session(key, entry, rank, project, log, where, head))


# ── Поллер ────────────────────────────────────────────────────────────────

def _restore_interrupted(stuck: dict) -> None:
    """Вернуть кнопки сообщениям, застывшим на «⏳» из-за рестарта."""
    _, chat_id = bot_credentials()
    for key, e in stuck.items():
        if e.get('message_id'):
            _show_result({'chat_id': chat_id, 'message_id': e['message_id']}, e.get('head') or '🎙 Заметка',
                         '✗ Запуск прервал перезапуск сервера. Проверь session-manager; '
                         'сессии нет — выбери проект ещё раз.', keyboard(key, e['ranked']))


def _poll_loop(stuck: dict | None = None) -> None:
    _restore_interrupted(stuck or {})
    offset = None
    while not _stop.is_set():
        payload: dict = {'timeout': 50, 'allowed_updates': ['callback_query']}
        if offset is not None:
            payload['offset'] = offset
        res = api('getUpdates', payload, timeout=70.0)
        if res is None:
            _stop.wait(10)
            continue
        for upd in res.get('items') or []:
            offset = upd['update_id'] + 1
            if upd.get('callback_query'):
                try:
                    handle_callback(upd['callback_query'])
                except Exception as exc:
                    logger.exception('govori-bot callback failed: {}', _mask(exc))


def start_poller() -> bool:
    global _poller
    if not enabled(nr.settings()) or (_poller and _poller.is_alive()):
        return False
    # Заметки, застрявшие в busy после рестарта посреди спавна, снова доступны.
    with _pending_lock:
        data = _load_pending()
        stuck = {k: e for k, e in data.items() if e.get('status') == 'busy'}
        if stuck:
            for e in stuck.values():
                e['status'] = 'waiting'
            _save_pending(data)
    _stop.clear()
    _poller = threading.Thread(target=_poll_loop, args=(stuck,), name='govori-bot', daemon=True)
    _poller.start()
    logger.info('govori-bot poller started')
    return True


def stop_poller() -> None:
    _stop.set()
