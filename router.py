"""Auto model routing ("auto models"): pick one of four tiers per turn: low -> mid -> pro -> max (since 2026-11-22).
Each tier = an ordered model list (first = the model the operator picked in Settings > Routing / PUT /api/tiers, rest = fallbacks).
low = small talk/simple, mid = normal, pro = hard reasoning/coding, max = only on explicit request ("max 모드", "/max", a
tier:max pick) or as the escalation step after pro fails. Guests never get max. Old names lite/flash map to low/mid.

Order of decision (first match wins):
  explicit chain (API) > model picked in the UI for this request > per-agent mode (settings "agent_models",
  then agents.json agents.<name>.model) > auto.
Auto = cheap rules first (pure string checks, ~0 ms). Only when the rules say "ambiguous" the low model is asked
for a one-word difficulty rating with a tight timeout (falls back to low). The chosen tier's model comes first,
then the higher tiers (escalation on error / empty answer / guardrail halt), then lower tiers as a last resort.
Config = agents.json "routing", overridden by the UI (settings key "routing"). Decisions go to routing_log."""
import asyncio, hashlib, re, time

TIER_ORDER = ('low', 'mid', 'pro', 'max')
LEGACY = {'lite': 'low', 'flash': 'mid', 'fast': 'low', 'standard': 'mid', 'code': 'mid', 'strong': 'pro'}  # old tier names
GUEST_TIERS = ('low', 'mid', 'pro')  # guests: no max (cost)

DEFAULT = {
    # low: gpt-6-luna first (cheapest), Gemini flash-lite right after it as the fallback on errors (since 2026-11-22)
    'tiers': {'low': ['openai/gpt-6-luna', 'gemini/gemini-3.1-flash-lite'], 'mid': ['gemini/gemini-3.8-flash'],
              'pro': ['gemini/gemini-3.1-pro-preview'], 'max': ['gemini/gemini-3.1-pro-preview']},
    # per-model request options: thinking models need a reasoning budget and room for thinking tokens
    'model_opts': {'gemini/gemini-3.8-flash': {'reasoning_effort': 'low', 'max_tokens': 4000},
                   'gemini/gemini-3-flash-preview': {'reasoning_effort': 'low', 'max_tokens': 4000},
                   'gemini/gemini-3.1-pro-preview': {'reasoning_effort': 'low', 'max_tokens': 8000},
                   'gemini/gemini-pro-latest': {'reasoning_effort': 'low', 'max_tokens': 8000},
                   'openai/gpt-6-luna': {'reasoning_effort': 'none', 'max_tokens': 1500}},
    'fallback': [],
    'cheap': 'gemini/gemini-3.1-flash-lite',
    'short_chars': 80, 'ambiguous_chars': 600, 'long_chars': 2500, 'very_long_chars': 12000,
    'classifier': {'enabled': True, 'timeout_ms': 1500, 'model': ''},  # '' = first low model
    # explicit max request (owner/admin only; guests get pro). Matched case-insensitively as substrings.
    'max_keywords': ['max 모드', '맥스 모드', '/max', '최고 모델', '최상위 모델', 'max tier', 'use max', 'max model'],
    'pro_keywords': ['증명', '아키텍처', '수학적으로', '엄밀', '깊게 생각', '깊이 생각', '단계별로 자세히', '아키텍처 설계', '시스템 설계', '최적해', '시간복잡도',
                     '복잡도 분석', '트레이드오프', '알고리즘을 설계', 'prove', 'proof', 'derive', 'rigorous', 'think hard', 'think carefully',
                     'step by step', 'deep dive', 'system design', 'architecture', 'time complexity', 'trade-off', 'tradeoff', 'optimal'],
    'flash_keywords': ['분석', '비교', '설계', '계획', '전략', '왜 그런', '원리', '구현', '리팩터', '리팩토링', '디버그', '디버깅', '버그', '코드', '에러',
                       '오류', '함수', '쿼리', '스크립트', '계산', '수식', '방정식', '확률', '번역', '요약', '정리해', '장단점', '추천해', '설명해',
                       'analyze', 'analysis', 'compare', 'design', 'plan', 'strategy', 'explain', 'implement', 'refactor', 'debug', 'bug', 'code',
                       'error', 'function', 'query', 'script', 'calculate', 'equation', 'probability', 'translate', 'summarize', 'pros and cons'],
    # multi-step / act-on-it requests: one hit in a longer message, or two hits anywhere -> mid (a model that keeps working through
    # several tool rounds instead of answering after the first one). Single-lookup chat (급식, 날씨, 한 줄 질문) stays low.
    'agentic_keywords': ['조사해', '조사하', '알아보고', '알아봐서', '찾아보고', '찾아서', '확인하고', '확인해서', '조회하고', '정리해서', '비교해서', '점검', '진단',
                         '고쳐', '수정해', '배포', '재시작', '설치해', '구현해', '만들어줘', '만들어 줘', '다 조회', '전부', '하고 나서', '한 다음', '다음에', '알아서',
                         'investigate', 'look into', 'find out', 'set up', 'fix ', 'deploy', 'install', 'and then', 'check all', 'figure out'],
    'tool_keywords': ['기억해', '외워', '메모해', '노트', '찾아봐', '검색', '백그라운드', '워커', 'remember', 'pin', 'note', 'search', 'worker'],
    'lite_patterns': ['^(안녕|하이|ㅎㅇ|고마워|감사|ㅇㅋ|ok|okay|thanks|thank you|hi|hello|hey|좋아|응|네|ㄱㄱ)[!.~ ]*$'],
}
CODE_RE = re.compile(r'```|^\s*(def|class|import|from|const|let|function|SELECT|#include)\s|[{};]\s*$|Traceback \(most recent|\w+Error:|^\s*\$ \w', re.M)
MATH_RE = re.compile(r'\d\s*[\^*/×÷]\s*\d|[∫∑√≤≥≠∞]|\b(lim|log|sin|cos|dx|dy)\b|\d+\s*[+\-]\s*\d+\s*=|[a-z]\^\d')
WORDPROB_RE = re.compile(r'(how (far|many|much|long|fast)|what is the probability|몇 (개|명|번|km|시간|분)|얼마나|확률|며칠)', re.I)
CLASSIFY_SYS = ('ROUTER-CLASSIFY. You route chat requests to models. Rate how much reasoning a strong answer to the user message needs. '
                'easy = small talk, simple facts, short rewrites, everyday advice. medium = explanations, light code, planning, '
                'multi-step tool use, math word problems. hard = proofs, tricky puzzles or math, non-trivial algorithms/architecture, '
                'long careful analysis. Reply with exactly one word: easy, medium or hard.')


