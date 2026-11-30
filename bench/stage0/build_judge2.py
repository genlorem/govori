"""Пары «диктовка — узел» для слепого судьи (прогон 2) → judge2_in_*.jsonl, pairs2.json."""
import json, random, collections
random.seed(11)
s = {r['did']: r for r in json.load(open('sample.json'))}
rows = [json.loads(l) for l in open('runs2.jsonl')]
nodes = {}; by_did = collections.defaultdict(set)
for r in rows:
    for k in ('cur', 'ctx', 'ctrl'):
        hits = r.get(k, {}).get('hits')
        if not isinstance(hits, list): continue
        for h in hits:
            nodes[h['id']] = {'id': h['id'], 'type': h.get('type'), 'title': h.get('title')}
            by_did[r['did']].add(h['id'])
pairs = {}; blocks = []; n = 0
for did, ids in by_did.items():
    ids = sorted(ids); random.shuffle(ids); cands = []
    for i in ids:
        n += 1; iid = f'q{n:04d}'; pairs[iid] = {'did': did, 'node': i}
        cands.append({'item_id': iid, **nodes[i]})
    blocks.append({'dictation_id': did, 'dictation': s[did]['text'][:2500], 'candidates': cands})
random.shuffle(blocks)
json.dump(pairs, open('pairs2.json', 'w'), ensure_ascii=False)
batches = [[] for _ in range(4)]; cnt = [0] * 4
for b in blocks:
    i = cnt.index(min(cnt)); batches[i].append(b); cnt[i] += len(b['candidates'])
for i, bt in enumerate(batches):
    with open(f'judge2_in_{i}.jsonl', 'w') as f:
        for b in bt: f.write(json.dumps(b, ensure_ascii=False) + '\n')
print('pairs', len(pairs), 'per batch', cnt)
