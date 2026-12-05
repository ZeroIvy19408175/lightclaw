"""LLM clients + model routing. Gemini via its OpenAI-compatible endpoint; MockLLM for free testing."""
import re, asyncio, json, os, time, uuid
import aiohttp

REASONING = os.getenv('REASONING_EFFORT', 'none')
MAX_TOKENS = int(os.getenv('MAX_TOKENS', '800'))
DEBUG = os.getenv('LC_DEBUG') == '1'


class LLMError(Exception):
    """reason (L2 failover): rate_limit | server | network | auth | context_overflow | budget | other.
    retry_after = seconds from the Retry-After header (only that header is trusted for cooldowns)."""

    def __init__(self, msg='', reason='other', retry_after=None, status=None):
        super().__init__(msg)
        self.reason, self.retry_after, self.status = reason, retry_after, status


def classify_http(status, body=''):
    b = (body or '').lower()
    if status == 429:
        return 'rate_limit'
    if status in (500, 502, 503, 504, 520, 521, 522, 523, 524, 529):
        return 'server'
    if status == 408:
        return 'network'
    if status in (401, 403):
        return 'auth'
    if status in (400, 413) and any(k in b for k in ('context length', 'context_length', 'maximum context', 'too many tokens', 'exceeds the', 'token limit', 'input is too long')):
        return 'context_overflow'
    return 'other'


def parse_retry_after(v):
    try:
        x = float(str(v).strip())
        return x if 0 <= x < 3600 else None
    except (TypeError, ValueError):
        return None  # HTTP-date form is ignored


