"""Proactive outreach: deliver automation/worker results to web (inbox), Discord (DM/channel) or iMessage.
Outbox table + delivery loop with a global rate limit and KST quiet hours (non-web messages wait until quiet hours end)."""
import asyncio, datetime as dt, time
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Seoul')
DEFAULT = {'enabled': True, 'quiet_start': '23:30', 'quiet_end': '08:00', 'rate_per_hour': 6}


def parse_target(t, agents=None):
    """web | discord:<agent>:dm:<user_id> | discord:<agent>:ch:<channel_id> | imessage:<handle>"""
    t = (t or 'web').strip()
    if agents is not None and t.startswith('discord:') and t.split(':')[1:2] and t.split(':')[1] not in agents:
        raise ValueError(f"unknown agent in target: {t.split(':')[1]}")
    if t == 'web':
        return {'kind': 'web'}
    p = t.split(':')
    if p[0] == 'discord' and len(p) == 4 and p[2] in ('dm', 'ch') and p[3].isdigit():
        return {'kind': 'discord', 'agent': p[1], 'mode': p[2], 'id': int(p[3])}
    if p[0] == 'imessage' and len(p) >= 2 and ':'.join(p[1:]).strip():
        return {'kind': 'imessage', 'handle': ':'.join(p[1:]).strip()}
    raise ValueError('target must be web | discord:<agent>:dm:<user_id> | discord:<agent>:ch:<channel_id> | imessage:<handle>')


class Outreach:
    def __init__(self, mem):
        self.mem = mem
        self.discord = None   # DiscordManager
        self.imessage = None  # BlueBubbles
        self.task = None
        self.agents = None    # set by web.on_start for target validation

    def conf(self):
        c = dict(DEFAULT); c.update(self.mem.get('outreach', {}) or {}); return c

    def quiet_until(self, now=None):
        c = self.conf()
        now_dt = dt.datetime.fromtimestamp(now or time.time(), TZ)
        try:
            (sh, sm), (eh, em) = [map(int, c[k].split(':')) for k in ('quiet_start', 'quiet_end')]
        except Exception:
            return None
        start = now_dt.replace(hour=sh, minute=sm, second=0, microsecond=0)
        end = now_dt.replace(hour=eh, minute=em, second=0, microsecond=0)
        if start == end:
            return None
        if start < end:
            return end.timestamp() if start <= now_dt < end else None
        # wraps midnight
        if now_dt >= start:
            return (end + dt.timedelta(days=1)).timestamp()
        if now_dt < end:
            return end.timestamp()
        return None

    def enqueue(self, target, text, source=''):
        parse_target(target, self.agents)
        if target == 'web':
            return None
        after = self.quiet_until() or 0
        with self.mem.db:
            cur = self.mem.db.execute('INSERT INTO outbox(ts,target,text,status,deliver_after,source) VALUES (?,?,?,?,?,?)',
                                      (time.time(), target, text[:4000], 'queued', after, source))
        return cur.lastrowid

    def start(self):
        self.task = asyncio.create_task(self.loop())

    async def loop(self):
        while True:
            try:
                await self.tick()
            except Exception:
                pass
            await asyncio.sleep(10)

    async def tick(self):
        c = self.conf()
        if not c.get('enabled', True):
            return
        sent_hour = self.mem.q("SELECT COUNT(*) AS n FROM outbox WHERE status='sent' AND ts_sent>?", (time.time() - 3600,))[0]['n'] \
            if self._has_ts_sent() else 0
        budget = max(0, int(c.get('rate_per_hour', 6)) - sent_hour)
        q = self.quiet_until()
        for m in self.mem.q("SELECT * FROM outbox WHERE status='queued' AND deliver_after<=? ORDER BY id LIMIT ?", (time.time(), budget)):
            if q:  # entered quiet hours after enqueue
                self.mem.x('UPDATE outbox SET deliver_after=? WHERE id=?', (q, m['id'])); continue
            await self.deliver(m)

    def _has_ts_sent(self):
        if not hasattr(self, '_tsc'):
            self.mem._addcol('outbox', 'ts_sent REAL'); self._tsc = True
        return True

    async def deliver(self, m):
        try:
            t = parse_target(m['target'])
            if t['kind'] == 'discord':
                if not self.discord:
                    raise RuntimeError('discord not configured')
                await self.discord.send(t['agent'], t['mode'], t['id'], m['text'])
            elif t['kind'] == 'imessage':
                if not self.imessage:
                    raise RuntimeError('imessage not configured')
                await self.imessage.send_text(t['handle'], m['text'])
            self._has_ts_sent()
            self.mem.x("UPDATE outbox SET status='sent', ts_sent=?, attempts=attempts+1, err=NULL WHERE id=?", (time.time(), m['id']))
        except Exception as e:
            att = (m['attempts'] or 0) + 1
            st = 'failed' if att >= 5 else 'queued'
            self.mem.x('UPDATE outbox SET status=?, attempts=?, err=?, deliver_after=? WHERE id=?',
                       (st, att, f'{type(e).__name__}: {str(e)[:150]}', time.time() + 60 * att * att, m['id']))
