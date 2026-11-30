"""Нарезчик живой диктовки (govori/live.py)."""
from govori import live
from govori.live import Word, chunk_text, chunk_words, final_text


def _words(n, prefix='слово'):
    return ' '.join(f'{prefix}{i}' for i in range(n))


def test_empty_text_gives_no_chunks():
    assert chunk_text('') == []
    assert chunk_text('   ') == []


def test_short_text_is_one_chunk():
    chunks = chunk_text('Проверь возвраты SKVO за неделю.')
    assert len(chunks) == 1
    assert chunks[0].reason == 'final'


def test_sentence_end_closes_only_after_min_words():
    first = _words(26) + '.'
    second = 'Короткое. ' + _words(20)
    chunks = chunk_text(f'{first} {second}')
    assert chunks[0].text.endswith('.')
    assert chunks[0].words == 26
    assert chunks[0].reason == 'sentence'
    # «Короткое.» не закрывает кусок: меньше min_words
    assert chunks[1].text.startswith('Короткое.')


def test_max_words_forces_split():
    chunks = chunk_text(_words(100))
    assert [c.words for c in chunks] == [40, 40, 20]
    assert chunks[0].reason == 'max_words'


def test_short_tail_glued_to_previous():
    chunks = chunk_text(_words(43))
    assert len(chunks) == 1
    assert chunks[0].words == 43


def test_max_sec_rule_with_duration():
    # 30 слов за 30 с → 1 слово/с, кусок закрывается на 15 с
    chunks = chunk_text(_words(30), duration_sec=30)
    assert [c.words for c in chunks] == [15, 15]
    assert chunks[0].reason == 'max_sec'


def test_correction_marks_previous_replaced_but_keeps_text():
    text = 'надо чтобы агент проверял возвраты каждый день, вернее, по понедельникам'
    chunks = chunk_text(text, min_tail=0)
    assert len(chunks) == 2
    assert chunks[0].replaced is True
    assert chunks[0].reason == 'correction'
    assert chunks[1].is_correction is True
    assert chunks[1].text.startswith('вернее,')
    # флаг — подсказка: текст не теряется, поправку снимает модель
    assert final_text(chunks) == text


def test_marker_word_inside_phrase_is_not_correction():
    for text in ('сделай отчёт точнее по датам и пришли',
                 'ответ был нет не так ли',
                 'это вернее всего сработает потом'):
        chunks = chunk_text(text, min_tail=0)
        assert len(chunks) == 1, text
        assert not chunks[0].replaced and not chunks[0].is_correction
        assert final_text(chunks) == text


def test_multiword_correction_net_ne_tak():
    text = 'отправь Саше отчёт нет, не так, отправь Кате'
    chunks = chunk_text(text, min_tail=0)
    assert chunks[0].text == 'отправь Саше отчёт'
    assert chunks[0].replaced
    assert chunks[1].text.startswith('нет, не так')


def test_correction_word_at_start_is_not_split():
    chunks = chunk_text('вернее, всего это сработает', min_tail=0)
    assert len(chunks) == 1
    assert chunks[0].is_correction
    assert not chunks[0].replaced


def test_sentence_end_works_within_15_sec_at_speech_rate():
    # 1,24 слова/с — темп диктовок в логах: 15 с ≈ 19 слов
    first = _words(17) + '.'
    text = f'{first} {_words(17)}.'
    chunks = chunk_text(text, duration_sec=34 / 1.24)
    assert chunks[0].reason == 'sentence'
    assert chunks[0].text.endswith('.')


def test_short_tail_glued_in_live_stream():
    # 31 слово закрывается по 15 с, остаются 2 слова — короче min_tail
    words = [Word(f'w{i}', i * 0.5, i * 0.5 + 0.4) for i in range(32)]
    words += [Word('хвост', 16.5, 16.8)]
    ch = live.Chunker()
    for w in words:
        ch.feed(w)
    tail = ch.flush()
    assert len(tail) == 1 and tail[0].extended
    assert tail[0] is ch.chunks[-1]
    assert ch.chunks[-1].text.endswith('хвост')


def test_pause_closes_chunk_in_stream():
    words = [Word('один', 0.0, 0.3), Word('два', 0.4, 0.7),
             Word('три', 1.5, 1.8), Word('четыре', 1.9, 2.2)]
    chunks = chunk_words(words, min_tail=0)
    assert [c.text for c in chunks] == ['один два', 'три четыре']
    assert chunks[0].reason == 'pause'
    assert chunks[0].start == 0.0 and chunks[0].end == 0.7


def test_short_pause_does_not_close():
    words = [Word('один', 0.0, 0.3), Word('два', 0.8, 1.0)]
    assert len(chunk_words(words)) == 1


def test_defaults_match_design_doc():
    assert live.PAUSE_SEC == 0.7
    assert live.MAX_SEC == 15.0
    # конец предложения должен успевать сработать до 15 с (≈ 19 слов)
    assert live.MIN_WORDS < 15.0 * 1.24
