"""Метрики прогона 2 на уровне диктовки → metrics2.json и сводка."""
import json, glob, collections, statistics as st
L = {}
for f in sorted(glob.glob('judge2_out_*.json')): L.update(json.load(open(f)))
pairs = json.load(open('pairs2.json'))
lab = {(v['did'], v['node']): L.get(k) for k, v in pairs.items()}
s = {r['did']: r for r in json.load(open('sample.json'))}
rows = [json.loads(l) for l in open('runs2.jsonl')]
NOISY = ('message', 'comment')
G = {'all': ('long', 'short', 'note'), 'long+note': ('long', 'note'), 'short': ('short',)}
def pct(a, p): a = sorted(x for x in a if x is not None); return a[min(len(a) - 1, int(p * len(a)))]
def hits(r, k, filt):
    h = r[k]['hits'] if isinstance(r[k]['hits'], list) else []
    return [x['id'] for x in h if not (filt and x.get('type') in NOISY)]
chunks = collections.defaultdict(list); ctrl = {}
for r in rows:
    (chunks[r['did']].append(r) if r['kind'] == 'chunk' else ctrl.__setitem__(r['did'], r))
out = {}
for g, gs in G.items():
    dids = [d for d in ctrl if s[d]['group'] in gs]
    minutes = sum(s[d]['dur'] for d in dids) / 60
    for filt in (False, True):
        res = {}
        C = {d: set(hits(ctrl[d], 'ctrl', filt)) for d in dids}
        Cu = {d: {n for n in C[d] if lab.get((d, n)) == 2} for d in dids}
        res['ctrl'] = dict(dict_useful=round(sum(bool(Cu[d]) for d in dids) / len(dids), 3),
                           card_precision=round(sum(len(Cu[d]) for d in dids) / max(1, sum(len(C[d]) for d in dids)), 3),
                           lat_p50=round(st.median([ctrl[d]['ctrl']['sec'] for d in dids]), 2),
                           lat_p95=round(pct([ctrl[d]['ctrl']['sec'] for d in dids], .95), 2))
        for k in ('cur', 'ctx'):
            Lv = {}; Lu = {}; imp = bad = good_imp = 0; ch_useful = ch_n = 0; first = []; lat = []
            for d in dids:
                seen = set(); u = set(); fu = None
                for r in sorted(chunks[d], key=lambda r: r['ci']):
                    ids = hits(r, k, filt); ch_n += 1; lat.append(r[k]['sec'])
                    lbl = [lab.get((d, n)) for n in ids]
                    ch_useful += any(x == 2 for x in lbl)
                    for n, x in zip(ids, lbl):
                        if n in seen: continue  # карточка уже на экране
                        seen.add(n); imp += 1
                        if x == 2:
                            u.add(n); good_imp += 1
                            if fu is None: fu = (r['ci'] + 1) / r['n_chunks']
                        else: bad += 1
                Lv[d] = seen; Lu[d] = u
                if fu is not None: first.append(fu)
            res[k] = dict(
                dict_useful=round(sum(bool(Lu[d]) for d in dids) / len(dids), 3),
                gain_over_ctrl=round(sum(bool(Lu[d] - C[d]) for d in dids) / len(dids), 3),
                ctrl_only=round(sum(bool(Cu[d] - Lv[d]) for d in dids) / len(dids), 3),
                chunk_useful=round(ch_useful / ch_n, 3),
                card_precision=round(good_imp / max(1, imp), 3),
                cards_per_min=round(imp / minutes, 2), noise_per_min=round(bad / minutes, 2),
                first_useful_at_median=round(st.median(first), 2) if first else None,
                lat_p50=round(st.median([x for x in lat if x]), 2), lat_p95=round(pct(lat, .95), 2))
        res['dicts'] = len(dids); res['minutes'] = round(minutes, 1)
        out[f'{g}' + ('/nomsg' if filt else '')] = res
json.dump(out, open('metrics2.json', 'w'), ensure_ascii=False, indent=1)
for k, v in out.items(): print(k, json.dumps(v, ensure_ascii=False))
