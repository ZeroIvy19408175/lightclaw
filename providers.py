import re
"""API providers: registry, encrypted keys, model resolution, usage/cost logging, budgets, audit.

Model refs are "provider_id/model" (e.g. "gemini/gemini-3.1-flash-lite"); a bare model name is resolved
to the first enabled provider that lists it.
"""
import asyncio, json, time
import aiohttp
from vault import Vault, mask
from llm import OpenAICompatLLM, MockLLM, LLMError

SEED = [  # id, name, type, base_url, models, default, enabled
    ('gemini', 'Google Gemini', 'gemini', 'https://generativelanguage.googleapis.com/v1beta/openai', ['gemini-3.1-flash-lite'], 'gemini-3.1-flash-lite', 1),
    ('mock', 'Mock (free, testing)', 'mock', '', ['mock'], 'mock', 1),
    ('openai', 'OpenAI', 'openai_compat', 'https://api.openai.com/v1', ['gpt-6-luna'], 'gpt-6-luna', 0),
    ('deepseek', 'DeepSeek', 'openai_compat', 'https://api.deepseek.com/v1', ['deepseek-flash', 'deepseek-v4-pro'], 'deepseek-flash', 0),
    ('openrouter', 'OpenRouter', 'openai_compat', 'https://openrouter.ai/api/v1', [], '', 0),
    ('llama', 'Meta Llama API', 'openai_compat', 'https://api.llama.com/compat/v1', [], '', 0),
]
# USD per 1M tokens. gemini-3.1-flash-lite: ai.google.dev/gemini-api/docs/pricing (paid tier, text), checked 2026-11-20.
# gemini-3.8-flash / 3-flash-preview / 3.1-pro-preview (<=200k prompt): same page, checked 2026-11-20 (3.8-flash doubles on 2027-01-01).
# gpt-6-luna: developers.openai.com/api/docs/pricing (Standard, short context <=272k): $0.10 in / $0.01 cached in / $0.50 out, checked 2026-11-22.
SEED_PRICES = [('gemini-3.1-flash-lite', 0.25, 1.50), ('gemini-3.8-flash', 0.75, 3.75), ('gemini-3-flash-preview', 0.50, 3.00),
               ('gemini-3.1-pro-preview', 2.00, 12.00), ('mock', 0.0, 0.0), ('gpt-6-luna', 0.10, 0.50),
               ('deepseek-flash', 0.30, 1.20), ('deepseek-v4-pro', 1.32, 3.96)]  # DeepSeek: api-docs.deepseek.com pricing, peak rate, checked 2026-12-04
SEED_CACHED = {'gpt-6-luna': 0.01, 'deepseek-flash': 0.006, 'deepseek-v4-pro': 0.044}  # USD per 1M cached input tokens (NULL = cached tokens billed at the input rate)
TYPES = ('gemini', 'openai_compat', 'mock')

# Request quirks per OpenAI-compatible API, matched by base_url host. Adding a provider (DeepSeek, OpenRouter, Llama API, ...)
# = seed/add the row (UI or SEED), set its key, enable it, list its models; add an entry here only if its API needs a quirk.
# token_param: OpenAI's newer models reject max_tokens and need max_completion_tokens.
# default_reasoning: send REASONING_EFFORT (.env) when the model has no reasoning_effort in routing.model_opts.
# keep_extra: echo Gemini 3's tool_calls[].extra_content (thought_signature) back; other APIs get it stripped.
PROFILES = {
    'generativelanguage.googleapis.com': {'token_param': 'max_tokens', 'default_reasoning': True, 'keep_extra': True},
    'api.openai.com': {'token_param': 'max_completion_tokens', 'default_reasoning': False, 'keep_extra': False},
}
DEFAULT_PROFILE = {'token_param': 'max_tokens', 'default_reasoning': False, 'keep_extra': False}


def compat_profile(r):
    from urllib.parse import urlparse
    host = (urlparse(r['base_url'] or '').hostname or '').lower()
    if r['type'] == 'gemini':
        return PROFILES['generativelanguage.googleapis.com']
    return PROFILES.get(host, DEFAULT_PROFILE)


