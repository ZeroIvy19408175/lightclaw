"""L1 helpers shared by brain.py and workers.py: tool-argument parsing, tool-result budget, untrusted-context tool policy.
(Plan: impl-plan-L1-L3-20261203.md, level L1.)"""
import json

# Memory-write / delegation tools are never offered (nor executed) in contexts where the input is not the owner typing in the web UI:
# a Discord/iMessage message or an automation prompt (or a web page read during such a turn) must not be able to plant
# persistent facts (pins go into every agent's system prompt) or start workers.
MEMORY_WRITE_TOOLS = frozenset({'pin_fact', 'unpin_fact', 'save_note', 'spawn_worker', 'continue_worker'})
UNTRUSTED_CTX = frozenset({'discord', 'imessage', 'automation'})

# Per-tool-result budget (chars of the serialized JSON the model sees). Shell tools already cap their own output at
# shell.OUT_CHARS (16k, head+tail); this is the backstop for everything else. Tools that page by themselves get more room.
RESULT_LIMIT = 24000
RESULT_LIMIT_PAGED = {'read_files': 44000, 'read_attachment': 44000, 'web_fetch': 36000, 'browser': 30000, 'gmail_read': 36000, 'gmail_search': 30000}


def parse_tool_args(raw):
    """-> (args: dict, error: str|None). Empty arguments are valid ({}); invalid / non-object JSON is an error and the
    tool must NOT be executed (the old behaviour ran it with {} when the model output was cut off mid-JSON)."""
    if raw is None or not str(raw).strip():
        return {}, None
    try:
        v = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}, 'invalid JSON arguments (the output was probably truncated). Nothing was executed. Re-send the call with complete, valid JSON; split large content across several calls.'
    if not isinstance(v, dict):
        return {}, 'tool arguments must be a JSON object. Nothing was executed.'
    return v, None


TRUNCATED_ERR = ('model output was truncated (finish_reason=length) while writing this tool call, so it was NOT executed. '
                 'Re-send it smaller: split large content or many edits across several calls.')


def cap_result(name, content, limit=None):
    """Head+tail truncation of a serialized tool result. Returns content unchanged when within budget."""
    lim = limit or RESULT_LIMIT_PAGED.get(name, RESULT_LIMIT)
    if len(content) <= lim:
        return content
    head = lim // 2
    tail = lim - head
    cut = len(content) - head - tail
    return (content[:head] + f'\n…[{cut} chars truncated from the middle: narrow the request, or page with offset/job_read/tail]…\n'
            + content[-tail:])


def head_tail(text, limit, note='…[{n} chars truncated from the middle; narrow the command or use exec tail]…'):
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    return text[:head] + '\n' + note.format(n=len(text) - limit) + '\n' + text[-tail:]
