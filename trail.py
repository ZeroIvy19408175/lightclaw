"""L2-TR: keep the tool calls and results of a turn (not only the final text) so later turns see what was already done.
Stored per final assistant message in table turn_trail; replayed as real assistant(tool_calls)/tool messages in front of that
message, within a separate token budget. Every replayed trail is pair-repaired so the provider never sees an orphan."""
import json
from toolutil import head_tail

PER_RESULT = 6000     # stored chars per tool result
TOTAL_CHARS = 120000  # stored chars per turn
REPLAY_RESULT = 3000  # chars per result when replaying a trail that does not fit as-is
MISSING = json.dumps({'error': 'result missing (turn was interrupted)'})


def _tc_ids(m):
    return [c.get('id') for c in (m.get('tool_calls') or [])]


def collect(msgs, start):
    """Trail of the turn = assistant messages that made tool calls + their tool results, from msgs[start:]."""
    items = []
    for m in msgs[start:]:
        r = m.get('role')
        if r == 'assistant' and m.get('tool_calls'):
            items.append({k: v for k, v in m.items() if k in ('role', 'content', 'tool_calls')})
            if isinstance(items[-1].get('content'), list):
                items[-1]['content'] = None
        elif r == 'tool':
            c = m.get('content')
            items.append({'role': 'tool', 'tool_call_id': m.get('tool_call_id'),
                          'content': head_tail(c if isinstance(c, str) else json.dumps(c, ensure_ascii=False), PER_RESULT)})
    items = repair(items)
    while sum(len(i.get('content') or '') for i in items if i['role'] == 'tool') > TOTAL_CHARS:  # shrink the biggest result
        big = max((i for i in items if i['role'] == 'tool'), key=lambda i: len(i['content']))
        if len(big['content']) <= 400:
            break
        big['content'] = head_tail(big['content'], max(400, len(big['content']) // 2))
    return items


def repair(items):
    """Every assistant tool_call gets exactly one following tool message (synthetic when missing); tool messages without a
    preceding call (or duplicates) are dropped; calls with no id are dropped. Order: assistant, then its tool results."""
    out, i, n = [], 0, len(items)
    while i < n:
        m = items[i]
        if m.get('role') == 'assistant' and m.get('tool_calls'):
            calls = [c for c in m['tool_calls'] if c.get('id')]
            if not calls:
                i += 1
                continue
            ids = [c['id'] for c in calls]
            j, got = i + 1, {}
            while j < n and items[j].get('role') == 'tool':
                tid = items[j].get('tool_call_id')
                if tid in ids and tid not in got:
                    got[tid] = items[j]
                j += 1
            out.append(dict(m, tool_calls=calls))
            for tid in ids:
                out.append(got.get(tid) or {'role': 'tool', 'tool_call_id': tid, 'content': MISSING})
            i = j
        else:
            i += 1  # orphan tool message / stray item
    return out


def dumps(items):
    return json.dumps(items, ensure_ascii=False)


def loads(s):
    try:
        v = json.loads(s)
        return repair(v) if isinstance(v, list) else []
    except Exception:
        return []


def shrink(items):
    return [dict(i, content=head_tail(i['content'], REPLAY_RESULT)) if i['role'] == 'tool' and len(i.get('content') or '') > REPLAY_RESULT else i
            for i in items]


def tokens(items, count_tokens):
    return count_tokens(json.dumps(items, ensure_ascii=False))
