"""Голосовая заметка → CC-сессия в нужном проекте session-manager.

Relay (de-vps) сохраняет заметку, затем в фоне решает, нужна ли по ней работа:
идея / задача / решение длиннее MIN_CHARS — поднимает сессию в проекте SM
(gena-vps через tailnet) с самодостаточным промптом «разбери заметку». Факты и
короткие реплики только сохраняются.

Гварды: флаг enabled (config.yaml → note_routing.enabled, env
GOVORI_NOTE_ROUTING=off гасит сразу), потолок спавнов в час, дедуп по хэшу
аудио и нормализованного текста. Каждое решение — строка в JOURNAL (jsonl):
заметка → проект → sid; по нему же считаются потолок и дедуп.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from loguru import logger

from . import config as cfg

JOURNAL = Path.home() / 'govori-notes' / 'index' / 'note-routing.jsonl'
_journal_lock = threading.Lock()
# Сериализует «проверить потолок → спавнить → записать», чтобы две заметки
# подряд не проскочили потолок одновременно.
_spawn_lock = threading.Lock()

DEFAULTS: dict = {
    'enabled': False,
    'sm_url': 'http://localhost:3007',
    'max_spawns_per_hour': 4,
    'dedup_window_sec': 1800,
    'min_chars': 80,
    'spawn_types': ['idea', 'todo', 'commitment', 'decision', 'question'],
    'fallback_project': 'life',
    # Ссылка на сессию в уведомлении: <sm_public_url>/?sid=<sid>.
    'sm_public_url': '',
    # Команда уведомления владельцу (stage=auto&async=1): argv + текст последним
    # аргументом, например ~/bin/tg-notify. Пусто — без уведомлений.
    'notify_cmd': '',
    # Выбор проекта с вероятностями и кнопки в боте Говори (note_confirm.py).
    # Работает при confirm_enabled и GOVORI_BOT_TOKEN + GOVORI_BOT_CHAT_ID в env.
    'confirm_enabled': False,
    'confirm_threshold': 0.7,
    'jev_model': 'jev-1.13.0',
    'model': 'sonnet',
    'effort': 'medium',
    # Командные репо (Travelmart, Persona) и служебные проекты: туда заметка
    # сессию не поднимает — уходит в fallback_project.
    'deny_projects': [
        'vipzal', 'vipzal-admin', 'vipzal-admin-prices', 'vipzal-order-widget', 'vipzal-chat',
        'vipzal-katalon-tests', 'alfa-vip-zal-ru', 'rdb-vipzal', 'sirena-terminal-site',
        'ms-persona-aero-client', 'specs', 'ai-infra', 'chat', 'chat-bench', 'tm-ai-agent',
        'tm-presentation', 'pobeda-partner-site', 'sm-errors', 'test-spawn-tail',
        'gemini-config', 'gemini-proxy', 'persona',
    ],
}

_ALMATY = datetime.timezone(datetime.timedelta(hours=5))


def settings() -> dict:
    raw = getattr(cfg.CONFIG, 'note_routing', None) or {}
    s = {**DEFAULTS, **(raw if isinstance(raw, dict) else {})}
    if os.environ.get('GOVORI_NOTE_ROUTING', '').strip().lower() in ('off', '0', 'false', 'no'):
        s['enabled'] = False
    return s


# ── Хэши и журнал ─────────────────────────────────────────────────────────

def text_sha(text: str) -> str:
    norm = re.sub(r'\s+', ' ', (text or '').strip().lower())
    return hashlib.sha256(norm.encode('utf-8')).hexdigest()[:16]


def audio_sha(data: bytes) -> str:
    return hashlib.sha256(data or b'').hexdigest()[:16]


def journal(entry: dict) -> None:
    """Строка в журнал решений. Никогда не бросает."""
    try:
        rec = {'ts': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'), **entry}
        JOURNAL.parent.mkdir(parents=True, exist_ok=True)
        with _journal_lock, JOURNAL.open('a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception as exc:
        logger.info(f'note-routing journal write failed: {exc}')


def _journal_tail(limit: int = 500) -> list[dict]:
    try:
        lines = JOURNAL.read_text(encoding='utf-8').splitlines()[-limit:]
    except FileNotFoundError:
        return []
    except Exception as exc:
        logger.info(f'note-routing journal read failed: {exc}')
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _age_sec(rec: dict, now: datetime.datetime) -> float:
    try:
        return (now - datetime.datetime.fromisoformat(rec['ts'])).total_seconds()
    except Exception:
        return float('inf')


def find_duplicate(t_sha: str | None, a_sha: str | None, window_sec: float | None = None) -> dict | None:
    """Недавняя сохранённая заметка с тем же текстом или аудио, иначе None."""
    window = settings()['dedup_window_sec'] if window_sec is None else window_sec
    now = datetime.datetime.now(datetime.timezone.utc)
    for rec in reversed(_journal_tail()):
        if rec.get('event') != 'saved':
            continue
        if _age_sec(rec, now) > window:
            break
        if (t_sha and rec.get('text_sha') == t_sha) or (a_sha and rec.get('audio_sha') == a_sha):
            return rec
    return None


def spawns_last_hour() -> int:
    now = datetime.datetime.now(datetime.timezone.utc)
    return sum(1 for r in _journal_tail()
               if r.get('event') == 'route' and r.get('decision') == 'spawned' and _age_sec(r, now) <= 3600)


def notify(text: str, *, fallback_text: str | None = None) -> bool:
    """Уведомление владельцу (итог фоновой обработки). Никогда не бросает.

    Первым идёт бот Говори; если он не принял сообщение — notify_cmd
    (с fallback_text, когда ему нужен текст без Markdown-символов).
    """
    from . import note_confirm  # noqa: PLC0415

    if text and note_confirm.enabled(settings()):
        if note_confirm.send_message(text.replace('`', '')) is not None:
            journal({'event': 'notify', 'ok': True, 'len': len(text), 'via': 'bot'})
            return True
    cmd = str(settings().get('notify_cmd') or '').strip()
    if not cmd or not text:
        return False
    text = fallback_text or text
    argv = [os.path.expanduser(x) for x in cmd.split()]
    try:
        r = subprocess.run([*argv, text], timeout=20, capture_output=True, text=True)
        ok = r.returncode == 0
        if not ok:
            logger.warning(f'notify rc={r.returncode}: {r.stderr[:200]}')
    except Exception as exc:
        logger.warning(f'notify failed: {exc}')
        ok = False
    journal({'event': 'notify', 'ok': ok, 'len': len(text)})
    return ok


# ── Решение и маршрут ─────────────────────────────────────────────────────

def should_spawn(text: str, meta: dict, s: dict | None = None) -> tuple[bool, str]:
    s = s or settings()
    if not s['enabled']:
        return False, 'disabled'
    note_type = (meta or {}).get('type')
    if note_type not in set(s['spawn_types']):
        return False, f'type:{note_type}'
    # Явная команда (intent=do, уверенный классификатор) длиной не отсекается:
    # «Запусти сессию, чтобы скачать…» 05.12.2026 — 76 символов ушли в save_only.
    explicit_cmd = (meta or {}).get('intent') == 'do' and (meta or {}).get('confidence') == 'high'
    if not explicit_cmd and len((text or '').strip()) < int(s['min_chars']):
        return False, 'short'
    return True, 'ok'


def list_projects(sm_url: str, timeout: float = 5.0) -> list[dict]:
    try:
        r = httpx.get(f'{sm_url}/api/projects', timeout=timeout)
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict):
            data = data.get('projects', [])
        return [p for p in data if isinstance(p, dict) and p.get('id')]
    except Exception as exc:
        logger.warning(f'note-routing list_projects failed: {exc}')
        return []


def _strip_json(raw: str) -> str:
    raw = (raw or '').strip()
    if raw.startswith('```'):
        raw = re.sub(r'^```(?:json)?\s*', '', raw)
        raw = re.sub(r'\s*```\s*$', '', raw)
    return raw


def _llm_client():
    from . import notes  # noqa: PLC0415 — ленивый импорт, как в intents

    return notes._get_anthropic_client()


def pick_project(text: str, meta: dict, projects: list[dict], s: dict | None = None) -> tuple[str, str]:
    """(project_id, source): source = llm | fallback:<причина>."""
    s = s or settings()
    fallback = s['fallback_project']
    deny = set(s['deny_projects'])
    allowed = {p['id']: p for p in projects if p['id'] not in deny}
    if not allowed:
        return fallback, 'fallback:no_projects'
    client = _llm_client()
    if client is None or not cfg.NOTES_CFG:
        return fallback, 'fallback:no_llm'
    listing = '\n'.join(f"- {pid} — {p.get('name') or pid} ({p.get('path') or ''})" for pid, p in allowed.items())
    system = f"""Ты выбираешь проект session-manager, в котором нужно разобрать голосовую заметку владельца.

