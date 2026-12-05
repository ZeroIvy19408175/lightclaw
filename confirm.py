"""Explicit-confirmation gate for risky tool actions (added 2026-12-05: browser / gmail / github_write).

A risky action (payment / booking / final submit / password entry in the browser, sending mail, merging or deleting on GitHub,
any write after the turn read untrusted content) never runs in the turn that asked for it. Instead the tool returns
needs_confirm + a short confirm_id and a one-line summary of exactly what would happen. It runs only when ALL of these hold:
  - a LATER turn: the pending entry was created while an earlier user message was current (the model cannot self-confirm),
  - that later turn is the operator herself in the LightClaw web chat (trusted owner turn; never workers, automations, Discord, iMessage),
  - her new message reads as a plain yes (ㅇㅇ / 확인 / 보내 / 진행 / ok ...) and carries no no/stop/cancel words,
  - the call passes the same confirm_id and the action fingerprint (tool + target + content) is unchanged,
  - within TTL seconds. A confirmation is single use.
Pending entries live in memory only (a restart forgets them = fail closed)."""
import hashlib, json, re, secrets, time
from dataclasses import dataclass

TTL = 1800
MAX_PENDING = 20

_YES = re.compile(r'ㅇㅇ|ㅇㅋ|ㅇㅎ|^\s*(응|웅|어|네|넵|넹|예|그래|좋아|ㄱ+|고고|go)\b|응\s*$|네\s*$|진행|보내|승인|컨펌|해도\s*(돼|됨|좋아)|그렇게\s*해|'
                  r'확인(?!\s*(해\s*(줘|봐|주|볼)|좀|부탁))|맞아|ok(ay)?\b|오케이|yes\b|yep\b|confirm|go ahead|send it|do it|proceed', re.I)
_NO = re.compile(r'아니|안\s*돼|안돼|하지\s*마|말고|취소|멈춰|중지|그만|잠깐|기다려|보류|보내지|하지말|\bno\b|\bnope\b|cancel|stop|don\'?t|wait|hold', re.I)


def is_yes(text):
    t = (text or '').strip()
    if not t or len(t) > 200:
        return False
    return bool(_YES.search(t)) and not _NO.search(t)


@dataclass
class Turn:
    """The user message currently being answered. owner = the operator typing in the LightClaw web UI (trusted, not a guest)."""
    conv: str
    mid: int
    text: str
    owner: bool = False


def fingerprint(tool, key):
    return hashlib.sha256((tool + '\x00' + json.dumps(key, ensure_ascii=False, sort_keys=True, default=str)).encode()).hexdigest()[:24]


NOTE = ("NOTHING WAS DONE. This action needs the operator's explicit OK in her NEXT message. Show her exactly what will happen (the 'action' text, "
        "including recipients/target/content), ask her to reply with a plain yes (예: ㅇㅇ / 확인 / 보내 / 진행), and stop. After she confirms, "
        "call the same tool again with the SAME arguments plus confirm=\"{cid}\". Never claim it was done before a tool result says so.")


class Gate:
    def __init__(self, ttl=TTL):
        self.ttl, self.pending = ttl, {}  # conv -> {cid: {...}}

    def _gc(self, conv):
        now = time.time()
        p = self.pending.setdefault(conv, {})
        for k in [k for k, v in p.items() if now - v['ts'] > self.ttl]:
            p.pop(k, None)
        while len(p) > MAX_PENDING:
            p.pop(next(iter(p)))
        return p

    def check(self, turn, tool, key, summary, confirm_id=None, why='risky'):
        """-> None when the action may run now (confirmation consumed), else a result dict to return instead (nothing ran)."""
        summary = str(summary)[:600]
        if turn is None or not turn.owner:
            return {'error': f'{tool}: "{summary}" needs the operator\'s explicit confirmation in the LightClaw web chat; it cannot run in this '
                             f'context (background worker / automation / Discord / iMessage). Nothing was done.', 'needs_confirm': True}
        fp = fingerprint(tool, key)
        p = self._gc(turn.conv)
        cid = str(confirm_id or '').strip()
        hit = p.get(cid) if cid else None
        if hit and hit['fp'] == fp and hit['mid'] < turn.mid and is_yes(turn.text):
            p.pop(cid, None)
            return None
        old = next((k for k, v in p.items() if v['fp'] == fp), None)
        if old:
            p.pop(old)
        new = secrets.token_hex(3)
        p[new] = {'fp': fp, 'mid': turn.mid, 'ts': time.time(), 'tool': tool, 'summary': summary}
        res = {'needs_confirm': True, 'confirm_id': new, 'action': summary, 'reason': why, 'note': NOTE.format(cid=new)}
        if hit and hit['fp'] != fp:
            res['mismatch'] = 'the arguments changed since the confirmation request, so a new confirmation is needed'
        elif hit and hit['mid'] >= turn.mid:
            res['mismatch'] = 'a confirmation must come from the operator in a new message, not from the same turn'
        elif hit:
            res['mismatch'] = "the operator's latest message is not a plain yes"
        return res
