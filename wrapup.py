"""Budget awareness + final summary on limit (2026-11-26, after worker 7a70ea33 built a DLL but returned only
'[worker step limit reached]': it never knew how much budget was left and was cut off without a summary).

budget_hint(...)    -> the volatile per-round system note: step N/limit, ~seconds left, and from
                       guardrails.wrapup_ratio (default 0.9) of either budget a WRAP UP instruction.
final_summary(...)  -> one last model call with tools disabled (history flattened to plain text, so no provider
                       rejects dangling/malformed tool calls), bounded by guardrails.final_summary_seconds.
fallback_text(...)  -> used when that call fails/times out/returns nothing: the last few tool calls.
"""
import asyncio, json, math

HINT_PREFIX = '[LightClaw local step budget:'   # brain.py / workers.py strip system messages starting with this
WRAPUP_NOTE = ('WRAP UP NOW: the budget is almost used. Stop investigating or searching. Produce the deliverables now '
               '(write the files, run the final build/command once), then finish with a final answer that says what was done, '
               'where the outputs are (exact paths), what is unfinished, and next steps.')
SUMMARY_PROMPT = ('[system: {reason} Tools are now disabled; do not try to call any tool. Write the final result of this task '
                  'for the operator, concise, in the language of the task, with these parts: (1) what was done, (2) where the outputs '
                  'are (exact file paths / names), (3) what is unfinished or failed, (4) next steps to finish it.]')


def _ratio(cfg):
    try:
        r = float((cfg or {}).get('wrapup_ratio', 0.9))
    except (TypeError, ValueError):
        r = 0.9
    return r if 0 < r <= 1 else 0.9


def budget_hint(step, limit, elapsed=None, max_seconds=0, cfg=None, scope='run'):
    """step = number of the model round about to run (1-based). Returns (system message dict | None, wrapup: bool).
    L2: no per-round budget chatter any more (it only nudged the model to stop early); the message exists only once the wrap-up
    threshold is crossed (wrapup_ratio, default 0.9, of the step or the time budget)."""
    limit = max(1, int(limit))
    ratio = _ratio(cfg)
    step = max(1, int(step))
    wrap = step >= math.ceil(ratio * limit)
    text = f'{HINT_PREFIX} Budget: step {step}/{limit}'
    if max_seconds and elapsed is not None:
        text += f', ~{max(0, int(max_seconds - elapsed))}s left of {int(max_seconds)}s'
        wrap = wrap or elapsed >= ratio * max_seconds
    if not wrap:
        return None, False
    text += f'. This is this {scope} LightClaw model-loop budget (one step = one model round), not an external limit. ' + WRAPUP_NOTE
    return {'role': 'system', 'content': text + ']'}, True


def strip_hints(msgs):
    return [m for m in msgs if not (m.get('role') == 'system' and isinstance(m.get('content'), str) and m['content'].startswith(HINT_PREFIX))]


def _text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        out = []
        for p in c:
            if isinstance(p, dict) and p.get('type') == 'text':
                out.append(p.get('text') or '')
            elif isinstance(p, dict):
                out.append(f"[{p.get('type', 'part')}]")
        return '\n'.join(out)
    return '' if c is None else str(c)


def _short(s, n):
    s = str(s or '')
    return s if len(s) <= n else s[:n] + '…'


def flatten(msgs, tool_chars=1500, total_chars=60000):
    """History -> plain system/user/assistant text messages (tool calls and results become text)."""
    msgs = strip_hints(msgs)
    head = [m for m in msgs[:1] if m.get('role') == 'system']
    out = []
    for m in msgs[len(head):]:
        role = m.get('role')
        if role == 'tool':
            out.append(('user', '[tool result] ' + _short(_text(m.get('content')), tool_chars)))
        elif role == 'assistant':
            parts = [_text(m.get('content'))] if _text(m.get('content')).strip() else []
            for c in m.get('tool_calls') or []:
                f = c.get('function') or {}
                parts.append(f"[called {f.get('name')} {_short(f.get('arguments'), 400)}]")
            if parts:
                out.append(('assistant', '\n'.join(parts)))
        elif role in ('user', 'system'):
            out.append(('user', ('[system note] ' if role == 'system' else '') + _text(m.get('content'))))
    merged = []
    for role, t in out:  # merge consecutive same-role turns (some providers require alternation)
        if merged and merged[-1]['role'] == role:
            merged[-1]['content'] += '\n\n' + t
        else:
            merged.append({'role': role, 'content': t})
    # keep the first user turn (the task) + as much of the tail as fits
    first = merged[:1] if merged and merged[0]['role'] == 'user' else []
    tail, size = [], len(first[0]['content']) if first else 0
    for m in reversed(merged[len(first):]):
        if size + len(m['content']) > total_chars:
            break
        tail.insert(0, m); size += len(m['content'])
    body = first + tail
    if first and tail and tail[0]['role'] == 'user':  # keep alternation after dropping the middle
        first[0] = {'role': 'user', 'content': first[0]['content'] + '\n\n[… earlier steps omitted …]\n\n' + tail[0]['content']}
        body = first + tail[1:]
    return [{'role': 'system', 'content': _text(head[0]['content'])}] + body if head else body


def last_tool_calls(msgs, n=5):
    calls = []
    for m in msgs:
        if m.get('role') == 'assistant':
            for c in m.get('tool_calls') or []:
                f = c.get('function') or {}
                calls.append(f"{f.get('name')} {_short(f.get('arguments'), 160)}")
    return calls[-n:]


def fallback_text(msgs, n=5):
    calls = last_tool_calls(msgs, n)
    return ('Last tool calls:\n' + '\n'.join(f'- {c}' for c in calls)) if calls else ''


async def final_summary(providers, refs, msgs, reason, cfg=None, purpose='chat', on_delta=None):
    """One tools-free model call. Returns (summary text or '', stats dict or {}, error str or None)."""
    cfg = cfg or {}
    if not cfg.get('final_summary', True):
        return '', {}, 'disabled'
    try:
        timeout = float(cfg.get('final_summary_seconds', 90) or 90)
    except (TypeError, ValueError):
        timeout = 90.0
    m = flatten(msgs)
    ask = SUMMARY_PROMPT.format(reason=reason.strip())
    if m and m[-1]['role'] == 'user':  # keep user/assistant alternation
        m[-1] = {'role': 'user', 'content': m[-1]['content'] + '\n\n' + ask}
    else:
        m.append({'role': 'user', 'content': ask})
    try:
        msg, st = await asyncio.wait_for(providers.stream_any(list(refs), m, None, on_delta, purpose=purpose), timeout)
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        return '', {}, f'timeout after {timeout:g}s'
    except Exception as e:
        return '', {}, f'{type(e).__name__}: {str(e)[:160]}'
    text = (_text(msg.get('content')) or '').strip()
    if not text:
        return '', st or {}, 'empty summary'
    return text, st or {}, None
