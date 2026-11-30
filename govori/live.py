"""Живая диктовка: нарезка речи на смысловые куски.

Правила (docs/design/streaming-operator.html, «Поток», шаг 3):
- кусок закрывается по паузе ≥ 0,7 с, концу предложения или раз в 15 с;
- поправка («вернее», «нет, не так», «точнее») помечает предыдущий кусок
  как заменённый — итог строится по последней версии.

На готовом тексте (офлайн-прогон этапа 0, пауз нет) кусок закрывается
на конце предложения, когда набрано ≥ min_words слов, и принудительно
на max_words словах или max_sec секундах оценочного времени.

Модуль без зависимостей от macOS и сети: его гоняет и relay, и бенч.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, List, Optional

PAUSE_SEC = 0.7
MAX_SEC = 15.0
MIN_WORDS = 25
MAX_WORDS = 40

# Маркер поправки — фраза, с которой начинается замена сказанного.
_CORRECTION_PHRASES = (
    ('вернее',), ('точнее',), ('поправка',), ('нет', 'не', 'так'),
)
_CORRECTION_RE = re.compile(r'^(?:вернее|точнее|поправка|нет,?\s+не\s+так)\b', re.IGNORECASE)
_SENTENCE_END_RE = re.compile(r'[.!?…]["»)]*$')


@dataclass
class Word:
    text: str
    start: Optional[float] = None  # секунды от начала записи
    end: Optional[float] = None


@dataclass
class Chunk:
    index: int
    text: str
    start: Optional[float] = None
    end: Optional[float] = None
    reason: str = ''              # sentence | max_words | max_sec | pause | correction | final
    is_correction: bool = False   # кусок начинается с поправки
    replaced: bool = False        # следующий кусок — поправка этого

    @property
    def words(self) -> int:
        return len(self.text.split())


@dataclass
class Chunker:
    """Потоковый нарезчик: feed(word) → закрытые куски, flush() — хвост."""
    min_words: int = MIN_WORDS
    max_words: int = MAX_WORDS
    max_sec: float = MAX_SEC
    pause_sec: float = PAUSE_SEC
    chunks: List[Chunk] = field(default_factory=list)
    _buf: List[Word] = field(default_factory=list)

    def _close(self, reason: str) -> Optional[Chunk]:
        if not self._buf:
            return None
        text = ' '.join(w.text for w in self._buf).strip()
        corr = bool(_CORRECTION_RE.match(text))
        ch = Chunk(index=len(self.chunks), text=text,
                   start=self._buf[0].start, end=self._buf[-1].end,
                   reason=reason, is_correction=corr)
        if corr and self.chunks:
            self.chunks[-1].replaced = True
        self.chunks.append(ch)
        self._buf = []
        return ch

    def _correction_split(self) -> Optional[Chunk]:
        """Хвост буфера — маркер поправки: сказанное до него закрывается
        отдельным куском, маркер открывает новый кусок."""
        tail = [w.text.lower().strip('.,!?…:;—-') for w in self._buf]
        for phrase in _CORRECTION_PHRASES:
            k = len(phrase)
            if len(tail) > k and tuple(tail[-k:]) == phrase:
                marker = self._buf[-k:]
                self._buf = self._buf[:-k]
                c = self._close('correction')
                self._buf = marker
                return c
        return None

    def feed(self, word: Word) -> List[Chunk]:
        closed: List[Chunk] = []
        if self._buf:
            prev = self._buf[-1]
            if (prev.end is not None and word.start is not None
                    and word.start - prev.end >= self.pause_sec):
                closed.append(self._close('pause'))
        self._buf.append(word)
        c = self._correction_split()
        if c:
            closed.append(c)
        n = len(self._buf)
        dur = None
        if self._buf[0].start is not None and word.end is not None:
            dur = word.end - self._buf[0].start
        if _SENTENCE_END_RE.search(word.text) and n >= self.min_words:
            closed.append(self._close('sentence'))
        elif n >= self.max_words:
            closed.append(self._close('max_words'))
        elif dur is not None and dur >= self.max_sec:
            closed.append(self._close('max_sec'))
        return closed

    def flush(self) -> List[Chunk]:
        c = self._close('final')
        return [c] if c else []


def _attach_short_tail(chunks: List[Chunk], min_tail: int) -> List[Chunk]:
    """Хвост короче min_tail слов приклеивается к предыдущему куску
    (если тот не заменён поправкой): запрос из 3 слов в Brain — шум."""
    if len(chunks) < 2:
        return chunks
    last, prev = chunks[-1], chunks[-2]
    if last.words < min_tail and not last.is_correction and not prev.replaced:
        prev.text = f'{prev.text} {last.text}'
        prev.end = last.end
        chunks = chunks[:-1]
    return chunks


def chunk_text(text: str, duration_sec: Optional[float] = None, *,
               min_words: int = MIN_WORDS, max_words: int = MAX_WORDS,
               max_sec: float = MAX_SEC, min_tail: int = 8) -> List[Chunk]:
    """Нарезать готовый текст диктовки на куски.

    duration_sec — длина записи; если задана, время слов оценивается
    равномерно и работает правило «раз в max_sec».
    """
    tokens = (text or '').split()
    if not tokens:
        return []
    ch = Chunker(min_words=min_words, max_words=max_words, max_sec=max_sec)
    per = (duration_sec / len(tokens)) if duration_sec else None
    for i, tok in enumerate(tokens):
        w = Word(tok,
                 start=(i * per) if per else None,
                 end=((i + 1) * per) if per else None)
        ch.feed(w)
    ch.flush()
    chunks = _attach_short_tail(ch.chunks, min_tail)
    for i, c in enumerate(chunks):
        c.index = i
    return chunks


def chunk_words(words: Iterable[Word], **kw) -> List[Chunk]:
    """Нарезать поток слов с таймкодами (живой режим, паузы ≥ 0,7 с)."""
    ch = Chunker(**kw)
    for w in words:
        ch.feed(w)
    ch.flush()
    return ch.chunks


def final_text(chunks: List[Chunk]) -> str:
    """Итог по последней версии: заменённые поправкой куски выкидываются."""
    return ' '.join(c.text for c in chunks if not c.replaced)
