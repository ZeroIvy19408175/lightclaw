"""Avatar emote tags: prompt rule, streaming tag filter, validation, fallback.

LightClaw's own implementation (not derived from Animama). The avatar module under
static/avatar/ (AGPL-3.0, separate) is only read here as *data*: its catalog.json
supplies gesture ids, names and one-line descriptions.

Wire format (first thing in a reply, hidden from the user):  [[joy 2 wave-hello]]
  emotion   one of EMOTIONS (or neutral)
  intensity 0-4  (0 = nothing to show, 4 = peak moment)
  gesture   optional catalog id, or '-' for none
"""
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(HERE, 'static', 'avatar', 'catalog.json')

EMOTIONS = (
    'admiration', 'caring', 'love', 'respect', 'confidence', 'gratitude',
    'amusement', 'excitement', 'joy', 'desire', 'curiosity', 'optimism',
    'fear', 'nervousness', 'confusion', 'anger', 'annoyance', 'disapproval',
    'disgust', 'embarrassment', 'remorse', 'disappointment', 'grief', 'sadness',
)
EMOTION_SET = frozenset(EMOTIONS) | {'neutral'}

# Gestures that fit an everyday assistant chat; tried first when the prompt budget is tight.
PRIORITY = (
    'wave-hello', 'goodbye-wave', 'right-thumbs-up', 'double-thumbs-up', 'big-circle-maru', 'big-x-batsu',
    'have-an-idea', 'thinking-chin-rest', 'thinking-head-scratch', 'palms-up-shrug', 'explain-open-palms',
    'count-on-fingers', 'presenting', 'typing-away', 'checking-phone', 'one-moment-finger', 'noted',
    'gentle-double-nod', 'gentle-head-shake', 'apology-bow', 'polite-bow', 'prayer-hands-thanks', 'celebration',
    'excited-triple-clap', 'polite-applause', 'surprise-gasp', 'mind-blown', 'double-take', 'phew-brow-wipe',
    'nervous-head-scratch', 'cover-face-and-peek', 'tehepero', 'deflated-sigh', 'tear-wipe', 'virtual-hug',
    'calm-down-pat', 'attentive-lean-in', 'right-finger-point', 'who-me', 'wait-stop-palm', 'fingers-crossed',
    'fighting-fist-pump', 'ready-lets-do-this', 'chefs-kiss', 'smug-heh', 'mild-laugh', 'hearty-laugh',
    'pout-huff', 'arms-crossed', 'big-yawn', 'stretch-break', 'zip-lips', 'shh', 'heart-hands-build',
)

TAG_RE = re.compile(
    r'\[\[\s*(?:e\s*:\s*)?([A-Za-z_]{3,20})\s*[ ,/|:]\s*(\d{1,2})'
    r'(?:\s*[ ,/|:]\s*([A-Za-z0-9_-]{1,48}|-))?\s*\]\]')
# what may still turn into a tag while streaming ("[", "[[jo", "[[joy 2 wa")
PARTIAL_RE = re.compile(r'\[(?:\[[\sA-Za-z0-9_:,/|-]{0,64}\]?)?$')
HOLD_MAX = 72

_cache = {'mtime': None, 'data': None}


def load_catalog(path=CATALOG):
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {'gestures': {}}
    if _cache['mtime'] != mt or _cache.get('path') != path:
        with open(path, encoding='utf-8') as f:
            _cache.update(mtime=mt, path=path, data=json.load(f))
    return _cache['data']


def gesture_ids(catalog=None):
    cat = catalog if catalog is not None else load_catalog()
    return {k for k, g in cat.get('gestures', {}).items() if not g.get('idle')}


def short_desc(text, limit=64):
    """'Use when greeting someone ... chat. Waves the right arm' -> 'greeting someone or saying hi'."""
    s = re.split(r'(?<=[.!?])\s|\s\(|;', (text or '').strip(), maxsplit=1)[0].rstrip('.')
    s = re.sub(r'^(?:use (?:it )?(?:when|for|to|while|after|as)\s+)', '', s, flags=re.I)
    return s if len(s) <= limit else s[:limit - 1].rsplit(' ', 1)[0] + '…'


