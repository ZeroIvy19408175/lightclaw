"""Tool-loop guardrails for LightClaw.

Concept and thresholds modeled on NousResearch/hermes-agent `agent/tool_guardrails.py`
(MIT License, Copyright (c) 2025 Nous Research). This is a small clean reimplementation, not a copy:
no code from that file is included. Upstream license notice, kept for attribution:

    MIT License. Copyright (c) 2025 Nous Research. Permission is hereby granted, free of charge, to any
    person obtaining a copy of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, subject to the inclusion of this copyright notice and permission
    notice in all copies or substantial portions of the Software. THE SOFTWARE IS PROVIDED "AS IS",
    WITHOUT WARRANTY OF ANY KIND.

The controller is side-effect free: it only records observations of one turn and returns a Decision.
The runtime (brain.py / workers.py) decides how to apply it (warning note appended to the tool result,
or a controlled halt of the turn).

Similar-action blocking (2026-11-23, after worker 7d7211fe burned its rounds on ~15 reworded searches):
  pre(name, args)  -> Decision('block', result=...) when the call should NOT run (near-duplicate web_search,
                      per-run search cap, repeated exec command / repeated read of the same file or note);
                      the runtime returns `result` as the tool result instead of calling the tool.
  end_round()      -> Decision('warn', note=...) after N consecutive rounds that were only lookups
                      (no file_write / state-changing exec): "stop researching, implement".
  start_round()    -> also halts on a wall-clock cap (turn_max_seconds / worker_max_seconds).
"""
import hashlib, json, re, time
from dataclasses import dataclass, field

DEFAULTS = {'enabled': True, 'max_rounds': 150, 'identical_warn': 3, 'identical_halt': 20, 'fail_warn': 3, 'fail_halt': 5,
            # near-duplicate web_search vs an earlier query in this run: exact, token-set Jaccard >= search_similarity, or
    # overlap |A&B|/min(|A|,|B|) >= search_overlap (catches a shorter rewording contained in an earlier query; >= 3 tokens)
            'search_similarity': 0.6, 'search_overlap': 0.8, 'search_cap': 10,
            # CONSECUTIVE repeats (L2, OpenClaw-style): the same exec command / read of the same file|note|attachment N times in a row:
            # warn at repeat_warn, blocked from repeat_block. A different call in between resets the count.
            'repeat_warn': 3, 'repeat_block': 20,
            # consecutive lookup-only rounds before the "implement now" nudge (0 = off); L2: only on implementation-type requests (guard.implement)
            'no_progress_rounds': 3,
            # wall-clock caps in seconds (0 = off)
            'turn_max_seconds': 600, 'worker_max_seconds': 1200,
            # budget awareness (wrapup.py): from this fraction of the step or time budget the per-round note says WRAP UP NOW;
            # on a step/time/guard stop one tools-free summary call (bounded by final_summary_seconds) replaces the bare marker
            'wrapup_ratio': 0.9, 'final_summary': True, 'final_summary_seconds': 90}

REPEATABLE = {'job_read'}  # polling a background job is expected to repeat: exempt from identical/repeat counting
LOOKUP_TOOLS = {'web_search', 'web_fetch', 'search_notes', 'read_note', 'list_attachments', 'read_attachment', 'file_read', 'read_files', 'find_files', 'job_read'}
PROGRESS_TOOLS = {'file_write', 'edit_file', 'apply_patch', 'write_files', 'run_build'}
READ_KEYS = {'file_read': 'path', 'read_note': 'id', 'read_attachment': 'id'}
# exec commands whose first word is one of these (and which contain no write marker) count as lookups, not progress
_READONLY = set('ls ll pwd cat head tail grep rg egrep find fd locate which whereis type command file stat wc du df tree '
                'echo printf sed awk sort uniq cut less more env printenv id whoami uname hostname date uptime ps free '
                'lsblk systemctl journalctl curl wget readlink realpath basename dirname test true jq xxd od strings nvidia-smi'.split())
_WRITE_MARK = re.compile(r'(^|[^0-9&<>|])>{1,2}(?!&)\s*(?!/dev/null)[^\s&|;]|\btee\b|\bsed\s+(-[a-z]*\s+)*-i')
_PREFIX = {'sudo', 'env', 'time', 'nice', 'nohup', 'xargs', 'timeout', 'command'}
_PUNCT = re.compile(r'[\W_]+', re.UNICODE)


@dataclass
class Decision:
    action: str = 'ok'      # ok | warn | halt | block
    note: str = ''
    reason: str = ''
    result: dict = field(default_factory=dict)   # block: the tool result to return instead of running the tool


def is_failure(result):
    if result is None:
        return True
    if isinstance(result, dict):
        return bool(result.get('error'))
    return False


def _sig(name, args):
    try:
        blob = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        blob = repr(args)
    return name + ':' + hashlib.sha1(blob.encode()).hexdigest()[:16]