Проекты (id — название (путь)):
{listing}

Правила:
- Заметка про продукт/код/сервис из списка — его id (Говори/диктовка/relay → govori; сам session-manager, сессии, спарки → session-manager; одежда SKVO — skvo2 для сайта, skvo-controller для операций/заказов/цен; Marquiz — marquiz или marquiz-reports для отчётов/бухгалтерии).
- Личное, семья, здоровье, быт, финансы владельца, неясно к чему относится — life.
- Только id из списка. Верни STRICT JSON: {{"project": "<id>", "why": "<до 80 символов>"}}"""
    try:
        resp = client.messages.create(
            model=cfg.NOTES_CFG['classifier_model'],
            max_tokens=120,
            temperature=0,
            system=system,
            messages=[{'role': 'user', 'content': json.dumps(
                {'text': text[:4000], 'contexts': meta.get('contexts'), 'title': meta.get('title')},
                ensure_ascii=False)}],
        )
        data = json.loads(_strip_json(resp.content[0].text))
        pid = data.get('project') if isinstance(data, dict) else None
        if pid in allowed:
            return pid, 'llm'
        return fallback, f'fallback:llm_unknown:{pid}'
    except Exception as exc:
        logger.info(f'note-routing pick_project failed: {exc}')
        return fallback, 'fallback:llm_error'


def build_prompt(text: str, meta: dict, note_path: str | None, created: datetime.datetime | None = None) -> str:
    when = (created or datetime.datetime.now(datetime.timezone.utc)).astimezone(_ALMATY).strftime('%d.%m.%Y %H:%M')
    kind = meta.get('type') or 'note'
    where = f'\nСохранена на de-vps: `{note_path}`.' if note_path else ''
    return (
        f'Разбери голосовую заметку владельца (Говори, iPhone, {when} по Алма-Ате, тип: {kind}).{where}\n'
        'Текст — расшифровка речи, возможны ошибки распознавания.\n\n'
        f'<<<ЗАМЕТКА\n{text.strip()}\nЗАМЕТКА>>>\n\n'
        'Что сделать:\n'
        '1. Brain-recall по смыслу заметки; изучи текущее состояние проекта (код, доки, открытые задачи).\n'
        '2. Сформулируй, что владелец хочет, в 2–3 строки; найди, что из этого уже есть или уже решалось.\n'
        '3. Разбери идею/задачу: варианты, риски, объём, первый шаг. Рекомендация в формате «проблема · до · после».\n'
        '4. Итог — короткий отчёт в этой сессии; вопросы владельцу — блоком ❓.\n'
        'Код не писать и ничего не менять в репо и внешних системах без «да» владельца.'
    )


def spawn_session(sm_url: str, project_id: str, prompt: str, session_name: str, s: dict | None = None,
                  timeout: float = 60.0) -> tuple[str | None, str | None]:
    """(sid, error)."""
    s = s or settings()
    body = {'projectId': project_id, 'prompt': prompt, 'sessionName': session_name,
            'model': s['model'], 'effort': s['effort']}
    try:
        r = httpx.post(f'{sm_url}/api/session/spawn', json=body, timeout=timeout)
        data = r.json() if r.content else {}
        if r.status_code >= 400 or not data.get('ok', False):
            return None, f"http {r.status_code}: {str(data.get('error') or data)[:200]}"
        return data.get('sessionId'), None
    except Exception as exc:
        return None, str(exc)[:200]


def _session_name(meta: dict) -> str:
    slug = re.sub(r'[^a-z0-9-]+', '-', str(meta.get('title') or 'note').lower()).strip('-')[:32] or 'note'
    return f'golos-{slug}'


def session_url(sid: str) -> str:
    base = str(settings().get('sm_public_url') or '').rstrip('/')
    # «_» → %5F: в Telegram Markdown «__» в имени сессии ломает разбор сообщения.
    return f"{base}/?sid={quote(sid).replace('_', '%5F')}" if base else ''


def route_note(text: str, meta: dict, *, note_id: str | None = None, note_path: str | None = None,
               t_sha: str | None = None, created: datetime.datetime | None = None, on_plan=None) -> dict:
    """Решить и (если надо) поднять сессию. Никогда не бросает; итог — в журнал."""
    t0 = time.monotonic()
    s = settings()
    rec: dict = {'event': 'route', 'note_id': note_id, 'text_sha': t_sha or text_sha(text),
                 'chars': len(text or ''), 'type': meta.get('type'), 'intent': meta.get('intent'),
                 'target': meta.get('target'), 'contexts': meta.get('contexts')}
    planned = False

    def publish(plan):
        nonlocal planned
        if planned:
            return
        planned = True
        if on_plan:
            try:
                on_plan(dict(plan))
            except Exception as exc:
                logger.warning('note-routing plan callback failed: {}', exc)
    try:
        ok, reason = should_spawn(text, meta, s)
        if not ok:
            rec.update(decision='save_only', reason=reason)
            return rec
        with _spawn_lock:
            used = spawns_last_hour()
            if used >= int(s['max_spawns_per_hour']):
                rec.update(decision='rate_limited', reason=f'{used}/h')
                return rec
            projects = list_projects(s['sm_url'])
            from . import note_confirm  # noqa: PLC0415

            if note_confirm.enabled(s):
                ranking = note_confirm.rank_projects(text, meta, projects, s)
                project, probability = ranking['ranked'][0]
                source = ranking['source']
                rec.update(probability=probability, candidates=ranking['ranked'][:3])
                if not ranking['confident']:
                    key = note_confirm.ask(text, meta, ranking, note_id=note_id,
                                           note_path=note_path, created=created)
                    if key:
                        rec.update(decision='asked', ask_key=key, project_source=source, project=project)
                        return rec
                    # Кнопки не ушли — заметка не должна зависнуть: стартуем первый вариант.
                    rec['ask_failed'] = True
            else:
                project, source = pick_project(text, meta, projects, s)
            rec.update(project=project, project_source=source)
            publish({**rec, 'decision': 'spawning'})
            sid, err = spawn_session(s['sm_url'], project, build_prompt(text, meta, note_path, created),
                                     _session_name(meta), s)
            if sid:
                rec.update(decision='spawned', sid=sid)
                # Запись до выхода из замка: следующий спавн видит её в потолке.
                rec['latency_ms'] = int((time.monotonic() - t0) * 1000)
                journal(rec)
                rec['_journaled'] = True
            else:
                rec.update(decision='spawn_failed', error=err)
        return rec
    except Exception as exc:
        rec.update(decision='error', error=str(exc)[:200])
        return rec
    finally:
        publish(rec)
        if not rec.pop('_journaled', False):
            rec['latency_ms'] = int((time.monotonic() - t0) * 1000)
            journal(rec)
        logger.info('note-routing {} -> {} {} {}', note_id, rec.get('decision'), rec.get('project'), rec.get('sid') or rec.get('reason') or rec.get('error') or '')
