import json, urllib.request, time
URL = 'http://localhost:8787/mcp'
class Brain:
    def __init__(self):
        self.sid = None; self.i = 0
        r, h = self._post({'jsonrpc':'2.0','id':self._id(),'method':'initialize','params':{'protocolVersion':'2025-03-26','capabilities':{},'clientInfo':{'name':'govori-stage0','version':'0'}}})
        self.sid = h.get('mcp-session-id')
        self._post({'jsonrpc':'2.0','method':'notifications/initialized'}, expect=False)
    def _id(self):
        self.i += 1; return self.i
    def _post(self, body, expect=True):
        req = urllib.request.Request(URL, data=json.dumps(body).encode(), method='POST',
            headers={'Content-Type':'application/json','Accept':'application/json, text/event-stream', **({'mcp-session-id': self.sid} if self.sid else {})})
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode(); h = {k.lower(): v for k, v in resp.headers.items()}
        if not expect: return None, h
        for line in raw.splitlines():
            if line.startswith('data:'):
                return json.loads(line[5:]), h
        return json.loads(raw), h
    def search(self, query, **kw):
        # реранк платный ($0,001 за поиск в OpenRouter) — по умолчанию выключен, включать явно rerank=True
        # (решение владельца 01.12.2026: прогон 30.11 дал ~690 платных поисков, ~$1,1)
        args = {'query': query, 'brief': True, 'rerank': 'off', **kw}
        t = time.perf_counter()
        r, _ = self._post({'jsonrpc':'2.0','id':self._id(),'method':'tools/call','params':{'name':'brain_search','arguments':args}})
        dt = time.perf_counter() - t
        res = r['result']
        if res.get('isError'): raise RuntimeError(res)
        sc = res.get('structuredContent')
        if sc is not None:
            hits = sc.get('result', sc)
        else:
            hits = json.loads(res['content'][0]['text'])
        if isinstance(hits, dict): hits = hits.get('results', hits)
        return hits, dt
if __name__ == '__main__':
    b = Brain(); h, dt = b.search('возвраты SKVO в Алматы пункт выдачи', limit=3, expand=0)
    print(round(dt,3), json.dumps(h, ensure_ascii=False)[:600])
    h, dt = b.search('возвраты SKVO в Алматы пункт выдачи', limit=3, expand=0, until='2026-10-01')
    print(round(dt,3), json.dumps(h, ensure_ascii=False)[:600])
