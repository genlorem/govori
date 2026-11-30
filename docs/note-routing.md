# Голосовая заметка → сохранение → сессия в проекте SM

## Проблема (замер 30.11.2026)

- Шорткат iPhone шлёт запись на `/note?stage=classify` дважды и не шлёт `stage=execute`.
  Последний execute в логе relay — 29.07.2026 14:35 UTC. После него 42 classify и 0 execute.
- Сохраняла заметку только execute, поэтому с 29.07 relay не сохранил ни одной.
- 11 из 15 «заметок» за период оказались галлюцинациями Whisper на тишине
  («Субтитры сделал DimaTorzok»). Точный словарь их пропускал.

## Механика

1. `stage=classify` сам сохраняет запись с intent `note` и `do` (кроме голосового `session_ask`).
   Сохранение идёт через `save_or_merge_note(text, dur, meta=…)` с готовой классификацией, без второго вызова Haiku.
2. Повтор от шортката с теми же байтами в течение 10 мин отдаёт прошлую классификацию.
   Второго Whisper, Haiku, сохранения и сессии нет. Дедуп по тексту — через журнал, окно `dedup_window_sec`.
3. `execute` (если придёт) заметку повторно не сохраняет.
4. В фоне `note_routing.route_note` решает судьбу заметки:
   - тип `idea/todo/commitment/decision/question` и длина ≥ `min_chars` → поднимает сессию;
   - всё остальное только сохраняется (`save_only`).

   Проект выбирает Haiku из `GET /api/projects` session-manager. Командные репо (`deny_projects`) и неизвестный id → `life`.
   Сессия поднимается через `POST /api/session/spawn` (gena-vps по tailnet) с промптом «разбери заметку».
   Писать код без «да» владельца промпт запрещает.

## Шорткат iPhone

Старый шорткат «STT note» (правка 25.09) состоит из шагов: запись → POST classify → условие → POST classify ещё раз → показ.
Второй POST — копия первого, хотя должен был быть execute. Условие сравнивает весь JSON с «1», поэтому меню выбора типа не появляется.

Новый шорткат «Govori Заметка»: запись → «Сохранить файл» (iCloud Drive → «Быстрые команды» → `Govori.m4a`, следующие с номером) → `POST /note?stage=auto&async=1&text=1&token=…` → показ ответа.
С `async=1` сервер за ~0,1 с проверяет пустую запись, тишину и повтор и отвечает «⏳ Принято».
Остальное выполняется в фоне. Итог (сохранено / ответ / сессия со ссылкой в SM) приходит через `notify_cmd` (`~/bin/tg-notify`, соблюдает комендантский час).
Замер 30.11: ответ шорткату 0,06 с вместо 4,2 с; запись 57 с → уведомление с сессией через 15,7 с.
Сервер сам классифицирует запись. Заметку или команду он сохраняет, на вопрос отвечает из Brain.
Шорткат показывает ответ через Show Result. Отправка сообщения в сессию (session_ask) остаётся только в двухшаговом потоке.

Сборка (на Mac, нужен `shortcuts sign`):
`GOVORI_TOKEN=… python3 extras/build_shortcut.py --only note-auto --url https://govori.io --token-env GOVORI_TOKEN`

## Флаги (`~/.config/govori/config.yaml` на de-vps)

```yaml
note_routing:
  enabled: true                       # false — только сохранение
  sm_url: http://100.120.28.96:3007   # gena-vps в tailnet
  max_spawns_per_hour: 4
```

Аварийное выключение без правки файла: `GOVORI_NOTE_ROUTING=off` в `~/.config/govori/env` → `systemctl --user restart govori-relay`.
Остальные ключи и умолчания — `govori/note_routing.py: DEFAULTS`.

## Телеметрия и гварды

Журнал `~/govori-notes/index/note-routing.jsonl` на de-vps, одна строка на событие:

| event | поля |
|---|---|
| `saved` | note_id, path, text_sha, audio_sha, chars, dur, type, intent, source (`classify` / `recovered`) |
| `duplicate` | note_id, text_sha, audio_sha — повтор не сохранён |
| `save_failed` | text_sha, dur, text — текст для ручного восстановления |
| `route` | note_id, decision (`spawned` / `save_only` / `rate_limited` / `spawn_failed` / `error`), project, project_source, sid, reason, latency_ms |

Гварды: потолок спавнов в час по журналу, дедуп по аудио и тексту, флаг `enabled`, deny-list командных репо.

Ревизия 14.12.2026. Срез: `jq -c 'select(.event=="route")' note-routing.jsonl`.
Числа для ревизии:

- доля `spawned` среди `route`;
- сколько поднятых сессий владелец открыл и сколько архивировал без ответа (по sid в SM);
- `spawn_failed` = 0;
- `duplicate` > 0 (повтор шортката ловится).

Если владелец не открывает больше половины сессий, поднять `min_chars` или сузить `spawn_types`.

## Восстановление из лога

```bash
cd ~/Projects/govori && set -a && . ~/.config/govori/env && set +a
.venv/bin/python -m govori.note_recovery --log ~/.config/govori/relay.2026-09-08_10-04-57_354198.log \
  --log ~/.config/govori/relay.log            # список
... --apply                                   # сохранить (идемпотентно по text_sha)
```

Восстановленные заметки получают `source: voice-recovered`. Сессий по ним не поднимается.

## Откат

- Маршрутизация: `note_routing.enabled: false` или `GOVORI_NOTE_ROUTING=off`, затем рестарт relay.
- Код: `git revert <коммит>` на de-vps → `systemctl --user restart govori-relay`. Шорткат менять не нужно.
