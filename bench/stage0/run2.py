"""Прогон 2: живой поиск против контроля «вся диктовка после окончания».

Все поиски — по Brain на день до диктовки (until), чтобы итог самой
диктовки не попадал в выдачу. Запросы:
  cur  — кусок речи (нарезчик govori.live, правило 15 с);
  ctx  — предыдущий кусок + текущий (первый кусок = cur);
  ctrl — весь текст диктовки одним запросом (то, что делает сессия
         после отправки сообщения).
Пишет runs2.jsonl в текущую папку (рядом с sample.json).
"""
import json, sys, datetime, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from govori.live import chunk_text
from brain_client import Brain

CTRL_MAX_CHARS = 2000
s = json.load(open('sample.json'))
b = Brain()
cache = {}


def q(text, until):
    key = (text, until)
    if key in cache:
        return cache[key]
    err = None
    for _ in range(3):
        try:
            hits, dt = b.search(text, limit=3, expand=0, until=until)
            cache[key] = {'hits': hits, 'sec': dt}
            return cache[key]
        except Exception as e:  # сеть/демон — повтор
            err = e; time.sleep(1)
    cache[key] = {'hits': {'error': str(err)}, 'sec': None}
    return cache[key]


with open('runs2.jsonl', 'w') as out:
    for i, r in enumerate(s):
        until = (datetime.date.fromisoformat(r['ts'][:10]) - datetime.timedelta(days=1)).isoformat()
        chunks = chunk_text(r['text'], r['dur'])
        prev = None
        for c in chunks:
            ctx_text = f'{prev} {c.text}' if prev else c.text
            out.write(json.dumps({'did': r['did'], 'group': r['group'], 'kind': 'chunk', 'ci': c.index,
                                  'n_chunks': len(chunks), 'text': c.text, 'reason': c.reason,
                                  'cur': q(c.text, until), 'ctx': q(ctx_text, until)},
                                 ensure_ascii=False) + '\n')
            prev = c.text
        out.write(json.dumps({'did': r['did'], 'group': r['group'], 'kind': 'ctrl',
                              'ctrl': q(r['text'][:CTRL_MAX_CHARS], until)}, ensure_ascii=False) + '\n')
        out.flush()
        print(f'{i + 1}/{len(s)} диктовок, {len(cache)} поисков', flush=True)
print('done', len(cache))
