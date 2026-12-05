"""web_search tool: a separate, non-streaming Gemini generateContent call with the built-in google_search tool.

Billing facts (ai.google.dev/gemini-api/docs/pricing + /docs/google-search, checked 2026-11-21):
  Gemini 3+ models: 5,000 free search QUERIES per month (shared across all Gemini 3+ models, paid tier),
  then $14 / 1,000 queries; one prompt may run several queries and each one is billed; default cap 1,500 RPD.
  -> we count the queries the model actually ran (groundingMetadata.webSearchQueries) per calendar month
     (America/Los_Angeles, conservative) and hard-stop at stop_ratio * monthly_free (default 90% = 4,500).
Kept separate from the main function-calling request on purpose: built-in + custom tool combination is preview-only,
and a separate call lets us count, cap and pick the cheapest grounding model.
Per-context switch: agents.json web_search.allow (owner_admin/guest/discord/imessage/automation); caps shared."""
import datetime as dt
import json
import os
import re
import time
from zoneinfo import ZoneInfo

import aiohttp

NATIVE = 'https://generativelanguage.googleapis.com/v1beta'
DEFAULTS = {'enabled': True, 'models': ['gemini-3.1-flash-lite', 'gemini-3.5-flash-lite'], 'monthly_free': 5000,
            'stop_ratio': 0.9, 'daily_cap': 1400, 'max_sources': 6, 'max_answer_chars': 1500, 'reserve': 3}
SPEC = {'type': 'function', 'function': {
    'name': 'web_search',
    'description': ('Google Search (grounded). Returns a short answer plus source titles/URLs. CALL THIS FIRST whenever the '
                    'request depends on facts from the outside world: real or fictional works (games, anime, novels), their '
                    'characters, lore, dialogue lines, quotes, translations/localizations; people; prices, specs, releases, '
                    'schedules, news, anything recent; or anything you are not certain of. Your memory, pinned facts and '
                    'conversation summaries are NOT sources for quotes or lore. Run several focused queries for multi-part '
                    'requests (e.g. one per language/version). Never invent quotes or sources; cite the URLs you used. '
                    'Skip it only for chit-chat, opinions, or the operator\'s own notes (use search_notes for those).'),
    'parameters': {'type': 'object', 'properties': {'query': {'type': 'string', 'description': 'what to look up, one clear question'}},
                   'required': ['query']}}}
PT = ZoneInfo('America/Los_Angeles')

# system-prompt rule (added only for agents that have web_search) + the one-shot nudge when a lookup request got no search
SEARCH_RULE = ('Lookup rule: for facts about real or fictional works, characters, people, quotes/dialogue, lore, prices, specs, '
               'releases, news or anything you are not certain of, call web_search before answering. Memory, pinned facts and '
               'conversation summaries do not count as a source for quotes or lore. Never invent quotes, lines or sources: present '
               'a line as an actual/original quote only if a search result shows it, otherwise label it clearly as an illustrative '
               'example (예시); if search finds nothing, say so. End with a Sources list of the full URLs from web_search results.')
SEARCH_NUDGE = ('[system: This request needs facts/quotes from outside sources, but you answered without calling web_search. '
                'Call web_search now (several focused queries if the request has several parts), then answer only from what '
                'you found, cite the URLs, and mark anything unverified. Keep your persona tone.]')
_LOOKUP_RE = re.compile(
    r'예문|대사|명대사|말투|어투|출처|인용|원문|번역|한섭|일섭|글섭|한국판|일본판|한글판|성우|설정|로어|세계관|스토리|'
    r'최신|최근\s*(소식|뉴스|버전|업데이트)|뉴스|가격|시세|환율|출시|발매|공식|위키|나무위키|스펙|사양|리뷰|평점|순위|'
    r'몇\s*년|언제\s*(나와|출시|발매|개봉)|누가\s*(만들|썼|불렀)|'
    r'\b(quotes?|dialogue|lines?|lore|source|cite|latest|news|price|pricing|release date|specs?|review|wiki|who (is|was|wrote|made))\b',
    re.I)
_QUOTE_RE = re.compile(r'「[^」\n]{6,}」|『[^』\n]{6,}』|"[^"\n]{8,}"|“[^”\n]{8,}”')


