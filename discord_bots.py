"""Discord: one bot per agent on the LightClaw runtime. Token per agent lives encrypted in integrations
(id "discord:<agent>"). Replies in DMs (allowed users) and @mentions (allowed channels), streaming via message edits."""
import asyncio, re, time

EDIT_EVERY = 1.2
LIMIT = 1900
QUEUE_MAX = 6  # turns waiting per conversation (one running + this many queued)


class DiscordManager:
    def __init__(self, mem, brain, integ):
        self.mem, self.brain, self.integ = mem, brain, integ
        self.clients, self.tasks = {}, {}

    def ids(self):
        return [f'discord:{a}' for a in self.brain.agents]

    def seed(self):
        for a in self.brain.agents:
            self.integ.ensure(f'discord:{a}', 'discord', a)

    async def reload(self):
        """(Re)start bots to match the stored config."""
        for iid in list(self.tasks):
            await self.stop(iid)
        for r in self.integ.list('discord'):
            if r['enabled'] and r['secret_set'] and r['agent'] in self.brain.agents:
                self.start(r['id'], r['agent'])
            elif r['enabled'] and not r['secret_set']:
                self.integ.set_status(r['id'], 'enabled but no token')
            else:
                self.integ.set_status(r['id'], 'disabled')

    def start(self, iid, agent):
        import discord
        intents = discord.Intents.default()
        intents.message_content = True  # privileged: enable "Message Content Intent" in the developer portal
        intents.dm_messages = True
        client = discord.Client(intents=intents)
        mgr = self

        @client.event
        async def on_ready():
            mgr.integ.set_status(iid, f'connected as {client.user} ({client.user.id})')

        @client.event
        async def on_message(message):
            try:
                await mgr.handle(agent, message, client.user)
            except Exception as e:
                mgr.integ.set_status(iid, f'handler error: {type(e).__name__}')

        async def runner():
            try:
                self.integ.set_status(iid, 'connecting…')
                await client.start(self.integ.secret(iid))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.integ.set_status(iid, f'error: {type(e).__name__}: {str(e)[:100]}')
        self.clients[iid] = client
        self.tasks[iid] = asyncio.create_task(runner())

    async def stop(self, iid):
        c, t = self.clients.pop(iid, None), self.tasks.pop(iid, None)
        if c:
            try:
                await c.close()
            except Exception:
                pass
        if t:
            t.cancel()

    async def shutdown(self):
        for iid in list(self.tasks):
            await self.stop(iid)

    def allowed(self, agent, message, me):
        cfg = self.integ.public(self.integ._row(f'discord:{agent}'))['config']
        users = {str(u).strip() for u in cfg.get('allowed_users', []) if str(u).strip()}
        chans = {str(c).strip() for c in cfg.get('allowed_channels', []) if str(c).strip()}
        if message.author.bot or (me and message.author.id == me.id):
            return False
        if message.guild is None:  # DM: only allow-listed users
            return str(message.author.id) in users
        mentioned = me is not None and any(m.id == me.id for m in message.mentions)
        if not mentioned and me is not None:  # L2: a reply to one of the bot's own messages counts as addressing it
            ref = getattr(getattr(message, 'reference', None), 'resolved', None)
            mentioned = getattr(getattr(ref, 'author', None), 'id', None) == me.id
        return mentioned and str(message.channel.id) in chans and (not users or str(message.author.id) in users)

    def conv_for(self, agent, message):
        key = f'discord:{agent}'
        ext = str(message.channel.id)
        r = self.mem.q('SELECT conv FROM links WHERE kind=? AND ext=?', (key, ext))
        if r and self.mem.conv_get(r[0]['conv']):
            return r[0]['conv']
        where = 'DM' if message.guild is None else f'#{getattr(message.channel, "name", ext)}'
        cid = self.mem.conv_create(f'💬 Discord {agent} {where}'[:80], agent)['id']
        self.mem.x('INSERT OR REPLACE INTO links VALUES (?,?,?)', (key, ext, cid))
        return cid

    async def handle(self, agent, message, me):
        if not self.allowed(agent, message, me):
            return False
        text = message.content
        if me is not None:
            text = text.replace(f'<@{me.id}>', '').replace(f'<@!{me.id}>', '').strip()
        if not text:
            return False
        conv = self.conv_for(agent, message)
        if message.guild is not None:  # L2: in a shared channel the model must know who is speaking
            who = ' '.join(re.sub(r'[\[\]\n\r]', ' ', str(getattr(message.author, 'display_name', None) or getattr(message.author, 'name', None) or message.author.id)).split())[:32]
            text = f'[{who}] {text}'
        # L2: one turn at a time per conversation; messages that arrive meanwhile wait their turn in order (asyncio.Lock is FIFO)
        waiting = self.__dict__.setdefault('_waiting', {})
        if waiting.get(conv, 0) >= QUEUE_MAX:
            try:
                await message.channel.send('⏳ 앞선 요청들을 처리 중이에요. 잠시 후 다시 보내주세요.')
            except Exception:
                pass
            return True
        waiting[conv] = waiting.get(conv, 0) + 1
        try:
            async with self.__dict__.setdefault('_locks', {}).setdefault(conv, asyncio.Lock()):
                return await self._turn(agent, message, conv, text)
        finally:
            waiting[conv] -= 1

    async def _turn(self, agent, message, conv, text):
        state = {'buf': '', 'msgs': [], 'last': 0.0, 'shown': ''}
        show_tools = bool(self.integ.public(self.integ._row(f'discord:{agent}'))['config'].get('show_tool_names', False))

        async def flush(final=False):
            body = state['buf'].strip() or '…'
            chunks = [body[i:i + LIMIT] for i in range(0, len(body), LIMIT)] or ['…']
            for i, ch in enumerate(chunks):
                if i < len(state['msgs']):
                    if final or i == len(state['msgs']) - 1:
                        await state['msgs'][i].edit(content=ch)
                else:
                    state['msgs'].append(await message.channel.send(ch))
            state['last'], state['shown'] = time.monotonic(), body

        async def emit(ev, data):
            if ev == 'delta':
                state['buf'] += data
                if not state['msgs'] or time.monotonic() - state['last'] >= EDIT_EVERY:
                    await flush()
            elif ev == 'tool' and show_tools:  # L1: internal tool names are hidden unless config.show_tool_names is true
                state['buf'] += f"\n_🔧 {data['name']}_\n"
        try:
            async with _typing(message.channel):
                model = self.integ.public(self.integ._row(f'discord:{agent}'))['config'].get('model') or None
                await self.brain.run_turn(conv, agent, text, emit, model, ctx='discord')
        except Exception as e:
            state['buf'] += f'\n⚠️ {type(e).__name__}: {str(e)[:150]}'
        await flush(final=True)
        return True

    async def send(self, agent, mode, target_id, text):
        c = self.clients.get(f'discord:{agent}')
        if not c or not c.is_ready():
            raise RuntimeError(f'discord bot for {agent} not connected')
        dest = await c.fetch_user(target_id) if mode == 'dm' else (c.get_channel(target_id) or await c.fetch_channel(target_id))
        for i in range(0, len(text), LIMIT):
            await dest.send(text[i:i + LIMIT])


class _typing:
    def __init__(self, ch):
        self.ch, self.cm = ch, None

    async def __aenter__(self):
        try:
            self.cm = self.ch.typing(); await self.cm.__aenter__()
        except Exception:
            self.cm = None

    async def __aexit__(self, *a):
        if self.cm:
            try:
                await self.cm.__aexit__(*a)
            except Exception:
                pass
