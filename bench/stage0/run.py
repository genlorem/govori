import json, sys, datetime, time
sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parents[2]))
from govori.live import chunk_text
from brain_client import Brain
s = json.load(open('sample.json'))
b = Brain()
cache = {}
out = open('runs.jsonl', 'w')
def q(text, **kw):
    for attempt in range(3):
        try:
            return b.search(text, limit=3, expand=0, **kw)
        except Exception as e:
            err = e; time.sleep(1)
    return {'error': str(err)}, None
n = 0
for r in s:
    day_before = (datetime.date.fromisoformat(r['ts'][:10]) - datetime.timedelta(days=1)).isoformat()
    for var in ('A', 'B'):
        chunks = chunk_text(r['text'], r['dur'] if var == 'B' else None)
        for c in chunks:
            key = c.text
            if key not in cache:
                res = {}
                for cfg, kw in (('default', {'rerank': True}), ('rr_off', {'rerank': 'off'}), ('asof', {'until': day_before})):
                    hits, dt = q(c.text, **kw)
                    res[cfg] = {'hits': hits, 'sec': dt}
                cache[key] = res
                n += 1
                if n % 10 == 0: print(f'{n} chunks', flush=True)
            out.write(json.dumps({'did': r['did'], 'group': r['group'], 'var': var, 'ci': c.index, 'n_chunks': len(chunks),
                                  'text': c.text, 'words': c.words, 'reason': c.reason, 'replaced': c.replaced,
                                  'is_correction': c.is_correction, 'res': cache[key]}, ensure_ascii=False) + '\n')
out.close(); print('done', n)