LONG_PASTE_CHARS = 1500


def needs_search(text, has_attachments=False):
    """Cheap heuristic: does this request clearly need an outside lookup? Keyword hit + not trivially short.
    Never for attachment messages or long pastes (keywords inside pasted material are not a lookup request)."""
    t = (text or '').strip()
    if has_attachments or len(t) > LONG_PASTE_CHARS:
        return False
    return len(t) >= 12 and bool(_LOOKUP_RE.search(t))


def looks_quoted(answer):
    """The answer quotes several lines (dialogue/quotes) -> should be grounded."""
    return len(_QUOTE_RE.findall(answer or '')) >= 3


def month_key(now=None):
    return (now or dt.datetime.now(PT)).strftime('%Y-%m')


class WebSearch:
    def __init__(self, mem, providers, cfg):
        self.mem, self.prov = mem, providers
        self.conf = {**DEFAULTS, **((cfg or {}).get('web_search') or {})}
        self.fake = os.getenv('LC_WEBSEARCH_FAKE') == '1'  # tests: canned result, no HTTP, still counted (in the test DB)
        mem.db.executescript('''CREATE TABLE IF NOT EXISTS grounding_log(id INTEGER PRIMARY KEY, ts REAL, month TEXT, day TEXT,
            conv TEXT, agent TEXT, model TEXT, query TEXT, queries INTEGER, ok INTEGER, err TEXT);
            CREATE INDEX IF NOT EXISTS grounding_month ON grounding_log(month);''')
        mem._addcol('grounding_log', 'ctx TEXT')

    # ---- quota
    def cap(self):
        return int(self.conf['monthly_free'] * float(self.conf['stop_ratio']))

    def usage(self):
        now = dt.datetime.now(PT)
        q = self.mem.q
        used = q('SELECT COALESCE(SUM(queries),0) AS n, COUNT(*) AS c FROM grounding_log WHERE month=?', (month_key(now),))[0]
        day = q('SELECT COALESCE(SUM(queries),0) AS n FROM grounding_log WHERE day=?', (now.strftime('%Y-%m-%d'),))[0]['n']
        cap = self.cap()
        return {'month': month_key(now), 'used_queries': used['n'], 'calls': used['c'], 'cap': cap,
                'free_allowance': self.conf['monthly_free'], 'remaining': max(0, cap - used['n']),
                'today': day, 'daily_cap': self.conf['daily_cap']}

    def _log(self, conv, agent, model, query, n, ok, err='', ctx=''):
        now = dt.datetime.now(PT)
        self.mem.x('INSERT INTO grounding_log(ts,month,day,conv,agent,model,query,queries,ok,err,ctx) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   (time.time(), month_key(now), now.strftime('%Y-%m-%d'), conv, agent, model, query[:300], int(n), int(ok), err[:200], ctx or None))

    # ---- call
    async def _call(self, model, key, query):
        body = {'contents': [{'role': 'user', 'parts': [{'text': query}]}], 'tools': [{'google_search': {}}],
                'systemInstruction': {'parts': [{'text': 'Answer briefly (max ~8 sentences) from Google Search results, in the '
                                                 'language of the question. Include concrete facts, dates and numbers.'}]},
                'generationConfig': {'maxOutputTokens': 1200}}
        async with self.prov.http.post(f'{NATIVE}/models/{model}:generateContent', json=body,
                                       headers={'x-goog-api-key': key, 'Content-Type': 'application/json'},
                                       timeout=aiohttp.ClientTimeout(total=60)) as r:
            raw = await r.text()
            if r.status != 200:
                raw = raw.replace(key, '***') if key else raw
                print('WEBSEARCH HTTP', r.status, raw[:400].replace('\n', ' '), flush=True)  # -> data/web.log only
                raise RuntimeError(f'search API HTTP {r.status}')
            return json.loads(raw)

    @staticmethod
    def _parse(data, max_sources):
        cand = (data.get('candidates') or [{}])[0]
        text = ''.join(p.get('text', '') for p in (cand.get('content') or {}).get('parts') or [] if not p.get('thought'))
        gm = cand.get('groundingMetadata') or {}
        queries = sorted({q.strip() for q in gm.get('webSearchQueries') or [] if q and q.strip()})
        srcs, seen = [], set()
        for ch in gm.get('groundingChunks') or []:
            w = ch.get('web') or {}
            if w.get('uri') and w['uri'] not in seen:
                seen.add(w['uri'])
                srcs.append({'title': w.get('title') or '', 'url': w['uri']})
        um = data.get('usageMetadata') or {}
        return text.strip(), srcs[:max_sources], queries, um

    async def _resolve(self, srcs):
        """Google returns vertexaisearch grounding-redirect URLs; read the Location header (no body fetched) to cite the real page."""
        import asyncio

        async def one(s):
            if 'grounding-api-redirect' not in s['url']:
                return
            try:
                async with self.prov.http.get(s['url'], allow_redirects=False, timeout=aiohttp.ClientTimeout(total=4)) as r:
                    loc = r.headers.get('Location') or ''
                    if loc.startswith(('https://', 'http://')):
                        s['url'] = loc
            except Exception:
                pass
        await asyncio.gather(*(one(s) for s in srcs))
        return srcs

    async def search(self, query, conv='', agent='', ctx=''):
        query = (query or '').strip()[:500]
        c = self.conf
        if not c.get('enabled', True):
            return {'error': 'web_search is disabled'}
        if not query:
            return {'error': 'empty query'}
        u = self.usage()
        if u['used_queries'] + int(c['reserve']) > u['cap']:
            return {'error': f"monthly web search quota reached ({u['used_queries']}/{u['cap']} queries, stop at "
                             f"{int(float(c['stop_ratio']) * 100)}% of the {c['monthly_free']} free). Answer without search.",
                    'quota': u}
        if u['today'] + int(c['reserve']) > int(c['daily_cap']):
            return {'error': f"daily web search cap reached ({u['today']}/{c['daily_cap']}). Try again tomorrow (Pacific).", 'quota': u}
        if self.fake:
            text, srcs, qs = f'[fake web result for: {query}]', [{'title': 'example.com', 'url': 'https://example.com/'}], [query]
            self._log(conv, agent, 'fake', query, len(qs), True, ctx=ctx)
            return {'answer': text, 'sources': srcs, 'queries': qs, 'quota': self._q()}
        r = self.prov._row('gemini')
        key = self.prov._key(r) if r and r['enabled'] else ''
        if not key:
            return {'error': 'no Gemini API key for web_search'}
        if r['budget_usd'] is not None and self.prov.month_cost('gemini') >= r['budget_usd']:
            return {'error': 'Gemini monthly budget reached'}
        errs = []
        for model in c['models']:
            t0 = time.perf_counter()
            try:
                data = await self._call(model, key, query)
            except Exception as e:
                msg = str(e)[:120]
                errs.append(f'{model}: {msg}')
                self.prov.log('gemini', model, 0, 0, round((time.perf_counter() - t0) * 1000), False, msg, purpose='web_search')
                continue
            text, srcs, qs, um = self._parse(data, int(c['max_sources']))
            await self._resolve(srcs)
            tin = um.get('promptTokenCount') or 0
            tout = (um.get('candidatesTokenCount') or 0) + (um.get('thoughtsTokenCount') or 0)
            cost = self.prov.log('gemini', model, tin, tout, round((time.perf_counter() - t0) * 1000), True, purpose='web_search')
            self._log(conv, agent, model, query, len(qs), True, ctx=ctx)
            out = {'answer': text[:int(c['max_answer_chars'])] or '(no answer text)', 'sources': srcs, 'queries': qs,
                   'model': model, 'cost_usd': round(cost, 6), 'quota': self._q()}
            if not qs:
                out['note'] = 'model answered without searching (not grounded, not billed as a search)'
            return out
        self._log(conv, agent, ','.join(c['models']), query, 0, False, ' | '.join(errs), ctx=ctx)
        return {'error': 'web search failed: ' + ' | '.join(errs)[:300]}

    def _q(self):
        u = self.usage()
        return {'used': u['used_queries'], 'remaining': u['remaining'], 'cap': u['cap'], 'month': u['month']}