class Router:
    def __init__(self, mem, cfg, providers):
        self.mem, self.cfg, self.providers = mem, cfg, providers
        self._cls_cache = {}
        providers.model_opts = self.model_opts
        self.ensure_models()

    # ---- config
    def conf(self):
        c = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT.items()}
        for src in ((self.cfg.get('routing') or {}), (self.mem.get('routing', {}) or {})):
            for k, v in src.items():
                if k.startswith('_') or v is None:
                    continue
                if k == 'tiers' and isinstance(v, dict):
                    v = self.norm_tiers(v)
                if k in ('tiers', 'model_opts', 'classifier') and isinstance(v, dict):
                    c[k] = {**c[k], **v}
                else:
                    c[k] = v
        c['tiers'] = {t: list(c['tiers'].get(t) or []) for t in TIER_ORDER}
        return c

    @staticmethod
    def norm_tiers(v):
        """{lite/flash/low/...: str|list} -> {low|mid|pro|max: list}. New names win over legacy ones."""
        out = {}
        for k, refs in v.items():
            t = LEGACY.get(k, k)
            if t not in TIER_ORDER:
                continue
            refs = [refs] if isinstance(refs, str) else list(refs or [])
            if k in TIER_ORDER or t not in out:
                out[t] = [r for r in refs if r]
        return out

    def model_opts(self, ref):
        return (self.conf().get('model_opts') or {}).get(ref) or {}

    def agent_mode(self, agent, agent_cfg=None):
        m = (self.mem.get('agent_models', {}) or {}).get(agent) if agent else None
        if m:
            return m
        return (agent_cfg or {}).get('model') or 'auto'

    @staticmethod
    def apply_floor(tier, reason, agent_cfg, guest=False):
        """agents.<name>.min_tier: auto routing never goes below this tier for that agent (max is never a floor)."""
        f = LEGACY.get((agent_cfg or {}).get('min_tier') or '', (agent_cfg or {}).get('min_tier') or '')
        if f not in ('low', 'mid', 'pro') or tier not in TIER_ORDER:
            return tier, reason
        if TIER_ORDER.index(tier) < TIER_ORDER.index(f):
            return f, reason + f' -> agent floor {f}'
        return tier, reason

    def ensure_models(self):
        """Tier models of a provider (e.g. gemini) must be in its model list so models()/the picker know them."""
        try:
            import json
            want = {}
            for refs in self.conf()['tiers'].values():
                for ref in refs:
                    if '/' in ref:
                        pid, m = ref.split('/', 1)
                        want.setdefault(pid, []).append(m)
            for pid, ms in want.items():
                r = self.providers._row(pid)
                if not r or r['type'] == 'mock':
                    continue
                have = json.loads(r['models'] or '[]')
                add = [m for m in ms if m not in have]
                if add:
                    self.mem.x('UPDATE providers SET models=? WHERE id=?', (json.dumps(have + add), pid))
                    self.providers.audit('models_add', pid, 'auto-models: ' + ','.join(add))
        except Exception as e:
            print('router ensure_models', type(e).__name__, e, flush=True)

    # ---- rules (pure string checks, no I/O)
    def classify(self, text, agent_cfg=None):
        """-> (tier, reason, ambiguous). tier in low|mid|pro|max (max only on an explicit request)."""
        c, t = self.conf(), (text or '').strip()
        low, n = t.lower(), len(t)
        has = lambda ks: [k for k in ks if k.lower() in low]
        code = bool(CODE_RE.search(t))
        math = bool(MATH_RE.search(t))
        pro, flash, tool = has(c['pro_keywords']), has(c['flash_keywords']), has(c['tool_keywords'])
        mx = has(c.get('max_keywords') or [])
        if mx:
            return 'max', f'explicit max request {mx[:2]}', False
        if any(re.match(p, low) for p in c.get('lite_patterns') or []):
            return 'low', 'small talk', False
        if n > c['very_long_chars']:
            return 'pro', f'very long input {n} chars', False
        if pro:
            return 'pro', f'hard keywords {pro[:3]}', False
        if code and (n > c['long_chars'] or len(flash) >= 4):
            return 'pro', f'code + {"long input" if n > c["long_chars"] else "heavy analysis " + str(flash[:3])}', False
        if code:
            return 'mid', 'code markers', False
        if math and (n > c['short_chars'] or flash):
            return 'mid', 'math', False
        if len(re.findall(r'\d+(?:\.\d+)?', t)) >= 2 and WORDPROB_RE.search(t):
            return 'mid', 'word problem (numbers + question)', False
        if n > c['long_chars']:
            return 'mid', f'long input {n} chars', False
        if len(flash) >= 2:
            return 'mid', f'keywords {flash[:3]}', False
        if len(tool) >= 2:
            return 'mid', f'tool-heavy {tool[:3]}', False
        agentic = has(c.get('agentic_keywords') or [])
        if agentic and (len(agentic) >= 2 or n > 40):
            return 'mid', f'multi-step {agentic[:3]}', False
        if n <= c['short_chars']:
            return 'low', f'short {n} chars' + (f', {(flash + tool)[:2]}' if flash or tool else ''), False
        if n > c['ambiguous_chars']:
            return 'mid', f'medium-long {n} chars', False
        return 'low', f'{n} chars' + (f', {(flash + tool)[:2]}' if flash or tool else '') + ' (ambiguous)', True

    # ---- optional LLM rating (only for ambiguous texts)
    async def llm_rate(self, text, c, lite_chain):
        cc = c.get('classifier') or {}
        if not cc.get('enabled', True) or not lite_chain:
            return None, 'classifier off'
        key = hashlib.sha1(text.encode()).hexdigest()
        if key in self._cls_cache:
            return self._cls_cache[key], 'cached'
        ref = cc.get('model') or lite_chain[0]
        t0 = time.perf_counter()
        try:
            msgs = [{'role': 'system', 'content': CLASSIFY_SYS}, {'role': 'user', 'content': text[:2000]}]
            msg, _ = await asyncio.wait_for(self.providers.stream_any([ref], msgs, None, None, purpose='route',
                                                                      opts={'max_tokens': 16, 'reasoning_effort': 'none'}),
                                            timeout=float(cc.get('timeout_ms', 1200)) / 1000)
            raw = (msg.get('content') or '').lower()
            word = next((w for w in ('hard', 'medium', 'easy') if w in raw), re.sub(r'[^a-z]', '', raw)[:10])
            tier = {'easy': 'low', 'medium': 'mid', 'hard': 'pro'}.get(word)
            if not tier:
                return None, f'unparsable rating {word[:10]!r}'
            if len(self._cls_cache) > 500:
                self._cls_cache.pop(next(iter(self._cls_cache)))
            self._cls_cache[key] = tier
            return tier, f'{word} in {round((time.perf_counter() - t0) * 1000)}ms'
        except asyncio.TimeoutError:
            return None, 'timeout'
        except Exception as e:
            return None, type(e).__name__

    # ---- candidates
    def _avail_filter(self, refs, avail):
        out = []
        for m in refs:
            if m not in out and (m in avail or self._bare_ok(m, avail)):
                out.append(m)
        return out

    def tier_chain(self, tier, tiers, avail, guest=False):
        """chosen tier first, then the higher tiers (escalation: ... pro -> max), then lower ones (last resort).
        Guests: max is dropped (a model that is only in max never reaches a guest chain)."""
        order_all = GUEST_TIERS if guest else TIER_ORDER
        tier = tier if tier in order_all else order_all[-1]
        i = order_all.index(tier)
        order = list(order_all[i:]) + list(reversed(order_all[:i]))
        return self._avail_filter([m for t in order for m in (tiers.get(t) or [])], avail)

    def tier_of(self, ref, tiers):
        for t in TIER_ORDER:
            if ref in (tiers.get(t) or []):
                return t
        return None

    def _mock_tiers(self, tiers_override):
        """Test hook: request-level tiers are accepted only if every model is a mock (never changes paid routing)."""
        if not isinstance(tiers_override, dict):
            return None
        t = self.norm_tiers(tiers_override)
        refs = [m for v in t.values() for m in v]
        if not refs or not all(self._is_mock(m) for m in refs):
            return None
        return t

    def candidates(self, agent_cfg, text, override=None, available=None, agent=None, tiers_override=None, guest=False):
        """Sync, rules only (ambiguous -> rule tier). -> (tier, reason, chain)."""
        d = self._decide_static(agent_cfg, text, override, available, agent, tiers_override, guest)
        return d['tier'], d['reason'], d['chain']

    def _decide_static(self, agent_cfg, text, override, available, agent, tiers_override, guest=False, prev=None):
        c = self.conf()
        avail = set(available if available is not None else self.providers.models())
        mt = self._mock_tiers(tiers_override)
        tiers = mt or c['tiers']
        d = {'mode': 'auto', 'tiers': tiers, 'ambiguous': False, 'route_by': 'rule'}
        if isinstance(override, str) and override.startswith('tier:'):  # tier picked in the UI: auto chain from that tier
            t = LEGACY.get(override[5:], override[5:])
            if t in TIER_ORDER:
                why = f'picked tier {t} in UI'
                if guest and t not in GUEST_TIERS:
                    t, why = GUEST_TIERS[-1], f'picked tier {override[5:]} -> {GUEST_TIERS[-1]} (guests: no max)'
                d.update(tier=t, reason=why, route_by='pick', chain=self.tier_chain(t, tiers, avail, guest) or self._first_paid(avail))
                return d
            override = None
        if guest and isinstance(override, str) and override and override != 'auto':
            # guests may not pin a model that is only in the max tier
            if any(override in (tiers.get(t) or []) for t in TIER_ORDER if t not in GUEST_TIERS) and \
                    not any(override in (tiers.get(t) or []) for t in GUEST_TIERS):
                override = None
        if isinstance(override, list) and override:  # explicit chain (API/debug): no implicit fallbacks
            d.update(mode='chain', tier='chain', reason='explicit model chain',
                     chain=[m for m in override if m in avail or self._bare_ok(m, avail)] or ['mock'])
            return d
        fixed, src = None, ''
        if override and override != 'auto':
            fixed, src = override, f'picked in UI: {override}'
        else:
            am = self.agent_mode(agent, agent_cfg)
            if am and am != 'auto':
                fixed, src = am, f'agent fixed model {am}'
        if fixed:
            mock_only = self._is_mock(fixed)  # testing with a mock model must never fall back to a paid one
            chain = self._avail_filter([fixed] + ([] if mock_only else list(c.get('fallback') or [])), avail)
            d.update(mode='fixed', tier='override' if override and override != 'auto' else 'agent', reason=src,
                     chain=chain or ([fixed] if mock_only else self._first_paid(avail)))
            return d
        tier, reason, amb = self.classify(text, agent_cfg)
        if tier == 'low' and prev and not reason.startswith('small talk') and len((text or '').strip()) <= c['short_chars']:
            # L3-RT: a short follow-up ("ㄱ", "r", "구현ㄱ") inherits the previous turn's tier when that was mid+ or used tools
            pt = LEGACY.get(prev.get('tier'), prev.get('tier'))
            if pt in ('mid', 'pro', 'max') or (prev.get('tools') and pt in TIER_ORDER):
                tier = 'pro' if pt == 'max' else (pt if pt in ('mid', 'pro') else 'mid')
                reason, amb = f'short follow-up inherits previous tier {tier}', False
        tier, reason = self.apply_floor(tier, reason, agent_cfg, guest)
        if guest and tier not in GUEST_TIERS:
            tier, reason = GUEST_TIERS[-1], reason + ' -> pro (guests: no max)'
        chain = self.tier_chain(tier, tiers, avail, guest)
        if not mt:
            chain = chain + [m for m in self._avail_filter(list(c.get('fallback') or []), avail) if m not in chain]
        d.update(tier=tier, reason=reason, ambiguous=amb, chain=chain or self._first_paid(avail))
        return d

    def _first_paid(self, avail):
        return [m for m in sorted(avail) if not m.startswith('mock/')][:1] or ['mock']

    async def decide(self, agent_cfg, text, override=None, available=None, agent=None, tiers_override=None, guest=False, prev=None):
        """Async: like candidates(), plus the LLM rating for ambiguous texts. Returns a dict."""
        t0 = time.perf_counter()
        d = self._decide_static(agent_cfg, text, override, available, agent, tiers_override, guest, prev)
        if d['mode'] == 'auto' and d['ambiguous']:
            avail = set(available if available is not None else self.providers.models())
            lite = self._avail_filter(d['tiers'].get('low') or [], avail)
            tier, why = await self.llm_rate(text or '', self.conf(), lite)
            d['route_by'] = 'llm' if tier else 'rule-fallback'
            if tier:
                tier, why2 = self.apply_floor(tier, '', agent_cfg, guest)
                why = why + why2
                d['tier'] = tier
                d['reason'] = d['reason'].replace(' (ambiguous)', '') + f' -> rated {why}'
                d['chain'] = self.tier_chain(tier, d['tiers'], avail, guest) or d['chain']
            else:
                d['reason'] = d['reason'].replace(' (ambiguous)', '') + f' -> rating failed ({why}), low'
        d['route_ms'] = round((time.perf_counter() - t0) * 1000, 1)
        return d

    def _is_mock(self, ref):
        try:
            return self.providers.resolve(ref)[0]['type'] == 'mock'
        except Exception:
            return False

    @staticmethod
    def _bare_ok(m, avail):
        return '/' not in m and any(a.endswith('/' + m) for a in avail)

    def cheap(self):
        c = self.conf()
        avail = self.providers.models()
        if c['cheap'] in avail:
            return c['cheap']
        lite = [m for m in c['tiers'].get('low') or [] if m in avail]
        return lite[0] if lite else (avail[0] if avail else 'mock')

    def log(self, conv, agent, tier, reason, chosen, fallback=''):
        self.mem.x('INSERT INTO routing_log(ts,conv,agent,tier,reason,chosen,fallback) VALUES (?,?,?,?,?,?,?)',
                   (time.time(), conv, agent, tier, reason[:200], chosen, fallback[:300]))
        self.mem.x('DELETE FROM routing_log WHERE id < (SELECT MAX(id) - 2000 FROM routing_log)')
