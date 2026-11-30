"""Выбор проекта с вероятностями и кнопки в боте Говори (govori/note_confirm.py)."""
from __future__ import annotations

import json
import time
from unittest.mock import patch

import pytest

from govori import note_confirm as nc
from govori import note_routing as nr

TEXT = 'У меня появилась идея: апгрейднуть Говори, чтобы диктовка шла стримингом и агенты разбирали текст.'
META = {'type': 'idea', 'title': 'streaming', 'summary': 'Стриминг Говори'}
PROJECTS = [{'id': x} for x in ('life', 'govori', 'session-manager', 'infra', 'brain', 'vipzal')]
CHAT = '111'
LOW = (('govori', 0.5), ('session-manager', 0.3), ('life', 0.1), ('infra', 0.06), ('brain', 0.04))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(nr, 'JOURNAL', tmp_path / 'note-routing.jsonl')
    monkeypatch.setenv('GOVORI_BOT_TOKEN', '1:test')
    monkeypatch.setenv('GOVORI_BOT_CHAT_ID', CHAT)
    s = {**nr.DEFAULTS, 'enabled': True, 'confirm_enabled': True, 'min_chars': 10}
    monkeypatch.setattr(nr, 'settings', lambda: s)
    monkeypatch.setattr(nr, 'list_projects', lambda url: PROJECTS)
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(nc, 'api', lambda method, payload, timeout=0: calls.append((method, payload)) or {})
    monkeypatch.setattr(nc, '_run_bg', lambda fn: fn())
    return {'s': s, 'calls': calls, 'journal': tmp_path / 'note-routing.jsonl'}


def _rank(*pairs):
    return patch.object(nc, 'jev_rank', return_value=(list(pairs), ''))


def _spawn(sid='govori__x'):
    return patch.object(nr, 'spawn_session', return_value=(sid, None))


def _press(data, user=CHAT):
    nc.handle_callback({'id': 'cq', 'from': {'id': int(user)}, 'data': data,
                        'message': {'message_id': 5, 'text': '🎙 Сохранено: x\n\n❓'}})


def test_confident_spawns_without_question(env):
    with _rank(('govori', 0.7), ('life', 0.3)), _spawn() as spawn:
        rec = nr.route_note(TEXT, META, note_id='n1')
    assert rec['decision'] == 'spawned' and rec['project'] == 'govori' and rec['probability'] == 0.7
    spawn.assert_called_once()
    assert env['calls'] == []


def test_low_confidence_asks_with_percentages_and_does_not_spawn(env):
    with _rank(*LOW), _spawn() as spawn:
        rec = nr.route_note(TEXT, META, note_id='n1')
    assert rec['decision'] == 'asked'
    spawn.assert_not_called()
    method, payload = env['calls'][0]
    labels = [b['text'] for row in payload['reply_markup']['inline_keyboard'] for b in row]
    assert method == 'sendMessage'
    assert labels == ['govori 50%', 'session-manager 30%', 'life 10%', 'Другой…', 'Только сохранить']


def test_press_spawns_chosen_project_once(env):
    with _rank(*LOW), _spawn('session-manager__x') as spawn:
        key = nr.route_note(TEXT, META, note_id='n1')['ask_key']
        _press(f'gv:{key}:p:1')
        _press(f'gv:{key}:p:0')
    spawn.assert_called_once()
    assert spawn.call_args.args[1] == 'session-manager'
    choice = [json.loads(x) for x in env['journal'].read_text().splitlines() if '"choice"' in x]
    assert len(choice) == 1 and choice[0]['rank'] == 1 and choice[0]['suggested'] == 'govori'


def test_foreign_user_is_ignored(env):
    with _rank(*LOW), _spawn() as spawn:
        key = nr.route_note(TEXT, META)['ask_key']
        _press(f'gv:{key}:p:0', user='222')
    spawn.assert_not_called()


def test_skip_saves_without_session_and_blocks_later_press(env):
    with _rank(*LOW), _spawn() as spawn:
        key = nr.route_note(TEXT, META)['ask_key']
        _press(f'gv:{key}:skip')
        _press(f'gv:{key}:p:0')
    spawn.assert_not_called()


def test_failed_spawn_keeps_buttons_usable(env):
    with _rank(*LOW):
        key = nr.route_note(TEXT, META)['ask_key']
        with patch.object(nr, 'spawn_session', return_value=(None, 'down')):
            _press(f'gv:{key}:p:0')
        with _spawn() as spawn:
            _press(f'gv:{key}:p:0')
    spawn.assert_called_once()


def test_more_page_offers_next_projects(env):
    with _rank(*LOW):
        key = nr.route_note(TEXT, META)['ask_key']
    _press(f'gv:{key}:more')
    kb = [p for m, p in env['calls'] if m == 'editMessageReplyMarkup'][0]['reply_markup']['inline_keyboard']
    assert [b['callback_data'] for b in kb[0]] == [f'gv:{key}:p:3', f'gv:{key}:p:4']


