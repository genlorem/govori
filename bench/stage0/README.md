# Этап 0 «живой диктовки»: офлайн-прогон поиска Brain по кускам речи

Отчёт: `docs/design/stage0-report.md`. Скрипты работают в рабочей папке вне репо
(тексты диктовок личные, в git не кладутся).

1. `parse.py` — диктовки `/dict` из `~/.config/govori/relay*.log` (gena-vps) → `all_dict.json`.
   Заметки `/note` с de-vps собирались так же по строкам `stage=classify` (см. отчёт).
2. Выборка → `sample.json` (`did, group, ts, dur, text`).
3. `run.py` — нарезка `govori.live.chunk_text` (A: 25–40 слов; B: + правило 15 с) и
   `brain_search` brief top-3 в трёх конфигурациях: `default` (реранк), `rr_off`, `asof` (`until` = день до диктовки) → `runs.jsonl`.
4. `build_judge.py` → пачки `judge_in_*.jsonl` для слепого судьи по `criterion.md`; метки → `judge_out_*.json`.
5. `analyze.py` → `metrics.json` и сводка.

`brain_client.py` — минимальный клиент HTTP MCP Brain (`localhost:8787/mcp`), только чтение.

Прогон 2 (исправленный нарезчик, контроль «вся диктовка», только `until` = день до диктовки):
`run2.py` → `runs2.jsonl`; `build_judge2.py` → `judge2_in_*.jsonl` по `criterion2.md` (пары «диктовка — узел»);
метки → `judge2_out_*.json`; `analyze2.py` → `metrics2.json`.
