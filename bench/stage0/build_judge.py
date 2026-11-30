import json, random, collections
random.seed(7)
s = {r['did']: r for r in json.load(open('sample.json'))}
rows = [json.loads(l) for l in open('runs.jsonl')]
# уникальные пары (кусок, узел) по default и asof, обоих вариантов нарезки
items = {}; nodes = {}
by_did = collections.defaultdict(dict)
for r in rows:
    for cfg in ('default', 'asof', 'rr_off'):
        hits = r['res'][cfg]['hits']
        if not isinstance(hits, list): continue
        for h in hits:
            nodes[h['id']] = {'id': h['id'], 'type': h.get('type'), 'title': h.get('title')}
            by_did[r['did']].setdefault(r['text'], set()).add(h['id'])
blocks = []; k = 0; pairs = {}
for did, chunks in by_did.items():
    blk = {'dictation_id': did, 'dictation': s[did]['text'][:2500], 'chunks': []}
    for text, ids in chunks.items():
        ids = list(ids); random.shuffle(ids)
        cands = []
        for i in ids:
            k += 1; iid = f'p{k:04d}'
            pairs[iid] = {'did': did, 'chunk': text, 'node': i}
            cands.append({'item_id': iid, **nodes[i]})
        blk['chunks'].append({'chunk': text, 'candidates': cands})
    blocks.append(blk)
random.shuffle(blocks)
json.dump(pairs, open('pairs.json', 'w'), ensure_ascii=False)
# 4 пачки примерно равного числа пар
batches = [[] for _ in range(4)]; cnt = [0]*4
for b in blocks:
    i = cnt.index(min(cnt)); batches[i].append(b); cnt[i] += sum(len(c['candidates']) for c in b['chunks'])
for i, bt in enumerate(batches):
    with open(f'judge_in_{i}.jsonl', 'w') as f:
        for b in bt: f.write(json.dumps(b, ensure_ascii=False) + '\n')
print('pairs', len(pairs), 'per batch', cnt)