def query_tokens(q):
    """lowercase, quotes/punctuation -> spaces, token set"""
    return frozenset(t for t in _PUNCT.sub(' ', str(q or '').lower()).split() if t)


def jaccard(a, b):
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b) if (a or b) else 0.0


def overlap(a, b):
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def similar_query(q, toks, prev, ptoks, jac=0.6, ovl=0.8):
    if q.strip().lower() == prev.strip().lower() or (toks and toks == ptoks):
        return True
    if toks and jaccard(toks, ptoks) >= jac:
        return True
    return bool(ovl) and min(len(toks), len(ptoks)) >= 3 and overlap(toks, ptoks) >= ovl


def norm_cmd(cmd):
    return ' '.join(str(cmd or '').split())


def exec_is_progress(cmd):
    """True if an exec command plausibly changes state (writes, builds, installs); plain inspection = lookup."""
    c = str(cmd or '').strip()
    if not c:
        return False
    if _WRITE_MARK.search(c):
        return True
    for part in re.split(r'[;&|\n]+', c):
        w = part.strip().split()
        while w and (w[0] in _PREFIX or w[0].startswith('-') or w[0].isdigit()) and len(w) > 1:
            if w[0] == 'command' and w[1] == '-v':
                w = []  # `command -v x` is a lookup
                break
            w = w[1:]
        if w and w[0] not in _READONLY and not w[0].startswith(('#', '(', '{', '[', '-')) and not w[0].isdigit():
            return True
    return False


