import os, re, json, sys, glob, random, collections
ARROW = re.compile(r'^(\S+ \S+) \| INFO +\| govori\.transcribe:transcribe_with_fallback:\d+ - → (.*)$')
DICT = re.compile(r'^(\S+ \S+) \| INFO +\| govori\.server:dict_endpoint:\d+ - /dict size=\d+B dur=([0-9.]+)s latency=\d+ms -> ok')
recs = []
files = sorted(glob.glob(os.path.expanduser('~/.config/govori/') + 'relay.2026-*.log')) + [os.path.expanduser('~/.config/govori/') + 'relay.log']
for f in files:
    last = None
    for line in open(f, encoding='utf-8', errors='replace'):
        line = line.rstrip('\n')
        m = ARROW.match(line)
        if m:
            last = (m.group(1), m.group(2)); continue
        m = DICT.match(line)
        if m and last:
            recs.append({'ts': last[0], 'dur': float(m.group(2)), 'text': last[1].strip(), 'src': 'gena-vps:/dict'})
            last = None
        elif 'INFO' in line or 'WARNING' in line:
            pass
seen = set(); out = []
for r in recs:
    k = r['text']
    if k in seen or len(k.split()) < 3: continue
    seen.add(k); out.append(r)
json.dump(out, open('all_dict.json', 'w'), ensure_ascii=False)
d = [r['dur'] for r in out]
print(len(recs), len(out), sum(x > 15 for x in d), sum(x > 30 for x in d))
print(collections.Counter(r['ts'][:10] for r in out if r['dur']>15).most_common(30))