import contextvars
CUR_AGENT = contextvars.ContextVar('lc_agent', default='')  # set per turn/worker; logged with each API call (since 2026-11-21)

class Providers:
    def __init__(self, mem, http, env_key=''):
        self.mem, self.http, self.env_key = mem, http, env_key
        self.vault = Vault()
        self.compat, self.mock = OpenAICompatLLM(http), MockLLM()
        self.model_opts = lambda ref: {}  # set by Router: per-model request options (reasoning_effort, max_tokens)
        mem.db.executescript('''
        CREATE TABLE IF NOT EXISTS providers(id TEXT PRIMARY KEY, name TEXT, type TEXT, base_url TEXT, models TEXT, default_model TEXT,
            enabled INTEGER DEFAULT 1, key_enc BLOB, key_hint TEXT, key_set_at REAL, budget_usd REAL, created REAL);
        CREATE TABLE IF NOT EXISTS usage(id INTEGER PRIMARY KEY, ts REAL, provider TEXT, model TEXT, in_tok INTEGER, out_tok INTEGER,
            latency_ms INTEGER, ok INTEGER, cost_usd REAL, err TEXT);
        CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts);
        CREATE TABLE IF NOT EXISTS prices(model TEXT PRIMARY KEY, in_per_m REAL, out_per_m REAL);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts REAL, action TEXT, provider TEXT, detail TEXT);
        ''')
        mem._addcol('usage', 'cached_tok INTEGER DEFAULT 0')
        mem._addcol('usage', 'purpose TEXT')
        mem._addcol('usage', 'agent TEXT')
        mem._addcol('prices', 'cached_per_m REAL')
        for s in SEED:
            mem.x('INSERT OR IGNORE INTO providers(id,name,type,base_url,models,default_model,enabled,created) VALUES (?,?,?,?,?,?,?,?)',
                  (s[0], s[1], s[2], s[3], json.dumps(s[4]), s[5], s[6], time.time()))
        for p in SEED_PRICES:
            mem.x('INSERT OR IGNORE INTO prices(model,in_per_m,out_per_m,cached_per_m) VALUES (?,?,?,?)', p + (SEED_CACHED.get(p[0]),))
        for m, c in SEED_CACHED.items():  # fill the cached rate once for rows seeded before the column existed
            mem.x('UPDATE prices SET cached_per_m=? WHERE model=? AND cached_per_m IS NULL', (c, m))
        ds = self._row('deepseek')
        if ds and ds['models'] in (None, '', '[]'):  # rows seeded before 2026-12-04 had no models
            mem.x("UPDATE providers SET models=?, default_model=? WHERE id='deepseek'", (json.dumps(['deepseek-flash', 'deepseek-v4-pro']), 'deepseek-flash'))
        import os as _os
        dk = (_os.getenv('DEEPSEEK_API_KEY') or '').strip()
        if ds and not ds['key_enc'] and dk:  # one-time: DEEPSEEK_API_KEY in .env -> encrypted vault, provider enabled
            self._store_key('deepseek', dk, 'migrate_from_env')
            mem.x("UPDATE providers SET enabled=1 WHERE id='deepseek'")
        g = self._row('gemini')
        if g and not g['key_enc'] and env_key:  # one-time migration from .env (kept there as fallback)
            self._store_key('gemini', env_key, 'migrate_from_env')

    # ---- rows
    def _row(self, pid):
        r = self.mem.q('SELECT * FROM providers WHERE id=?', (pid,))
        return r[0] if r else None

    @staticmethod
    def public(r):
        """The ONLY shape that leaves the server: no key material except a 4-char hint."""
        return {'id': r['id'], 'name': r['name'], 'type': r['type'], 'base_url': r['base_url'], 'models': json.loads(r['models'] or '[]'),
                'default_model': r['default_model'], 'enabled': bool(r['enabled']), 'key_set': bool(r['key_enc']),
                'key_hint': r['key_hint'] or '', 'key_set_at': r['key_set_at'], 'budget_usd': r['budget_usd']}

    def list(self):
        out = []
        for r in self.mem.q('SELECT * FROM providers ORDER BY created'):
            p = self.public(r)
            if r['id'] == 'gemini' and not r['key_enc'] and self.env_key:
                p['key_hint'] = '.env fallback'
            p['month_cost_usd'] = self.month_cost(r['id'])
            out.append(p)
        return out

    def upsert(self, d):
        pid = ''.join(c for c in (d.get('id') or d.get('name') or '').lower() if c.isalnum() or c in '-_')[:24]
        if not pid:
            raise ValueError('id/name required')
        typ = d.get('type', 'openai_compat')
        if typ not in TYPES:
            raise ValueError('type must be one of ' + ', '.join(TYPES))
        base = (d.get('base_url') or '').strip().rstrip('/')
        if typ != 'mock' and base and not base.startswith(('https://', 'http://')):
            raise ValueError('base_url must be http(s)')
        models = d.get('models') or []
        if isinstance(models, str):
            models = [m.strip() for m in models.split(',') if m.strip()]
        default = d.get('default_model') or (models[0] if models else '')
        budget = d.get('budget_usd')
        budget = float(budget) if budget not in (None, '') else None
        if self._row(pid):
            self.mem.x('UPDATE providers SET name=?,type=?,base_url=?,models=?,default_model=?,enabled=?,budget_usd=? WHERE id=?',
                       (d.get('name') or pid, typ, base, json.dumps(models), default, int(bool(d.get('enabled', True))), budget, pid))
            self.audit('provider_update', pid, f'enabled={bool(d.get("enabled", True))} models={len(models)} budget={budget}')
        else:
            self.mem.x('INSERT INTO providers(id,name,type,base_url,models,default_model,enabled,budget_usd,created) VALUES (?,?,?,?,?,?,?,?,?)',
                       (pid, d.get('name') or pid, typ, base, json.dumps(models), default, int(bool(d.get('enabled', True))), budget, time.time()))
            self.audit('provider_add', pid, typ)
        return self.public(self._row(pid))

    def delete(self, pid):
        if pid == 'mock':
            raise ValueError('mock provider is built in')
        n = self.mem.x('DELETE FROM providers WHERE id=?', (pid,))
        if n:
            self.audit('provider_delete', pid, 'key removed with provider')
        return n

    # ---- keys (write-only from the browser)
    def _store_key(self, pid, key, action):
        self.mem.x('UPDATE providers SET key_enc=?, key_hint=?, key_set_at=? WHERE id=?', (self.vault.seal(key), mask(key), time.time(), pid))
        self.audit(action, pid, '')

    def set_key(self, pid, key):
        key = (key or '').strip()
        r = self._row(pid)
        if not r:
            raise ValueError('unknown provider')
        if len(key) < 8 or len(key) > 400 or any(c.isspace() for c in key):
            raise ValueError('key looks invalid')
        self._store_key(pid, key, 'key_replace' if r['key_enc'] else 'key_add')
        return self.public(self._row(pid))

    def del_key(self, pid):
        n = self.mem.x('UPDATE providers SET key_enc=NULL, key_hint=NULL, key_set_at=NULL WHERE id=? AND key_enc IS NOT NULL', (pid,))
        if n:
            self.audit('key_delete', pid, '')
        return self.public(self._row(pid)) if self._row(pid) else None

    def _key(self, r):
        if r['key_enc']:
            return self.vault.open(r['key_enc'])
        return self.env_key if r['id'] == 'gemini' else ''

    def audit(self, action, pid, detail):
        self.mem.x('INSERT INTO audit(ts,action,provider,detail) VALUES (?,?,?,?)', (time.time(), action, pid, detail[:200]))

    # ---- models / routing
    NON_CHAT = re.compile(r'(embed|tts|whisper|dall-e|image|moderation|audio|realtime|transcribe|search|babbage|davinci|aqa|imagen|veo|computer-use|sora)', re.I)

    async def catalog(self, refresh=False):
        """{pid: {'ts':..., 'models':[...]}} from GET {base_url}/models for enabled providers with a key."""
        cat = dict(self.mem.get('model_catalog', {}) or {})
        if not refresh and cat:
            return cat
        for r in self.mem.q('SELECT * FROM providers WHERE enabled=1 ORDER BY created'):
            if r['type'] == 'mock' or not r['base_url']:
                continue
            try:
                key = self._key(r)
                if not key:
                    continue
                async with self.http.get(r['base_url'] + '/models', headers={'Authorization': 'Bearer ' + key},
                                         timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json(content_type=None)
                ids = sorted({m.get('id', '').replace('models/', '') for m in (data.get('data') or [])} - {''})
                cat[r['id']] = {'ts': time.time(), 'models': [i for i in ids if not self.NON_CHAT.search(i)]}
            except Exception:
                continue
        self.mem.put('model_catalog', cat)
        return cat

    def add_model(self, pid, model):
        r = self._row(pid)
        if not r:
            raise ValueError('unknown provider')
        ms = json.loads(r['models'] or '[]')
        if model not in ms:
            ms.append(model)
            self.mem.x('UPDATE providers SET models=? WHERE id=?', (json.dumps(ms), pid))
            self.audit('model_add', pid, model)

    def models(self):
        out = []
        for r in self.mem.q('SELECT * FROM providers WHERE enabled=1 ORDER BY created'):
            if r['type'] == 'mock' or r['key_enc'] or (r['id'] == 'gemini' and self.env_key):
                out += [f"{r['id']}/{m}" for m in json.loads(r['models'] or '[]')]
        return out

    def resolve(self, ref):
        if ref and '/' in ref:
            pid, model = ref.split('/', 1)
            r = self._row(pid)
            if r:
                return r, model
        for r in self.mem.q('SELECT * FROM providers WHERE enabled=1 ORDER BY created'):
            if ref in json.loads(r['models'] or '[]'):
                return r, ref
        raise LLMError(f'no enabled provider for model {ref!r}')

    # ---- usage / cost / budget
    def price(self, model):
        r = self.mem.q('SELECT in_per_m,out_per_m FROM prices WHERE model=?', (model,))
        return (r[0]['in_per_m'], r[0]['out_per_m']) if r else (None, None)

    def cached_price(self, model):
        r = self.mem.q('SELECT cached_per_m FROM prices WHERE model=?', (model,))
        return r[0]['cached_per_m'] if r else None

    def month_cost(self, pid):
        import datetime as dt
        from zoneinfo import ZoneInfo
        now = dt.datetime.now(ZoneInfo('Asia/Seoul'))
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        return round(self.mem.q('SELECT COALESCE(SUM(cost_usd),0) AS c FROM usage WHERE provider=? AND ts>=?', (pid, start))[0]['c'], 6)

    def log(self, pid, model, tin, tout, ms, ok, err='', cached=0, purpose='chat'):
        pi, po = self.price(model)
        pc = self.cached_price(model)
        if pi is None:
            cost = 0.0
        elif pc is not None and cached:  # prompt_tokens include cached ones; bill those at the cached rate
            c = min(cached, tin or 0)
            cost = (((tin or 0) - c) * pi + c * pc + (tout or 0) * po) / 1e6
        else:
            cost = ((tin or 0) * pi + (tout or 0) * po) / 1e6
        self.mem.x('INSERT INTO usage(ts,provider,model,in_tok,out_tok,latency_ms,ok,cost_usd,err,cached_tok,purpose,agent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                   (time.time(), pid, model, tin or 0, tout or 0, ms, int(ok), cost, (err or '')[:200], cached or 0, purpose, CUR_AGENT.get() or None))
        return cost

    def budget_status(self, warn_ratio=0.8):
        out = []
        for r in self.mem.q('SELECT id,name,budget_usd FROM providers WHERE budget_usd IS NOT NULL AND enabled=1'):
            used = self.month_cost(r['id'])
            ratio = used / r['budget_usd'] if r['budget_usd'] else 1.0
            if ratio >= warn_ratio:
                out.append({'provider': r['id'], 'used_usd': used, 'budget_usd': r['budget_usd'], 'ratio': round(ratio, 3), 'blocked': ratio >= 1})
        return out

    def usage(self, days=14):
        since = time.time() - days * 86400
        q = self.mem.q
        return {
            'daily': q("SELECT date(ts,'unixepoch','+9 hours') AS day, provider, COUNT(*) AS calls, SUM(in_tok) AS in_tok, SUM(out_tok) AS out_tok, "
                       "ROUND(SUM(cost_usd),6) AS cost_usd, SUM(1-ok) AS errors, CAST(AVG(latency_ms) AS INT) AS avg_ms FROM usage WHERE ts>=? "
                       "GROUP BY day, provider ORDER BY day DESC, provider", (since,)),
            'per_provider': q('SELECT provider, model, COUNT(*) AS calls, SUM(in_tok) AS in_tok, SUM(out_tok) AS out_tok, ROUND(SUM(cost_usd),6) AS cost_usd, '
                              'SUM(1-ok) AS errors FROM usage GROUP BY provider, model ORDER BY cost_usd DESC'),
            'recent': q('SELECT ts, provider, model, in_tok, out_tok, cached_tok, latency_ms, ok, cost_usd, err, purpose FROM usage ORDER BY id DESC LIMIT 20'),
            'by_purpose': q('SELECT purpose, COUNT(*) AS calls, SUM(in_tok) AS in_tok, SUM(out_tok) AS out_tok, SUM(cached_tok) AS cached_tok, '
                            'ROUND(SUM(cost_usd),6) AS cost_usd FROM usage WHERE ts>=? GROUP BY purpose', (since,)),
        }

    def prices(self):
        return self.mem.q('SELECT * FROM prices ORDER BY model')

    def set_price(self, model, pin, pout, pcached=None):
        pc = float(pcached) if pcached not in (None, '') else None
        self.mem.x('INSERT OR REPLACE INTO prices(model,in_per_m,out_per_m,cached_per_m) VALUES (?,?,?,?)', (model, float(pin), float(pout), pc))
        self.audit('price_set', '', f'{model} in={pin} out={pout} cached={pc}')

    # ---- calls
    # ---- L2-FO failover: classify the failure, retry transient ones, remember rate-limited / dead models for a while
    RETRY_MAX = 2
    COOLDOWN = {'rate_limit': 30, 'auth': 120, 'server': 20}   # seconds when no Retry-After was sent; Retry-After capped at 120

    @staticmethod
    def classify(e):
        """-> (reason, retry_after_seconds | None)"""
        r = getattr(e, 'reason', None)
        if r:
            return r, getattr(e, 'retry_after', None)
        if isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, OSError)):
            return 'network', None
        if 'monthly budget' in str(e) or 'is disabled' in str(e) or 'no API key' in str(e):
            return 'budget', None
        return 'other', None

    def _cool_until(self, ref):
        return self.__dict__.setdefault('_cool', {}).get(ref, 0)

    def _cooldown(self, ref, reason, retry_after):
        sec = retry_after if retry_after is not None and reason == 'rate_limit' else self.COOLDOWN.get(reason)
        if sec:
            self.__dict__.setdefault('_cool', {})[ref] = time.monotonic() + min(float(sec), 120.0)

    async def _sleep(self, sec):
        await asyncio.sleep(sec)

    async def stream_any(self, refs, messages, tools, on_delta, purpose='chat', opts=None):
        """Try refs in order; fall back to the next one only if the failure happened before any text streamed.
        Transient failures (5xx, network, 429 with a short Retry-After) are retried on the same model first (a little more when it
        is the last candidate); rate-limited/unauthorized models are put on a short cooldown and tried last next time."""
        errors, started, retries, reasons = [], [False], 0, []

        async def guard(d):
            started[0] = True
            await on_delta(d)
        now = time.monotonic()
        refs = list(refs)
        order = [r for r in refs if self._cool_until(r) <= now] + [r for r in refs if self._cool_until(r) > now]
        for idx, ref in enumerate(order):
            last = idx == len(order) - 1
            attempt = 0
            while True:
                try:
                    msg, st = await self.stream(ref, messages, tools, guard if on_delta else None, purpose=purpose, opts=opts)
                    st['model_ref'] = ref
                    st['fallbacks'] = errors
                    if retries:
                        st['retries'] = retries
                    return msg, st
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if started[0]:
                        errors.append(f'{ref}: {str(e)[:120]}')
                        raise
                    reason, ra = self.classify(e)
                    reasons.append(reason)
                    limit = self.RETRY_MAX if last else 1
                    if reason == 'rate_limit':
                        limit = 1
                    wait = None
                    if reason in ('rate_limit', 'server', 'network') and attempt < limit:
                        wait = ra if ra is not None else (2.0 if reason == 'rate_limit' else (1.0, 3.0)[min(attempt, 1)])
                        if wait > (20 if last else 5):
                            wait = None
                    if wait is not None:
                        attempt += 1
                        retries += 1
                        print(f'LLM retry {ref} ({reason}) in {wait:g}s', flush=True)
                        await self._sleep(wait)
                        continue
                    errors.append(f'{ref}: {str(e)[:120]}')
                    self._cooldown(ref, reason, ra)
                    break
        raise LLMError('all models failed: ' + ' | '.join(errors), reason='context_overflow' if reasons and all(r == 'context_overflow' for r in reasons) else 'other')

    async def stream(self, ref, messages, tools, on_delta, purpose='chat', opts=None):
        r, model = self.resolve(ref)
        o = {**(self.model_opts(ref) or {}), **(opts or {})}
        if not r['enabled']:
            raise LLMError(f"provider {r['id']} is disabled")
        if r['budget_usd'] is not None and self.month_cost(r['id']) >= r['budget_usd']:
            raise LLMError(f"monthly budget reached for {r['id']} (${r['budget_usd']})")
        t0 = time.perf_counter()
        try:
            if r['type'] == 'mock':
                from llm import flat_messages
                msg, st = await self.mock.stream(model, flat_messages(messages), tools, on_delta)
            else:
                key = self._key(r)
                if not key:
                    raise LLMError(f"no API key for {r['id']}")
                prof = dict(compat_profile(r))
                if o.get('token_param'):
                    prof['token_param'] = o['token_param']
                msg, st = await self.compat.stream(r['base_url'], key, model, messages, tools, on_delta, gemini=r['type'] == 'gemini',
                                                   reasoning=o.get('reasoning_effort'), max_tokens=o.get('max_tokens'), profile=prof)
        except asyncio.CancelledError:
            self.log(r['id'], model, 0, 0, round((time.perf_counter() - t0) * 1000), False, 'cancelled', purpose=purpose)
            raise
        except Exception as e:
            self.log(r['id'], model, 0, 0, round((time.perf_counter() - t0) * 1000), False, str(e), purpose=purpose)
            raise
        st['cost_usd'] = self.log(r['id'], model, st.get('in_tok'), st.get('out_tok'), st.get('api_total_ms'), True,
                                  cached=st.get('cached_tok', 0), purpose=purpose)
        return msg, st

    async def complete(self, refs, prompt, system='', purpose='summary'):
        """Non-streaming helper for background jobs (summaries, memory extraction)."""
        msgs = ([{'role': 'system', 'content': system}] if system else []) + [{'role': 'user', 'content': prompt}]
        msg, st = await self.stream_any(refs if isinstance(refs, list) else [refs], msgs, None, None, purpose=purpose)
        return (msg.get('content') or '').strip(), st

    async def test(self, pid):
        r = self._row(pid)
        if not r:
            raise ValueError('unknown provider')
        t0 = time.perf_counter()
        if r['type'] == 'mock':
            return {'ok': True, 'ms': 0, 'detail': 'mock provider'}
        try:
            key = self._key(r)
            if not key:
                return {'ok': False, 'ms': 0, 'detail': 'no key set'}
            if not r['base_url']:
                return {'ok': False, 'ms': 0, 'detail': 'no base_url'}
            async with self.http.get(r['base_url'] + '/models', headers={'Authorization': 'Bearer ' + key},
                                     timeout=aiohttp.ClientTimeout(total=10)) as resp:
                ms = round((time.perf_counter() - t0) * 1000)
                if resp.status != 200:
                    return {'ok': False, 'ms': ms, 'detail': f'HTTP {resp.status}'}
                data = await resp.json(content_type=None)
                ids = [m.get('id', '').replace('models/', '') for m in (data.get('data') or [])]
                self.audit('key_test', pid, f'ok {ms}ms')
                return {'ok': True, 'ms': ms, 'detail': f'{len(ids)} models', 'models': ids[:30]}
        except Exception as e:
            return {'ok': False, 'ms': round((time.perf_counter() - t0) * 1000), 'detail': type(e).__name__}
