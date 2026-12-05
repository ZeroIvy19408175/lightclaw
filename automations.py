"""Automations: scheduled prompts run by an in-process scheduler, posted as proactive (unread) messages."""
import asyncio, datetime as dt, time, uuid
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Seoul')


def next_run(every_sec, at_hhmm, now=None):
    now = now or time.time()
    if at_hhmm:  # daily at HH:MM Seoul time
        h, m = map(int, at_hhmm.split(':'))
        d = dt.datetime.fromtimestamp(now, TZ).replace(hour=h, minute=m, second=0, microsecond=0)
        if d.timestamp() <= now:
            d += dt.timedelta(days=1)
        return d.timestamp()
    return now + max(60, int(every_sec or 3600))


class Scheduler:
    def __init__(self, mem, brain, outreach=None):
        self.mem, self.brain, self.task, self.outreach = mem, brain, None, outreach
        self.running = set()
        self.last_memo = 0.0

    def add(self, name, agent, prompt, every_sec=None, at_hhmm=None, conv=None, model=None, target=None):
        if agent not in self.brain.agents:
            raise ValueError('unknown agent')
        if target:
            from outreach import parse_target
            parse_target(target, self.brain.agents)
        if at_hhmm:
            h, m = map(int, at_hhmm.split(':'))
            assert 0 <= h < 24 and 0 <= m < 60
        aid = uuid.uuid4().hex[:8]
        self.mem.x('INSERT INTO automations(id,name,agent,conv,prompt,every_sec,at_hhmm,enabled,model,last_run,next_run,last_status,target) '
                   'VALUES (?,?,?,?,?,?,?,1,?,NULL,?,NULL,?)',
                   (aid, name[:80], agent, conv, prompt[:4000], every_sec, at_hhmm, model, next_run(every_sec, at_hhmm), target or 'web'))
        return self.mem.q('SELECT * FROM automations WHERE id=?', (aid,))[0]

    def list(self):
        return self.mem.q('SELECT * FROM automations ORDER BY name')

    def start(self):
        self.task = asyncio.create_task(self.loop())

    async def loop(self):
        while True:
            try:
                for a in self.mem.q('SELECT * FROM automations WHERE enabled=1 AND next_run<=?', (time.time(),)):
                    self.fire(a)
                mc = self.mem.get('memory', {}) or {}
                if mc.get('auto', True) and time.time() - self.last_memo > 300:
                    self.last_memo = time.time()
                    asyncio.create_task(self.brain.consolidate_idle(int(mc.get('idle_sec', 900)), int(mc.get('min_new', 6))))
            except Exception:
                pass
            await asyncio.sleep(15)

    def fire(self, a):
        if a['id'] in self.running:
            return
        self.mem.x('UPDATE automations SET next_run=? WHERE id=?', (next_run(a['every_sec'], a['at_hhmm']), a['id']))
        self.running.add(a['id'])
        asyncio.create_task(self._run(a))

    async def _run(self, a):
        conv = a['conv']
        try:
            if not conv or not self.mem.conv_get(conv):
                conv = self.mem.conv_create('⏰ ' + a['name'], a['agent'])['id']
                self.mem.x('UPDATE automations SET conv=? WHERE id=?', (conv, a['id']))
            answer, _ = await self.brain.run_turn(conv, a['agent'], a['prompt'], model_override=a['model'],
                                                  user_kind='auto', reply_kind='auto', unread=True, ctx='automation')
            status = 'ok'
            tgt = a.get('target') or 'web'
            if tgt != 'web' and self.outreach:
                self.outreach.enqueue(tgt, f"⏰ {a['name']}\n{answer.strip()}", source=f"auto:{a['id']}")
                status = 'ok → queued for ' + tgt
        except Exception as e:
            status = 'error: ' + str(e)[:150]
        finally:
            self.running.discard(a['id'])
        self.mem.x('UPDATE automations SET last_run=?, last_status=? WHERE id=?', (time.time(), status, a['id']))
