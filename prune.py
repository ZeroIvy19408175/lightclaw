"""L3-CTX: prompt-side pruning of old tool results (the stored rows are never changed) and overflow compaction.
soft-trim: results over SOFT_OVER chars keep head+tail; hard-clear: results replaced by a marker. Message structure
(assistant tool_calls <-> tool replies) is never touched, only the text of tool results / very long history text."""
import json
from toolutil import head_tail

SOFT_OVER, SOFT_KEEP = 4000, 1500     # soft-trim: >4000 chars -> first 1500 + last 1500
CLEARED = '[Old tool result content cleared]'
MAX_OVERFLOW_ATTEMPTS = 3


def soft_trim(items):
    out = []
    for i in items:
        c = i.get('content')
        if i.get('role') == 'tool' and isinstance(c, str) and len(c) > SOFT_OVER and c != CLEARED:
            i = dict(i, content=head_tail(c, 2 * SOFT_KEEP, '…[{n} chars trimmed from an older tool result]…'))
        out.append(i)
    return out


def hard_clear(items):
    return [dict(i, content=CLEARED) if i.get('role') == 'tool' else i for i in items]


def _tool_idx(msgs):
    return [k for k, m in enumerate(msgs) if m.get('role') == 'tool']


def compact_msgs(msgs, level):
    """In-place overflow compaction of a live message list, never removing messages. level 1: soft-trim every tool result except
    those after the last assistant message with tool calls... (kept: the newest round); level 2: clear all older tool results;
    level 3: also trim long user/assistant text outside the newest 6 messages and trim the newest round's results."""
    last_call = max((k for k, m in enumerate(msgs) if m.get('role') == 'assistant' and m.get('tool_calls')), default=-1)
    for k, m in enumerate(msgs):
        c = m.get('content')
        if m.get('role') == 'tool' and isinstance(c, str) and c != CLEARED:
            newest = k > last_call
            if level == 1 and not newest and len(c) > SOFT_OVER:
                msgs[k] = dict(m, content=head_tail(c, 2 * SOFT_KEEP, '…[{n} chars trimmed to fit the context]…'))
            elif level >= 2 and not newest:
                msgs[k] = dict(m, content=CLEARED)
            elif level >= 3 and len(c) > SOFT_OVER:
                msgs[k] = dict(m, content=head_tail(c, 2 * SOFT_KEEP, '…[{n} chars trimmed to fit the context]…'))
        elif level >= 3 and m.get('role') in ('user', 'assistant') and isinstance(c, str) and len(c) > 6000 and k < len(msgs) - 6:
            msgs[k] = dict(m, content=head_tail(c, 4000, '…[{n} chars trimmed to fit the context]…'))
    return msgs


def fit_json(msgs, soft=300000, hard=900000):
    """-> valid JSON text of msgs for the worker row. Never slices the string: if it is too big, old tool results are projected
    (soft-trim, then clear), and as a last resort the oldest middle messages are dropped in whole call/result groups."""
    s = json.dumps(msgs, ensure_ascii=False)
    if len(s) <= soft:
        return s
    m = [dict(x) for x in msgs]
    for lvl in (1, 2, 3):
        compact_msgs(m, lvl)
        s = json.dumps(m, ensure_ascii=False)
        if len(s) <= soft:
            return s
    while len(s) > hard and len(m) > 8:  # keep system + first user + the newest tail; drop whole groups from the middle
        k = 2
        drop = 1
        if m[k].get('role') == 'assistant' and m[k].get('tool_calls'):
            while k + drop < len(m) and m[k + drop].get('role') == 'tool':
                drop += 1
        del m[k:k + drop]
        while len(m) > k and m[k].get('role') == 'tool':  # orphaned results
            del m[k]
        s = json.dumps(m, ensure_ascii=False)
    return s
