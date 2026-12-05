"""iMessage via a BlueBubbles server (on a private Mac). Outbound: REST API. Inbound: BlueBubbles webhook ->
POST /hooks/bluebubbles?secret=... (shared secret, constant-time compare). Only allow-listed handles are answered,
each mapped to an agent. Server password + webhook secret are stored encrypted (integration id "imessage")."""
import asyncio, hmac, json, time, uuid
import aiohttp

IID = 'imessage'


class BlueBubbles:
    def __init__(self, mem, brain, integ, http):
        self.mem, self.brain, self.integ, self.http = mem, brain, integ, http
        self.bg = set()

    def seed(self):
        self.integ.ensure(IID, 'imessage')

    def cfg(self):
        return self.integ.public(self.integ._row(IID))

    def _url(self, path):
        c = self.cfg()['config']
        base = (c.get('server_url') or '').rstrip('/')
        if not base.startswith(('http://', 'https://')):
            raise RuntimeError('BlueBubbles server_url not set')
        return base + path

    async def ping(self):
        t0 = time.perf_counter()
        try:
            async with self.http.get(self._url('/api/v1/ping'), params={'password': self.integ.secret(IID)},
                                     timeout=aiohttp.ClientTimeout(total=8)) as r:
                ms = round((time.perf_counter() - t0) * 1000)
                return {'ok': r.status == 200, 'ms': ms, 'detail': f'HTTP {r.status}'}
        except Exception as e:
            return {'ok': False, 'ms': round((time.perf_counter() - t0) * 1000), 'detail': type(e).__name__}

    async def send_text(self, handle, text, chat_guid=None):
        c = self.cfg()
        if not c['enabled']:
            raise RuntimeError('imessage integration disabled')
        guid = chat_guid or (handle if ';' in handle else f'iMessage;-;{handle}')
        body = {'chatGuid': guid, 'tempGuid': 'lc-' + uuid.uuid4().hex, 'message': text[:5000],
                'method': c['config'].get('method') or 'apple-script'}
        try:
            async with self.http.post(self._url('/api/v1/message/text'), params={'password': self.integ.secret(IID)}, json=body,
                                      timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status != 200:
                    raise RuntimeError(f'BlueBubbles HTTP {r.status}')
                return True
        except aiohttp.ClientError as e:  # never surface the URL (it carries the password as a query param)
            raise RuntimeError(f'BlueBubbles unreachable ({type(e).__name__})') from None

    def check_secret(self, given):
        want = self.integ.secret(IID, 'secret2')
        return bool(want) and hmac.compare_digest((given or '').encode(), want.encode())

    def route(self, handle):
        handles = {k.strip().lower(): v for k, v in (self.cfg()['config'].get('handles') or {}).items()}
        agent = handles.get((handle or '').strip().lower())
        return agent if agent in self.brain.agents else None

    def accept(self, payload):
        """Webhook payload -> schedule a reply. Returns a short reason string (for logs/tests)."""
        if not self.cfg()['enabled']:
            return 'disabled'
        if payload.get('type') != 'new-message':
            return 'ignored type'
        d = payload.get('data') or {}
        if d.get('isFromMe'):
            return 'from me'
        handle = ((d.get('handle') or {}).get('address') or '').strip()
        text = (d.get('text') or '').strip()
        agent = self.route(handle)
        if not agent:
            self.integ.set_status(IID, f'ignored message from non-allowlisted handle at {time.strftime("%H:%M")}')
            return 'not allowlisted'
        if not text:
            return 'empty'
        chat_guid = ((d.get('chats') or [{}])[0] or {}).get('guid')
        t = asyncio.create_task(self._reply(handle, agent, text, chat_guid, time.perf_counter()))
        self.bg.add(t); t.add_done_callback(self.bg.discard)
        return 'accepted'

    async def _reply(self, handle, agent, text, chat_guid, t0):
        key = 'imessage'
        r = self.mem.q('SELECT conv FROM links WHERE kind=? AND ext=?', (key, handle.lower()))
        conv = r[0]['conv'] if r and self.mem.conv_get(r[0]['conv']) else None
        if not conv:
            conv = self.mem.conv_create(f'📱 iMessage {handle}'[:80], agent)['id']
            self.mem.x('INSERT OR REPLACE INTO links VALUES (?,?,?)', (key, handle.lower(), conv))
        try:
            answer, stats = await self.brain.run_turn(conv, agent, text, model_override=self.cfg()['config'].get('model') or None, unread=True,
                                                     ctx='imessage')
            await self.send_text(handle, answer.strip() or '…', chat_guid)
            ms = round((time.perf_counter() - t0) * 1000)
            self.integ.set_status(IID, f'last reply {ms} ms after webhook (first token {stats.get("first_ms")} ms) at {time.strftime("%H:%M:%S")}')
        except Exception as e:
            self.integ.set_status(IID, f'reply error: {type(e).__name__}: {str(e)[:120]}')