class OpenAICompatLLM:
    """Any OpenAI-compatible /chat/completions endpoint (Gemini, OpenAI, DeepSeek, OpenRouter, Llama API, custom).
    One shared aiohttp session (keep-alive) => no TLS handshake per request."""

    def __init__(self, http):
        self.http = http

    async def warm(self, base, key):
        # open the TLS connection early so the first real request skips the handshake
        try:
            async with self.http.get(base + '/models', headers={'Authorization': 'Bearer ' + key},
                                     timeout=aiohttp.ClientTimeout(total=10)) as r:
                await r.read()
        except Exception:
            pass

    async def stream(self, base, key, model, messages, tools, on_delta, gemini=False, reasoning=None, max_tokens=None, profile=None):
        """Multimodal: image parts go as image_url data URLs (OpenAI + Gemini compat); PDF parts as OpenAI `file` parts, or
        for Gemini's compat endpoint as a data: URL in image_url. If the API rejects the media with HTTP 400 (before any
        text streamed), retry once with each media part replaced by its text alternative (PDF text extract / placeholder)."""
        media = has_media(messages)
        try:
            return await self._stream(base, key, model, adapt_media(messages, gemini) if media else messages, tools, on_delta,
                                      gemini, reasoning, max_tokens, profile)
        except LLMError as e:
            if media and 'HTTP 400' in str(e):
                print('LLM media rejected, retrying with text alternatives', flush=True)
                return await self._stream(base, key, model, adapt_media(messages, gemini, degrade=True), tools, on_delta,
                                          gemini, reasoning, max_tokens, profile)
            raise

    async def _stream(self, base, key, model, messages, tools, on_delta, gemini=False, reasoning=None, max_tokens=None, profile=None):
        """profile (per provider, see providers.compat_profile): token_param ('max_tokens' | 'max_completion_tokens'),
        default_reasoning (send REASONING_EFFORT when no per-model value), keep_extra (echo Gemini extra_content)."""
        prof = profile or {'token_param': 'max_tokens', 'default_reasoning': gemini, 'keep_extra': gemini}
        if not prof.get('keep_extra'):  # Gemini-only thought_signature fields would be rejected by strict OpenAI-style APIs
            messages = [_strip_extra(m) for m in messages]
        body = {'model': model, 'messages': messages, 'stream': True, prof.get('token_param') or 'max_tokens': int(max_tokens or MAX_TOKENS),
                'stream_options': {'include_usage': True}}
        if tools:
            body['tools'] = tools
        eff = reasoning or (REASONING if prof.get('default_reasoning') else None)
        if not eff and tools and prof.get('token_param') == 'max_completion_tokens':
            eff = 'none'  # gpt-6.x: 'Function tools with reasoning_effort are not supported' unless 'none'
        if eff and eff != 'off':
            body['reasoning_effort'] = eff
        t0, first, text, calls, usage = time.perf_counter(), None, '', {}, {}
        finish = None  # last non-null finish_reason of choice 0 ('stop' | 'tool_calls' | 'length' | ...)
        async with self.http.post(base + '/chat/completions', json=body,
                                  headers={'Authorization': 'Bearer ' + key},
                                  timeout=aiohttp.ClientTimeout(total=180, sock_read=60)) as r:
            if r.status != 200:
                raw = (await r.text())[:600]
                if key and key in raw:  # paranoia: never let a key reach logs
                    raw = raw.replace(key, '***')
                print('LLM HTTP', r.status, raw.replace('\n', ' '), flush=True)  # -> data/web.log only
                raise LLMError(f'model API HTTP {r.status}', reason=classify_http(r.status, raw),
                               retry_after=parse_retry_after(r.headers.get('Retry-After')), status=r.status)
            async for raw in r.content:
                line = raw.decode('utf-8', 'replace').strip()
                if not line.startswith('data:'):
                    continue
                data = line[5:].strip()
                if data == '[DONE]':
                    break
                ev = json.loads(data)
                if ev.get('error'):
                    raise LLMError('model stream error')
                usage = ev.get('usage') or usage
                for ch in ev.get('choices', []):
                    if ch.get('finish_reason'):
                        finish = ch['finish_reason']
                    d = ch.get('delta') or {}
                    if DEBUG and d.get('tool_calls'):
                        print('LLM tool delta keys', json.dumps(d, ensure_ascii=False)[:400], flush=True)
                    if (d.get('content') or d.get('tool_calls')) and first is None:
                        first = time.perf_counter() - t0
                    if d.get('content'):
                        text += d['content']
                        if on_delta:
                            await on_delta(d['content'])
                    for i, e in enumerate(d.get('tool_calls') or []):
                        c = calls.setdefault(e.get('index', i), {'id': '', 'type': 'function', 'function': {'name': '', 'arguments': ''}})
                        c['id'] += e.get('id') or ''
                        for f in ('name', 'arguments'):
                            c['function'][f] += (e.get('function') or {}).get(f) or ''
                        if e.get('extra_content'):  # Gemini 3 thought_signature: must be echoed back on the next call
                            c['extra_content'] = e['extra_content']
        msg = {'role': 'assistant', 'content': text or None}
        if calls:
            msg['tool_calls'] = [calls[k] for k in sorted(calls)]
            for c in msg['tool_calls']:
                c['id'] = c['id'] or 'call_' + uuid.uuid4().hex[:8]
        return msg, {'finish_reason': finish,
                     'api_first_ms': round(first * 1000) if first is not None else None,
                     'api_total_ms': round((time.perf_counter() - t0) * 1000),
                     'tokens': (usage or {}).get('total_tokens', 0),
                     'in_tok': (usage or {}).get('prompt_tokens', 0), 'out_tok': (usage or {}).get('completion_tokens', 0),
                     'cached_tok': ((usage or {}).get('prompt_tokens_details') or {}).get('cached_tokens', 0) or 0}


def has_media(messages):
    return any(isinstance(m.get('content'), list) and any(p.get('type') != 'text' for p in m['content']) for m in messages)


def adapt_media(messages, gemini=False, degrade=False):
    out = []
    for m in messages:
        c = m.get('content')
        if not isinstance(c, list):
            out.append(m)
            continue
        parts = []
        for p in c:
            if p.get('type') == 'text':
                parts.append(p)
            elif degrade:
                parts.append({'type': 'text', 'text': p.get('_alt') or '[attachment omitted]'})
            else:
                q = {k: v for k, v in p.items() if k != '_alt'}
                if q['type'] == 'file' and gemini:
                    q = {'type': 'image_url', 'image_url': {'url': q['file']['file_data']}}
                parts.append(q)
        out.append(dict(m, content=parts))
    return out


