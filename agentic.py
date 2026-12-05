"""Action-first behaviour (added 2026-12-05): the working-style rule for the system prompt, plus two cheap tool-skip guards
that complement the shell / search / timetable guards in brain.py:
  connector-skip  the request clearly asks for live school-meal / schedule / weather / server data but the model answered
                  without calling the matching connector;
  promise-skip    the model announced work ("확인 중이에요", "찾아볼게요", "let me check") and ended the turn with zero tool calls.
Both nudge ONCE per turn on the same model (no tier escalation, no extra cost beyond one more call)."""
import re
from datetime import datetime, timedelta, timezone

ACTION_RULE = (
    "Working style (action first): when a request needs information or an action, call the tools right away in this same turn and "
    "answer from their real results. Never write that you are checking / will check / 잠시만 / 확인 중 / 찾아볼게요 unless the tool call "
    "is in the same reply, and never claim something was done that no tool result shows. Chain as many calls as the job needs "
    "(look up -> act -> verify) before replying; if the request has several parts, cover every part before you answer. For "
    "read-only lookups do not ask permission or clarifying questions: pick a sensible default and say what you assumed. Ask first only "
    "before destructive, irreversible or externally visible actions (sending messages, spending money, deleting, deploying to "
    "someone else's system). Tool choice: 급식/학사일정/시간표/날씨/서버 상태 -> their connector; facts, news, prices, anything you are "
    "unsure of -> web_search; a specific link or reading a source in full -> web_fetch; files and commands on the server server -> "
    "exec / read_files / find_files; anything on the operator's MacBook -> mac (exec only sees server); long jobs -> spawn_worker. If a tool "
    "fails, try another route before giving up, and if it still fails report the real error instead of guessing."
)

# which connector(s) a message clearly asks for -> tool names
_CX = [
    ('school_meal', re.compile(r'급식|식단|점심\s*(뭐|메뉴)|오늘\s*밥|school meal|lunch menu|cafeteria', re.I)),
    ('school_schedule', re.compile(r'학사\s*일정|학교\s*일정|시험\s*(일정|언제|기간)|방학\s*(언제|일정)|개학|school (calendar|schedule)|\bterm dates\b', re.I)),
    ('weather', re.compile(r'날씨|기온|비\s*(오|와|올)|눈\s*(오|와|올)|미세먼지|초미세|우산|weather|forecast|air quality', re.I)),
    ('system_status', re.compile(r'서버\s*(상태|괜찮|살아)|server\s*(상태|괜찮|살아)|디스크\s*(용량|남|꽉)|메모리\s*(사용|남)|도커\s*(상태|뭐|돌)|server status|disk (space|usage)', re.I)),
]


def needs_connectors(text, available):
    """-> sorted tool names (subset of `available`) that the message clearly asks for."""
    t = (text or '')[:1500]
    return sorted(n for n, rx in _CX if n in available and rx.search(t))


CONNECTOR_NUDGE = ('[system: This request needs live data from {tools}, but you answered without calling {it}. Call {it} now (all parts '
                   'of the request, e.g. every date or place asked for), then answer only from the real result. Keep your persona tone.]')

_PROMISE_RE = re.compile(
    r'잠시만|잠깐만|조금만\s*기다|기다려\s*(주|줘|달)|곧\s*(알려|보고|전달|말씀)|바로\s*(확인|찾아|알아|조회|해)'
    r'|(확인|조회|검색|조사|진행|처리|작업|분석|정리|수정|생성|적용|준비|찾아보|알아보|살펴보|만드)\w{0,3}\s*(하는\s*)?중(이|입|이에|이예)'
    r'|(확인|조회|검색|조사|진행|처리|분석|정리|수정|적용|찾아|알아|살펴|만들|고쳐|해결|시작)\w{0,3}\s*(해\s*)?(볼게|보겠|드릴게|드리겠|할게|하겠)'
    r'|\b(let me|i\'?ll|i will|i\'?m going to)\s+(check|look|search|find|run|try|fetch|pull|dig|investigate)\b|\b(checking|looking (?:into|up)|working on)\b',
    re.I)


def promised_without_action(answer):
    """Does the final text announce work in progress / about to start (so a tool call was expected)?"""
    a = (answer or '').strip()
    if not a or len(a) > 600:  # a long, finished answer is not a bare promise
        return False
    return bool(_PROMISE_RE.search(a[-400:]))


PROMISE_NUDGE = ('[system: You said you would check / do something but you made no tool call, so nothing actually happened. Do it now: '
                 'call the right tool(s) (exec, web_search, web_fetch, a connector, mac, spawn_worker), then report the real result. '
                 'If nothing needs a tool, answer directly without announcing work. Keep your persona tone.]')


_KST = timezone(timedelta(hours=9))
_WD = '월화수목금토일'


def now_line(now=None):
    """Volatile clock line for the current user message / worker prompt (kept out of the cached system prefix)."""
    n = (now or datetime.now(_KST)).astimezone(_KST)
    tm = n + timedelta(days=1)
    return (f'현재 시각: {n:%Y-%m-%d}({_WD[n.weekday()]}) {n:%H:%M} KST. 오늘={n:%Y-%m-%d}, 내일={tm:%Y-%m-%d}({_WD[tm.weekday()]}). '
            'Resolve 오늘/내일/이번 주 relative to this.')
