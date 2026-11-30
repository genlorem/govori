"""Живая диктовка: нарезка речи на смысловые куски.

Правила (docs/design/streaming-operator.html, «Поток», шаг 3):
- кусок закрывается по паузе ≥ 0,7 с, концу предложения или раз в 15 с;
- поправка («вернее,», «нет, не так,», «точнее,») закрывает кусок перед собой
  и помечает предыдущий кусок флагом replaced. Флаг — подсказка: текст
  нарезчик не выбрасывает, поправку снимает модель при сборке итога.
  Маркер считается поправкой только как вводное слово — с запятой/двоеточием/
  тире после него («точнее по датам», «вернее всего», «нет не так ли» — нет).

На готовом тексте (офлайн-прогон этапа 0, пауз нет) кусок закрывается
на конце предложения, когда набрано ≥ min_words слов, и принудительно
на max_words словах или max_sec секундах оценочного времени. min_words (15)
меньше, чем умещается в 15 с речи (≈ 19 слов при 1,24 слова/с), иначе
правило конца предложения не срабатывает и куски режутся посреди фразы.
Хвост короче min_tail слов приклеивается к предыдущему куску в flush() —
одинаково в офлайн-нарезке и в живом потоке.

Модуль без зависимостей от macOS и сети: его гоняет и relay, и бенч.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, List, Optional

PAUSE_SEC = 0.7
MAX_SEC = 15.0
MIN_WORDS = 15
MAX_WORDS = 40
MIN_TAIL = 8

# Маркер поправки — вводная фраза, с которой начинается замена сказанного.
# Последнее слово маркера обязано нести знак вводного оборота (, : — –),
# иначе это обычное слово фразы («сделай точнее», «вернее всего»).
_CORRECTION_PHRASES = (
    ('вернее',), ('точнее',), ('поправка',), ('нет', 'не', 'так'),
)
_PAREN_MARK = (',', ':', '—', '–', '-')
_CORRECTION_RE = re.compile(
    r'^(?:вернее|точнее|поправка|нет,?\s+не\s+так)\s*[,:—–-]', re.IGNORECASE)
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
    replaced: bool = False        # подсказка: следующий кусок — поправка этого
    extended: bool = False        # кусок дополнен коротким хвостом в flush()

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
    min_tail: int = MIN_TAIL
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
        if not self._buf[-1].text.rstrip().endswith(_PAREN_MARK):
            return None
        tail = [w.text.lower().strip('.,!?…:;—–-') for w in self._buf]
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
        """Закрыть хвост. Хвост короче min_tail слов приклеивается к
        предыдущему куску (запрос из 3 слов в Brain — шум): возвращается
        этот предыдущий кусок с флагом extended, его ищут заново."""
        if not self._buf:
            return []
        text = ' '.join(w.text for w in self._buf).strip()
        prev = self.chunks[-1] if self.chunks else None
        if (prev is not None and len(text.split()) < self.min_tail
                and not _CORRECTION_RE.match(text) and not prev.replaced):
            prev.text = f'{prev.text} {text}'
            if self._buf[-1].end is not None:
                prev.end = self._buf[-1].end
            prev.extended = True
            self._buf = []
            return [prev]
        c = self._close('final')
        return [c] if c else []


def chunk_text(text: str, duration_sec: Optional[float] = None, *,
               min_words: int = MIN_WORDS, max_words: int = MAX_WORDS,
               max_sec: float = MAX_SEC, min_tail: int = MIN_TAIL) -> List[Chunk]:
    """Нарезать готовый текст диктовки на куски.

    duration_sec — длина записи; если задана, время слов оценивается
    равномерно и работает правило «раз в max_sec».
    """
    tokens = (text or '').split()
    if not tokens:
        return []
    ch = Chunker(min_words=min_words, max_words=max_words, max_sec=max_sec,
                 min_tail=min_tail)
    per = (duration_sec / len(tokens)) if duration_sec else None
    for i, tok in enumerate(tokens):
        w = Word(tok,
                 start=(i * per) if per else None,
                 end=((i + 1) * per) if per else None)
        ch.feed(w)
    ch.flush()
    return ch.chunks


def chunk_words(words: Iterable[Word], **kw) -> List[Chunk]:
    """Нарезать поток слов с таймкодами (живой режим, паузы ≥ 0,7 с)."""
    ch = Chunker(**kw)
    for w in words:
        ch.feed(w)
    ch.flush()
    return ch.chunks


def final_text(chunks: List[Chunk]) -> str:
    """Полный текст диктовки. Куски с флагом replaced не выкидываются:
    распознавание поправки по словам ошибается, а потерянная фраза
    оператора дороже лишней. Поправку снимает модель при сборке итога."""
    return ' '.join(c.text for c in chunks)
