"""Человекочитаемая карточка результата голосовой заметки."""


def note_card(text: str, meta: dict) -> str:
    excerpt = ' '.join((text or '').split())
    if len(excerpt) > 140:
        excerpt = excerpt[:140].rsplit(' ', 1)[0] or excerpt[:140]
        excerpt += '…'
    quote = f'«{excerpt}»'
    summary = meta.get('summary') or meta.get('title') or 'Заметка'
    if meta.get('duplicate'):
        return f'🔁 Уже сохранено\n{summary}\n{quote}'
    if meta.get('action') == 'session_ask':
        message = ' '.join((meta.get('session_message') or excerpt).split())
        return f'⚡ Команда сессии не отправлена\n«{message}»'
    if meta.get('intent') == 'ask':
        return f'🔍 Вопрос — не сохранён\n{quote}'
    if not meta.get('saved_note_id'):
        return f'✗ Не сохранено\n{summary}\n{quote}'
    kinds = {'idea': '💡 Идея', 'todo': '☑️ Дело', 'commitment': '🤝 Обязательство',
             'decision': '⚖️ Решение', 'question': '❓ Вопрос', 'observation': '👁 Наблюдение'}
    urgency = {'high': '🔴 высокая', 'medium': '🟡 средняя', 'low': '⚪ низкая'}
    lines = []
    if not meta.get('classify_failed'):
        header = kinds.get(meta.get('type'), '📝 Прочее')
        if meta.get('urgency') in urgency:
            header += ' · ' + urgency[meta['urgency']]
        lines.append(header)
    lines.append(summary)
    route = meta.get('route') or {}
    decision = route.get('decision')
    project = route.get('project') or ''
    if meta.get('classify_failed'):
        line = '⚠ Классификатор недоступен, без сессии'
    elif decision == 'asked':
        probability = route.get('probability')
        percent = f' {round(probability * 100)} %' if probability is not None else ''
        line = f'📁 {project}{percent} — подтверди в боте Говори'
    elif decision in ('spawning', 'spawned'):
        line = f"📁 {project} → " + ('поднимаю сессию' if decision == 'spawning' else 'сессия поднята')
    else:
        line = {'save_only': '📁 только сохранено, без сессии',
                'rate_limited': '📁 без сессии: лимит в час',
                'spawn_failed': '📁 сессию поднять не удалось',
                'error': '📁 сессию поднять не удалось'}.get(decision, '📁 проект определяется')
    lines.append(line)
    contexts = meta.get('contexts') or []
    lines.append('✅ Сохранено' + (' · 🏷 ' + ', '.join(contexts) if contexts else ''))
    lines.append(quote)
    return '\n'.join(lines)