def _est_tokens(s):
    return max(1, len(s) // 4)


# Where the reply will be shown. The client says so in the chat request ("surface"); web is the default.
SURFACES = ('web', 'avatar_pip', 'mac_chat')
PRESENCE = {
    'web': 'WHERE YOU ARE: the LightClaw web chat (an avatar panel may show you beside the chat).',
    'avatar_pip': ("WHERE YOU ARE: right now you are embodied as a 3D avatar (VRM model) in a small floating window on "
                   "the operator's Mac desktop, talking through its speech bubble. She sees your face, expressions and gestures, "
                   "so act through them; keep bubble replies short and conversational."),
    'mac_chat': "WHERE YOU ARE: the LightClaw menu-bar chat window on the operator's Mac (text only; no avatar is shown).",
}


def surface_of(value):
    return value if value in SURFACES else 'web'


def presence_note(surface):
    return PRESENCE[surface_of(surface)]


def reaction_count(cat):
    return sum(len(ids) for cell in (cat.get('reactions') or {}).values() for ids in cell.values())


_rule_cache = {}


def build_rule(cfg=None, catalog=None, count=None, surface='web'):
    """System-prompt rule. The gesture menu is cut to cfg['prompt_tokens'] (default 900); the Mac avatar window
    (surface 'avatar_pip') lists every gesture within cfg['pip_prompt_tokens'] (default 3000). The text depends only on
    cfg, the catalog file and the surface, so it is byte-stable across turns (prompt caching)."""
    cfg = cfg or {}
    pip = surface_of(surface) == 'avatar_pip'
    cat = catalog if catalog is not None else load_catalog()
    key = (json.dumps(cfg, sort_keys=True, default=str), _cache.get('mtime'), pip, count)
    if catalog is None and key in _rule_cache:
        return _rule_cache[key]
    count = count or _est_tokens
    allowed = gesture_ids(cat)
    pick = [g for g in (cfg.get('gestures') or []) if g in allowed]
    order = pick or [g for g in PRIORITY if g in allowed] + sorted(allowed - set(PRIORITY))
    budget = int((cfg.get('pip_prompt_tokens') or 3000) if pip else (cfg.get('prompt_tokens') or 900))
    lines, used = [], 0
    for gid in order:
        line = f'{gid}: {short_desc(cat["gestures"][gid].get("desc", ""), 48 if pip else 64)}'
        t = count(line) + 1
        if used + t > budget:
            break
        lines.append(line)
        used += t
    nreact = reaction_count(cat)
    rule = (
        ('AVATAR: you are shown as an animated avatar. ' if pip else 'AVATAR: the web chat shows you as an animated avatar. ') +
        'Begin EVERY reply with one hidden tag, '
        'before any other text: [[emotion intensity gesture]], e.g. [[joy 2 wave-hello]] or [[neutral 0 -]].\n'
        f'- emotion: neutral or one of {", ".join(EMOTIONS)}. It is how YOU feel about the user\'s message.\n'
        '- intensity 0-4: 0 nothing to show (plain facts, quick tasks), 1 light, 2 clear, 3 strong, 4 peak moment. '
        'Do not inflate small moments.\n'
        '- gesture: one id from the list when it clearly matches what you are doing or feeling, else "-". '
        'Most replies use "-"; never repeat the previous gesture unless it is clearly best.\n'
        '- The tag is stripped before display; never mention it or explain it, and write the reply normally after it.\n'
        + (f'- emotion + intensity also play a matching body reaction ({nreact} reaction clips), so the tag alone already moves you.\n'
           if nreact else '') +
        '- Act with the tag, not with emoji: never write emoji (for example 👋 🙇 👍) in place of a gesture or reaction. '
        'If asked to wave, bow, nod etc., use that gesture id and answer in words.\n'
        'Gestures:\n' + '\n'.join(lines)
    )
    if catalog is None:
        _rule_cache[key] = rule
    return rule


def parse_tag(inner_match, allowed=None):
    """re.Match of TAG_RE -> {'emotion','intensity','gesture'} or None if the values are invalid."""
    emo = inner_match.group(1).lower()
    try:
        lvl = int(inner_match.group(2))
    except ValueError:
        return None
    gest = (inner_match.group(3) or '-').lower()
    if emo not in EMOTION_SET:
        return None
    if lvl > 4:  # model used a 1-10 scale anyway
        lvl = min(4, round(lvl / 2.5)) if lvl <= 10 else 4
    allowed = gesture_ids() if allowed is None else allowed
    return {'emotion': emo, 'intensity': 0 if emo == 'neutral' else max(0, lvl),
            'gesture': gest if gest in allowed else None}


def strip_tags(text):
    """Remove every well-formed tag (valid or not) from finished text."""
    if not text or '[[' not in text:
        return text
    out = TAG_RE.sub('', text)
    if out != text and TAG_RE.match(text.lstrip()):  # leading tag: drop the blank after it too
        out = out.lstrip()
    return out


# Keyword fallback when the model forgot the tag (Korean + English, cheap and conservative).
_GUESS = (
    ('remorse', 2, r'죄송|미안|sorry|apolog'),
    ('gratitude', 2, r'감사|고마|thank'),
    ('amusement', 2, r'ㅋㅋ|ㅎㅎ|haha|lol|😂|🤣'),
    ('excitement', 2, r'축하|대박|congrat|awesome|🎉'),
    ('sadness', 2, r'슬프|안타깝|힘드|ㅠ|ㅜ|sad'),
    ('confusion', 1, r'글쎄|헷갈|잘 모르|not sure|hmm'),
    ('joy', 1, r'좋아요|좋네|반가|기뻐|great|glad|😊|🙂'),
    ('curiosity', 1, r'\?$|궁금|interesting'),
)


def guess_emotion(text):
    t = (text or '')[:400]
    for emo, lvl, pat in _GUESS:
        if re.search(pat, t, re.I | re.M):
            return {'emotion': emo, 'intensity': lvl, 'gesture': None}
    return {'emotion': 'neutral', 'intensity': 0, 'gesture': None}


class EmoteFilter:
    """Streaming filter: feed(chunk) -> (visible_text, events). Tags never reach the visible stream.

    A '[' that could still become a tag is held back (at most HOLD_MAX chars). Every tag is removed;
    a valid one yields an event dict (source='tag'). If no tag shows up within FALLBACK_AFTER visible
    chars (or by finish()), one keyword-guessed event (source='fallback') is produced instead.
    """
    FALLBACK_AFTER = 120

    def __init__(self, allowed=None, fallback=True):
        self.allowed = gesture_ids() if allowed is None else allowed
        self.fallback = fallback
        self.hold = ''
        self.seen = ''  # visible text so far (for the fallback guess)
        self.got = False
        self.fell_back = False
        self.lead = True  # strip whitespace right after a leading tag
        self.events = []

    def reset(self):
        """The visible answer was discarded (guard nudge): scan the next one afresh."""
        self.hold, self.seen, self.lead = '', '', True

    def _emit_visible(self, s, out):
        if self.lead:
            s2 = s.lstrip()
            if not s2:
                return
            s, self.lead = s2, False
        out.append(s)
        self.seen += s

    def feed(self, chunk):
        out, evs = [], []
        buf = self.hold + (chunk or '')
        self.hold = ''
        while buf:
            i = buf.find('[')
            if i < 0:
                self._emit_visible(buf, out)
                buf = ''
                break
            if i:
                self._emit_visible(buf[:i], out)
                buf = buf[i:]
            m = TAG_RE.match(buf)
            if m:
                ev = parse_tag(m, self.allowed)
                if ev:
                    ev['source'] = 'tag'
                    self.got = True
                    evs.append(ev)
                buf = buf[m.end():]
                if not self.seen:
                    self.lead = True
                continue
            if PARTIAL_RE.match(buf) and len(buf) < HOLD_MAX:
                self.hold = buf
                buf = ''
                break
            self._emit_visible(buf[0], out)
            buf = buf[1:]
        evs += self._maybe_fallback(final=False)
        self.events += evs
        return ''.join(out), evs

    def _maybe_fallback(self, final):
        if not self.fallback or self.got or self.fell_back:
            return []
        if final or len(self.seen) >= self.FALLBACK_AFTER:
            self.fell_back = True
            ev = guess_emotion(self.seen)
            ev['source'] = 'fallback'
            return [ev]
        return []

    def finish(self):
        """Flush held text (an unfinished '[' is just text) and the fallback if still due."""
        rest, self.hold = self.hold, ''
        out = []
        if rest:
            self._emit_visible(rest, out)
        evs = self._maybe_fallback(final=True) if (self.seen or rest) else []
        self.events += evs
        return ''.join(out), evs
