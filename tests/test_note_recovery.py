"""Восстановление заметок из relay.log (govori.note_recovery)."""
from __future__ import annotations

import datetime

from govori import note_recovery as nr

# Фрагмент реального relay.log: каждая строка loguru продублирована, шорткат
# шлёт одну запись дважды, длинная запись идёт кусками.
LOG = """\
2026-11-29 18:16:29.277 | DEBUG    | govori.server:_transcribe_correct_note_request:293 - /note received 3533547 bytes source=raw:audio/x-m4a
2026-11-29 18:16:29.812 | INFO     | govori.transcribe:_transcribe_chunked:402 - Long audio 270.2s → 11 chunks
2026-11-29 18:16:29.812 | INFO     | govori.transcribe:_transcribe_chunked:402 - Long audio 270.2s → 11 chunks
2026-11-29 18:16:30.814 | INFO     | govori.transcribe:transcribe_with_fallback:451 - → У меня появилась идея.
2026-11-29 18:16:30.814 | INFO     | govori.transcribe:transcribe_with_fallback:451 - → У меня появилась идея.
2026-11-29 18:16:30.817 | INFO     | govori.transcribe:transcribe_with_fallback:451 - → Стриминговый режим.
2026-11-29 18:16:30.817 | INFO     | govori.transcribe:transcribe_with_fallback:451 - → Стриминговый режим.
2026-11-29 18:16:36.615 | INFO     | govori.server:note_endpoint:736 - /note stage=classify size=3533547B dur=270.19s latency=9041ms -> intent=note target=indie_fabric action=None
2026-11-29 18:16:36.615 | INFO     | govori.server:note_endpoint:736 - /note stage=classify size=3533547B dur=270.19s latency=9041ms -> intent=note target=indie_fabric action=None
2026-11-29 18:16:37.000 | INFO     | govori.transcribe:transcribe_with_fallback:451 - → текст от /dict вне запроса /note
2026-11-29 18:16:39.061 | DEBUG    | govori.server:_transcribe_correct_note_request:293 - /note received 3533547 bytes source=raw:audio/x-m4a
2026-11-29 18:16:40.814 | INFO     | govori.transcribe:transcribe_with_fallback:451 - → У меня появилась идея.
2026-11-29 18:16:46.276 | INFO     | govori.server:note_endpoint:736 - /note stage=classify size=3533547B dur=270.19s latency=9178ms -> intent=note target=indie_fabric action=None
2026-07-30 07:14:25.636 | DEBUG    | govori.server:note_endpoint:859 - /note received 32044 bytes source=raw:application/octet-stream
2026-07-30 07:14:25.700 | INFO     | govori.transcribe:transcribe_with_fallback:451 - → тест
2026-07-30 07:14:25.743 | INFO     | govori.server:note_endpoint:727 - /note stage=classify size=32044B dur=1.00s latency=1ms -> intent=do target=session-manager action=session_ask
"""


def test_parse_collapses_duplicate_lines_and_joins_chunks():
    recs = nr.parse_log(LOG.splitlines(True))
    assert len(recs) == 3
    first = recs[0]
    assert first["text"] == "У меня появилась идея. Стриминговый режим."
    assert first["chunks"] == 11 and first["target"] == "indie_fabric" and first["action"] is None
    assert first["ts"] == "2026-11-29T18:16:36+00:00"
    assert recs[2]["action"] == "session_ask"


def test_select_drops_shortcut_repeat_tests_and_hallucinations():
    recs = sorted(nr.parse_log(LOG.splitlines(True)), key=lambda r: r["ts"])
    since = datetime.datetime(2026, 7, 29, tzinfo=datetime.timezone.utc)
    picked = nr.select(recs, since)
    assert [r["ts"] for r in picked] == ["2026-11-29T18:16:36+00:00"]
    assert nr.select(recs, since, is_junk=lambda t: "идея" in t) == []