def test_without_jev_haiku_choice_is_asked(env):
    with patch.object(nc, 'jev_rank', return_value=([], 'error')), \
         patch.object(nr, 'pick_project', return_value=('infra', 'llm')), _spawn() as spawn:
        rec = nr.route_note(TEXT, META)
    assert rec['decision'] == 'asked' and rec['candidates'][0] == ['infra', None]
    spawn.assert_not_called()


def test_unsent_question_falls_back_to_spawn(env, monkeypatch):
    monkeypatch.setattr(nc, 'api', lambda *a, **k: None)
    with _rank(*LOW), _spawn() as spawn:
        rec = nr.route_note(TEXT, META)
    assert rec['decision'] == 'spawned' and rec['ask_failed'] is True
    spawn.assert_called_once()


def test_denied_projects_never_reach_jev_or_buttons(env):
    seen = {}
    with patch.object(nc, 'jev_rank', side_effect=lambda t, allowed, s: (seen.update(allowed) or [('life', 0.9)], '')):
        nc.rank_projects(TEXT, META, PROJECTS, env['s'])
    assert 'vipzal' not in seen and 'govori' in seen


def test_long_digit_runs_do_not_go_to_jev(env, monkeypatch):
    monkeypatch.setenv('TYPESAFE_API_KEY', 'k')
    with patch.object(nc.httpx, 'post') as post:
        assert nc.jev_rank('ИИН 900101 300123 запиши', {'life': {}}, env['s']) == ([], 'digits')
    post.assert_not_called()


def test_flag_off_keeps_old_route(env):
    env['s']['confirm_enabled'] = False
    with patch.object(nr, 'pick_project', return_value=('govori', 'llm')), _spawn():
        rec = nr.route_note(TEXT, META)
    assert rec['decision'] == 'spawned' and env['calls'] == []


def _edits(env):
    return [p for m, p in env['calls'] if m == 'editMessageText']


def test_press_shows_progress_without_buttons_before_spawn(env):
    with _rank(*LOW):
        key = nr.route_note(TEXT, META)['ask_key']
    env['calls'].clear()
    seen = []

    def spawn(*a, **k):
        seen.extend(env['calls'])
        return 'govori__x', None

    with patch.object(nr, 'spawn_session', side_effect=spawn):
        _press(f'gv:{key}:p:0')
    assert [m for m, _ in seen] == ['answerCallbackQuery', 'editMessageText']
    assert '⏳' in seen[1][1]['text'] and seen[1][1]['reply_markup'] == {'inline_keyboard': []}
    assert '✓ govori' in _edits(env)[-1]['text']


def test_slow_spawn_keeps_updating_and_result_is_last(env, monkeypatch):
    monkeypatch.setattr(nc, 'PROGRESS_SEC', 0.02)
    with _rank(*LOW):
        key = nr.route_note(TEXT, META)['ask_key']

    def slow(*a, **k):
        time.sleep(0.15)
        return 'govori__x', None

    with patch.object(nr, 'spawn_session', side_effect=slow):
        _press(f'gv:{key}:p:0')
    texts = [p['text'] for p in _edits(env)]
    assert sum('⏳' in t for t in texts) >= 3 and '✓' in texts[-1]


def test_spawn_exception_returns_buttons(env):
    with _rank(*LOW):
        key = nr.route_note(TEXT, META)['ask_key']
    with patch.object(nr, 'spawn_session', side_effect=RuntimeError('boom')):
        _press(f'gv:{key}:p:0')
    last = _edits(env)[-1]
    assert '✗' in last['text'] and last['reply_markup']['inline_keyboard']
    assert nc._load_pending()[key]['status'] == 'waiting'


def test_result_arrives_as_new_message_when_edit_fails(env, monkeypatch):
    with _rank(*LOW):
        key = nr.route_note(TEXT, META)['ask_key']
    calls = []
    monkeypatch.setattr(nc, 'api', lambda m, p, timeout=0: calls.append((m, p)) or (
        None if m == 'editMessageText' else {}))
    with _spawn():
        _press(f'gv:{key}:p:0')
    assert calls[-1][0] == 'sendMessage' and '✓' in calls[-1][1]['text']


def test_restart_during_spawn_returns_buttons(env):
    with _rank(*LOW):
        key = nr.route_note(TEXT, META)['ask_key']
    with patch.object(nc, '_run_bg'):
        _press(f'gv:{key}:p:0')
    env['calls'].clear()
    nc._restore_interrupted({key: nc._load_pending()[key]})
    last = _edits(env)[-1]
    assert last['message_id'] == 5 and last['reply_markup']['inline_keyboard']