class ToolLoopGuard:
    def __init__(self, cfg=None, kind='turn', started=None, implement=False):
        c = dict(DEFAULTS)
        c.update({k: v for k, v in (cfg or {}).items() if k in DEFAULTS})
        self.c = c
        self.on = bool(c['enabled'])
        self.kind = kind
        self.started = time.monotonic() if started is None else started
        self.max_seconds = float(c['worker_max_seconds'] if kind == 'worker' else c['turn_max_seconds']) or 0
        self.rounds = 0
        self.seen = {}
        self.fails = 0
        self.queries = []        # (original query, token set) of web_search calls that actually ran
        self.search_attempts = 0
        self.repeats = {}        # 'exec:<cmd>' / 'file_read:<path>' ... -> count
        self.idle_rounds = 0     # consecutive lookup-only rounds
        self.implement = bool(implement)  # no-progress nudge only for build/implement requests
        self._last_key = None    # previous call's repeat key / signature (consecutive-repeat detection)
        self._last_sig = None
        self._round_progress = False
        self._round_calls = 0

    def elapsed(self):
        return time.monotonic() - self.started

    # --- per round -------------------------------------------------------------------------------------------
    def start_round(self):
        """Call when the model asked for tools. Returns a halt Decision once over the round cap or the wall-clock cap."""
        self.rounds += 1
        self._round_progress, self._round_calls = False, 0
        if self.on and self.rounds > int(self.c['max_rounds']):
            return Decision('halt', reason='rounds', note=f"Stopped: tool round limit ({self.c['max_rounds']}) reached for this turn.")
        if self.on and self.max_seconds and time.monotonic() - self.started > self.max_seconds:
            lim = f'{self.max_seconds / 60:g} min' if self.max_seconds >= 60 else f'{self.max_seconds:g} s'
            return Decision('halt', reason='time', note=f"Stopped: time limit ({lim}) reached for this "
                            + ('worker run.' if self.kind == 'worker' else 'turn.'))
        return Decision()

    def end_round(self):
        """Call after all tool calls of a round. Returns a warn Decision (nudge) after N lookup-only rounds in a row."""
        if not self.on or not self._round_calls:
            return Decision()
        n = int(self.c['no_progress_rounds'] or 0) if self.implement else 0
        self.idle_rounds = 0 if self._round_progress else self.idle_rounds + 1
        if n and self.idle_rounds and self.idle_rounds % n == 0:
            return Decision('warn', reason='no_progress', note=(
                f"[guardrail] The last {self.idle_rounds} tool rounds were only searches/lookups; nothing was written, built or changed. "
                "Stop researching now. If this is a build/implementation task, implement it with what you already have "
                "(write the files, run the build). Otherwise answer the user with what you found."))
        return Decision()

    # --- before a call ---------------------------------------------------------------------------------------
    def pre(self, name, args):
        """Call before running a tool. Decision('block', result=...) => do not run it; use .result as the tool result."""
        if not self.on:
            return Decision()
        args = args if isinstance(args, dict) else {}
        if name == 'web_search':
            self._last_key = None
            return self._pre_search(str(args.get('query') or ''))
        key = self._repeat_key(name, args)
        consecutive = bool(key) and key == self._last_key
        self._last_key = key
        if key:
            n = (self.repeats.get(key, 0) if consecutive else 0) + 1
            self.repeats[key] = n
            what = 'command' if name == 'exec' else 'target'
            if n >= int(self.c['repeat_block']):
                return Decision('block', reason='repeat', note=f"blocked repeated {name}", result={
                    'skipped': True, 'guardrail': 'repeat',
                    'note': f"Not run: this exact {name} {what} was already used {n - 1} times in this run and nothing changed since. "
                            "Use the earlier output above. Change the approach (write/fix files, run a different command) "
                            "or answer with what you have."})
        return Decision()

    def _repeat_key(self, name, args):
        if name == 'exec':
            cmd = norm_cmd(args.get('command'))
            return 'exec:' + cmd if cmd else None
        if name in READ_KEYS:
            v = str(args.get(READ_KEYS[name]) or '').strip()
            off = args.get('offset') or 0
            return f'{name}:{v}@{off}' if v else None
        if name == 'read_files':
            parts = []
            for f in (args.get('files') or [])[:10]:
                if isinstance(f, dict) and f.get('path'):
                    parts.append(f"{f.get('path')}:{f.get('start') or 1}-{f.get('end') or ''}")
            return 'read_files:' + '|'.join(parts) if parts else None
        if name == 'find_files':
            roots = ','.join(str(r) for r in (args.get('roots') or [])[:8])
            return f"find_files:{roots}:{args.get('glob') or ''}:{args.get('grep') or ''}" if roots else None
        return None

    def _pre_search(self, q):
        self.search_attempts += 1
        cap = int(self.c['search_cap'] or 0)
        if cap and self.search_attempts > cap:
            return Decision('block', reason='search_cap', note='web_search cap', result={
                'error': f"web_search limit for this run reached ({cap} searches). Do not search again: proceed with the "
                         "results you already have (implement, or answer and say what is still unknown)."})
        toks = query_tokens(q)
        jac, ovl = float(self.c['search_similarity']), float(self.c['search_overlap'] or 0)
        for prev, ptoks in self.queries:
            if similar_query(q, toks, prev, ptoks, jac, ovl):
                return Decision('block', reason='near_duplicate', note='near-duplicate web_search', result={
                    'skipped': True, 'guardrail': 'near_duplicate_search', 'earlier_query': prev,
                    'note': "Not searched: this is nearly the same as an earlier search in this run "
                            f"(\"{prev[:160]}\"). Rewording will not find anything new. Use the results you already have, "
                            "look at local files/examples you found, or move on to implementation."})
        self.queries.append((q, toks))
        return Decision()

    # --- after a call ----------------------------------------------------------------------------------------
    def observe(self, name, args, result):
        if not self.on:
            return Decision()
        self._round_calls += 1
        args = args if isinstance(args, dict) else {}
        if name in PROGRESS_TOOLS or (name == 'exec' and exec_is_progress(args.get('command'))) or \
                (name not in LOOKUP_TOOLS and name != 'exec'):
            if not (isinstance(result, dict) and result.get('skipped')):
                self._round_progress = True
                if name in PROGRESS_TOOLS or name == 'exec':  # state changed: re-running a build/read is legitimate again
                    self.repeats = {k: v for k, v in self.repeats.items() if k == ('exec:' + norm_cmd(args.get('command')))} \
                        if name == 'exec' else {}
        sig = _sig(name, args)
        if name in REPEATABLE:
            n, self._last_sig, self.seen = 1, None, {}
        elif sig == self._last_sig:  # consecutive identical call
            self.seen[sig] = n = self.seen.get(sig, 0) + 1
        else:
            self._last_sig, self.seen = sig, {sig: 1}
            n = 1
        self.fails = self.fails + 1 if is_failure(result) else 0
        if n >= int(self.c['identical_halt']):
            return Decision('halt', reason='identical', note=f"Stopped: '{name}' was called {n} times with identical arguments in one turn.")
        if self.fails >= int(self.c['fail_halt']):
            return Decision('halt', reason='failures', note=f"Stopped: {self.fails} tool calls in a row failed (last: '{name}').")
        if n == int(self.c['identical_warn']):
            return Decision('warn', reason='identical', note=f"[guardrail] You already called '{name}' with these exact arguments {n} times. "
                            "Repeating it will not give a new result. Use what you have, change approach, or answer the user.")
        if self.fails == int(self.c['fail_warn']):
            return Decision('warn', reason='failures', note=f"[guardrail] The last {self.fails} tool calls failed. "
                            "Do not keep retrying blindly; adjust the arguments, try something else, or tell the user what failed.")
        key = self._repeat_key(name, args)
        if key and self.repeats.get(key, 0) == int(self.c['repeat_warn']) and not (isinstance(result, dict) and result.get('skipped')):
            return Decision('warn', reason='repeat', note=f"[guardrail] You already ran this exact {name} "
                            f"{self.repeats[key] - 1} time(s) in this run; the output is above. Running it again without "
                            "changing anything will be blocked. Use the result, or change something first.")
        return Decision()
