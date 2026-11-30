import json, glob, statistics as st, collections, sys
L = {}
for f in sorted(glob.glob('judge_out_*.json')): L.update(json.load(open(f)))
pairs = json.load(open('pairs.json'))
lab = {(v['chunk'], v['node']): L.get(k) for k, v in pairs.items()}
rows = [json.loads(l) for l in open('runs.jsonl')]
s = {r['did']: r for r in json.load(open('sample.json'))}
NOISY = ('message', 'comment')
def q(a, p): a = sorted(a); return a[min(len(a)-1, int(p*len(a)))]
out = {}
def metrics(var, cfg, groups, filt=False):
    R = [r for r in rows if r['var'] == var and r['group'] in groups]
    useful = noise = n = 0; lat = []; dids = collections.defaultdict(bool); cards = good = 0
    for r in R:
        hits = r['res'][cfg]['hits']
        if filt: hits = [h for h in hits if h.get('type') not in NOISY]
        ls = [lab.get((r['text'], h['id'])) for h in hits]
        ls = [x for x in ls if x is not None]
        n += 1; lat.append(r['res'][cfg]['sec'])
        u = any(x == 2 for x in ls); useful += u; dids[r['did']] |= u
        noise += (not ls) or ls[0] != 2
        cards += len(ls); good += sum(x == 2 for x in ls)
    return dict(chunks=n, useful=round(useful/n, 3), noise_top1=round(noise/n, 3),
                card_precision=round(good/max(cards,1), 3), cards_per_chunk=round(cards/n, 2),
                dict_with_useful=round(sum(dids.values())/len(dids), 3), dicts=len(dids),
                lat_p50=round(st.median(lat), 2), lat_p95=round(q(lat, .95), 2))
G = {'all': ('long', 'short', 'note'), 'long+note': ('long', 'note'), 'long': ('long',), 'short': ('short',), 'note': ('note',)}
for var in ('B', 'A'):
    for cfg in ('default', 'asof', 'rr_off'):
        for g, gs in G.items():
            for filt in (False, True):
                out[f'{var}/{cfg}/{g}' + ('/nomsg' if filt else '')] = metrics(var, cfg, gs, filt)
json.dump(out, open('metrics.json', 'w'), ensure_ascii=False, indent=1)
for k, v in out.items():
    if '/all' in k or '/long+note' in k or k.endswith('/short') : print(k, v)
# стоимость: куски на минуту речи (вариант B), rerank $0.002/запрос
dur = sum(s[d]['dur'] for d in {r['did'] for r in rows})
nB = sum(1 for r in rows if r['var'] == 'B')
print('audio min', round(dur/60, 1), 'chunks B', nB, 'chunks/min', round(nB/(dur/60), 2), '$/min', round(nB/(dur/60)*0.002, 4))
nA = sum(1 for r in rows if r['var'] == 'A'); print('chunks A', nA, 'per min', round(nA/(dur/60), 2))
print('replaced', sum(r['replaced'] for r in rows if r['var']=='B'), 'corrections', sum(r['is_correction'] for r in rows if r['var']=='B'))
tc = collections.Counter(h.get('type') for r in rows if r['var']=='B' for h in r['res']['default']['hits'])
print('types default B', tc.most_common())
lt = collections.defaultdict(list)
for r in rows:
    if r['var']!='B': continue
    for h in r['res']['default']['hits']:
        x = lab.get((r['text'], h['id']))
        if x is not None: lt[h.get('type')].append(x)
print({t: (len(v), round(sum(x==2 for x in v)/len(v),2)) for t, v in lt.items()})