def flat_messages(messages):  # mock model: plain-text view of multimodal content
    from attach import flat
    from wrapup import strip_hints  # the volatile per-round budget note is not a turn: the mock reacts to the real last message
    return [dict(m, content=flat(m['content'])) if isinstance(m.get('content'), list) else m for m in strip_hints(messages)]


def _strip_extra(m):
    if m.get('role') == 'assistant' and m.get('tool_calls') and any('extra_content' in c for c in m['tool_calls']):
        return dict(m, tool_calls=[{k: v for k, v in c.items() if k != 'extra_content'} for c in m['tool_calls']])
    return m


def _est(messages):  # rough token estimate for the mock: ~4 chars/token
    return max(1, sum(len(m.get('content') or '') for m in messages if isinstance(m.get('content') or '', str)) // 4)


class MockLLM:
    """Free fake model. Commands in the last user message:
       pin: <fact>   -> calls pin_fact        note: <title> | <body> -> save_note
       search: <q>   -> calls search_notes    spawn: <task>          -> spawn_worker
       slow          -> streams 80 words (good for Stop tests); otherwise ~25 words.
       web: <q> -> calls web_search
       tt: <date or query> -> calls school_timetable
       sh: <cmd> -> calls exec          fread: <path> -> file_read     ("needs the shell" nudge -> exec 'pwd; ls -a')
       A model whose name contains "empty" always returns an empty answer (auto-models escalation tests)."""

    async def stream(self, model, messages, tools, on_delta):
        t0 = time.perf_counter()
        last = messages[-1]
        names = {t['function']['name'] for t in tools or []}
        lastu = next((m for m in reversed(messages) if m['role'] == 'user'), {})
        lu = (lastu.get('content') or '').lower()
        sys0 = messages[0]['content'] if messages and messages[0]['role'] == 'system' else ''
        if sys0.startswith('ROUTER-CLASSIFY'):  # auto-models difficulty rating: mockhard / mockmedium / mockslow (timeout test)
            await asyncio.sleep(3 if 'mockslow' in lu else 0.01)
            word = 'hard' if 'mockhard' in lu else 'medium' if 'mockmedium' in lu else 'easy'
            return {'role': 'assistant', 'content': word}, {'api_first_ms': 10, 'api_total_ms': 10, 'tokens': 0, 'in_tok': _est(messages), 'out_tok': 1}
        if 'empty' in (model or ''):  # a mock model that always answers nothing (tests escalation on empty answers)
            await asyncio.sleep(0.01)
            return {'role': 'assistant', 'content': ''}, {'api_first_ms': None, 'api_total_ms': 10, 'tokens': 0, 'in_tok': _est(messages), 'out_tok': 0}
        if last['role'] == 'tool' and ('loop:' in lu or 'failloop:' in lu) and 'read_note' in names and 'search_notes' in names:
            nfail = sum(1 for m in messages if m['role'] == 'tool')
            call = ('read_note', {'id': f'nope{nfail}'}) if 'failloop:' in lu else ('search_notes', {'query': 'same query'})
            await asyncio.sleep(0.02)
            return ({'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call_' + uuid.uuid4().hex[:8], 'type': 'function',
                     'function': {'name': call[0], 'arguments': json.dumps(call[1])}}]},
                    {'api_first_ms': 20, 'api_total_ms': 20, 'tokens': 0, 'in_tok': _est(messages), 'out_tok': 5})
        if last['role'] == 'user' and 'Call school_timetable now' in (last['content'] or '') and 'school_timetable' in names:  # timetable nudge -> obey
            await asyncio.sleep(0.02)
            return ({'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call_' + uuid.uuid4().hex[:8], 'type': 'function',
                     'function': {'name': 'school_timetable', 'arguments': json.dumps({'date': '오늘'}, ensure_ascii=False)}}]},
                    {'api_first_ms': 20, 'api_total_ms': 20, 'tokens': 0, 'in_tok': _est(messages), 'out_tok': 5})
        if last['role'] == 'user' and 'without calling web_search' in (last['content'] or '') and 'web_search' in names:  # search nudge -> obey
            await asyncio.sleep(0.02)
            return ({'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call_' + uuid.uuid4().hex[:8], 'type': 'function',
                     'function': {'name': 'web_search', 'arguments': json.dumps({'query': (lu or 'q')[:80]}, ensure_ascii=False)}}]},
                    {'api_first_ms': 20, 'api_total_ms': 20, 'tokens': 0, 'in_tok': _est(messages), 'out_tok': 5})
        if last['role'] == 'user' and 'needs the shell' in (last['content'] or '') and 'exec' in names:  # tool-skip nudge -> obey
            await asyncio.sleep(0.02)
            return ({'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call_' + uuid.uuid4().hex[:8], 'type': 'function',
                     'function': {'name': 'exec', 'arguments': json.dumps({'command': 'pwd; ls -a'})}}]},
                    {'api_first_ms': 20, 'api_total_ms': 20, 'tokens': 0, 'in_tok': _est(messages), 'out_tok': 5})
        if last['role'] == 'user':
            u = re.sub(r'^\[현재 시각:[^\]]*\]\n\n', '', last['content'] or '')  # clock line is not part of the mock's command/echo
            low = u.lower()
            for cmd, tool, mk in (('pin:', 'pin_fact', lambda s: {'fact': s}),
                                  ('search:', 'search_notes', lambda s: {'query': s}),
                                  ('failloop:', 'read_note', lambda s: {'id': 'nope0'}),
                                  ('loop:', 'search_notes', lambda s: {'query': 'same query'}),
                                  ('spawn:', 'spawn_worker', lambda s: {'task': s}),
                                  ('sh:', 'exec', lambda s: {'command': s}),
                                  ('web:', 'web_search', lambda s: {'query': s}),
                                  ('tt:', 'school_timetable', lambda s: {'date': s or '오늘'}),
                                  ('fread:', 'file_read', lambda s: {'path': s}),
                                  ('note:', 'save_note', lambda s: {'title': s.split('|')[0].strip(), 'body': s.split('|')[-1].strip()})):
                i = low.find(cmd)
                if i >= 0 and tool in names:
                    await asyncio.sleep(0.05)
                    return ({'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call_' + uuid.uuid4().hex[:8], 'type': 'function',
                             'function': {'name': tool, 'arguments': json.dumps(mk(u[i + len(cmd):].strip()), ensure_ascii=False)}}]},
                            {'api_first_ms': 50, 'api_total_ms': 50, 'tokens': 0, 'in_tok': _est(messages), 'out_tok': 10})
            n = 80 if 'slow' in low else 25
            sys_ = messages[0]['content'] if messages and messages[0]['role'] == 'system' else ''
            words = (f'[mock reply; model {model}; system {len(sys_)} chars, {len(messages)} msgs] you said: {u[:80]} ' +
                     ' '.join(f'w{i}' for i in range(n))).split(' ')
        else:  # after a tool result
            words = ('[mock] tool result: ' + (last.get('content') or '')[:200]).split(' ')
        out, first = '', None
        for w in words:
            await asyncio.sleep(0.08)
            first = first if first is not None else time.perf_counter() - t0
            out += w + ' '
            if on_delta:
                await on_delta(w + ' ')
        return {'role': 'assistant', 'content': out.strip()}, {'api_first_ms': round(first * 1000), 'api_total_ms': round((time.perf_counter() - t0) * 1000),
                                                               'tokens': 0, 'in_tok': _est(messages), 'out_tok': max(1, len(out) // 4)}


def route_model(cfg, agent_cfg, text, override=None, available=()):
    """Model routing hook -> "provider/model". Order: explicit override > agent's model > rules > default.
    Rules live in agents.json -> routing (values are provider/model refs). `available` = enabled models."""
    if override and override != 'auto' and (override in available or override == 'mock'):
        return override
    if agent_cfg.get('model'):
        return agent_cfg['model']
    r = cfg.get('routing', {})
    t = text or ''
    if r.get('long') and len(t) > int(r.get('long_chars', 4000)):
        return r['long']
    if r.get('hard') and any(k in t.lower() for k in r.get('hard_keywords', [])):
        return r['hard']
    return cfg.get('default_model', 'gemini/gemini-3.1-flash-lite')
