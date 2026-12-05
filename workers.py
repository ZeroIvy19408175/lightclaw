"""Durable background workers: asyncio tasks whose state (messages, redirect queue, progress) is persisted after
every step. On restart, running workers are resumed from their last saved step (max 2 resumes), otherwise marked."""
from guardrails import ToolLoopGuard
from wrapup import budget_hint as make_budget_hint, strip_hints, final_summary, fallback_text
from shell import SHELL_TOOLS, needs_shell
from toolutil import MEMORY_WRITE_TOOLS, UNTRUSTED_CTX, parse_tool_args, cap_result, TRUNCATED_ERR
from external import IMPLEMENT_RE, taints, PARALLEL_SAFE
from providers import CUR_AGENT
from websearch import SEARCH_NUDGE, needs_search, looks_quoted
import asyncio, json, time, uuid
import prune

SHELL_NUDGE_W = ('[system: This task needs the shell, but you finished without calling exec. Call exec now with the actual '
                 'command(s) and report the real output. Do not guess and do not claim you lack access.]')
WORKER_NOTE = ("You are running as a BACKGROUND WORKER. Work through the task step by step using tools if helpful. "
               "Messages starting with [Redirect] are new instructions from the operator mid-task: follow the latest ones. "
               "Your final message is the result posted back to the conversation; keep it concise.")
MAX_RESUMES = 2


class Workers:
    def __init__(self, mem, brain, outreach=None):
        self.mem, self.brain, self.outreach = mem, brain, outreach
        self.live = {}  # id -> {'task','wake','progress','steps'}
        mem._addcol('workers', 'web_ctx TEXT')  # web_search switch context inherited from the spawning turn
        mem._addcol('workers', 'trusted INTEGER DEFAULT 0')  # 1 = may use shell tools (spawned from an owner/admin web turn)

    def resume_all(self):
        for w in self.mem.q("SELECT * FROM workers WHERE status IN ('running','queued')"):
            if (w['resumes'] or 0) >= MAX_RESUMES or not w['msgs_json']:
                self._set(w['id'], status='interrupted')
                self.mem.msg_add(w['conv'], 'assistant', f"🔧 Worker {w['id']} was interrupted by a restart.", agent=w['agent'], kind='worker', unread=True)
                continue
            self.mem.x('UPDATE workers SET resumes=COALESCE(resumes,0)+1 WHERE id=?', (w['id'],))
            self._start(w['id'], w['conv'], w['agent'], w['task'], w['model'], json.loads(w['msgs_json']), w['progress'] or '', w['steps'] or 0,
                        bool(w['trusted']), w.get('web_ctx'))

    def spawn(self, conv, agent, task, model=None, target=None, trusted=False, web_ctx=None):
        wid, now = uuid.uuid4().hex[:8], time.time()
        b = self.brain
        model = model or ('mock' if task.lower().startswith('mock') else None)
        self.mem.x('INSERT INTO workers(id,conv,agent,task,status,progress,result,created,updated,model,target,queue_json,steps,resumes) '
                   'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,0)', (wid, conv, agent, task[:2000], 'running', '', '', now, now, model, target, '[]'))
        web_ctx = 'owner_admin' if trusted else web_ctx
        self.mem.x('UPDATE workers SET trusted=?, web_ctx=? WHERE id=?', (int(bool(trusted)), web_ctx, wid))
        self._start(wid, conv, agent, task, model, None, '', 0, trusted, web_ctx)
        return {'id': wid, 'status': 'running'}

    CONTINUABLE = ('done', 'error', 'interrupted', 'cancelled')

    def continue_worker(self, wid, instruction, conv=None):
        """L3-WK: re-open a finished/stopped worker with its saved history + a new instruction (fresh step budget)."""
        instruction = (instruction or '').strip()[:4000]
        if not instruction:
            return {'error': 'empty instruction'}
        rows = self.mem.q('SELECT * FROM workers WHERE id=?', (wid,))
        if not rows:
            return {'error': 'unknown worker id'}
        w = rows[0]
        if wid in self.live:
            return {'error': 'worker is still running; use redirect or wait_worker'}
        if w['status'] not in self.CONTINUABLE or not w['msgs_json']:
            return {'error': f"worker status '{w['status']}' cannot be continued"}
        try:
            msgs = json.loads(w['msgs_json'])
        except Exception:
            return {'error': 'saved worker history is unreadable'}
        msgs.append({'role': 'user', 'content': '[Continue] ' + instruction})
        self._set(wid, status='running', result='')
        self._start(wid, w['conv'], w['agent'], w['task'], w['model'], msgs, (w['progress'] or '')[-500:] + ' ▶continue▶ ', 0, bool(w['trusted']), w.get('web_ctx'))
        return {'worker_id': wid, 'status': 'running'}

    async def wait_worker(self, wid, timeout=None):
        """L3-WK: wait for a worker (max 180 s). On timeout return its progress; the worker keeps running."""
        try:
            t = max(1.0, min(180.0, float(timeout if timeout is not None else 60)))
        except (TypeError, ValueError):
            t = 60.0
        rows = self.mem.q('SELECT status,result,steps,progress FROM workers WHERE id=?', (wid,))
        if not rows:
            return {'error': 'unknown worker id'}
        st = self.live.get(wid)
        if st:
            try:
                await asyncio.wait_for(asyncio.shield(st['task']), t)
            except asyncio.TimeoutError:
                return {'worker_id': wid, 'status': 'running', 'timed_out': True, 'steps': st['steps'], 'progress': st['progress'][-400:]}
            except asyncio.CancelledError:
                if st['task'].cancelled():
                    pass
                else:
                    raise
            except Exception:
                pass
        r = self.mem.q('SELECT status,result,steps FROM workers WHERE id=?', (wid,))[0]
        return {'worker_id': wid, 'status': r['status'], 'steps': r['steps'], 'result': (r['result'] or '')[:6000]}

    def _start(self, wid, conv, agent, task, model, msgs, progress, steps, trusted=False, web_ctx=None):
        st = {'wake': asyncio.Event(), 'progress': progress, 'steps': steps, 'trusted': bool(trusted),
              'web_ctx': web_ctx or ('owner_admin' if trusted else None)}
        self.live[wid] = st
        st['task'] = asyncio.create_task(self._run(wid, conv, agent, task, model, msgs))

    def list(self):
        rows = self.mem.q('SELECT id,conv,agent,task,status,progress,result,created,updated,steps,target,resumes,queue_json FROM workers ORDER BY created DESC LIMIT 50')
        limit = int(self.brain.ctx('worker_steps', 40))
        for r in rows:
            r['queued'] = len(json.loads(r.pop('queue_json') or '[]'))
            if r['id'] in self.live:
                r['progress'] = self.live[r['id']]['progress'][-400:]
                r['steps'] = self.live[r['id']]['steps']
            elif r.get('status') == 'running':
                # Persisted count is the last completed/saved step; expose the next step as pending.
                r['steps'] = min(limit, int(r.get('steps') or 0) + 1)
            r['step_limit'] = limit
            r['step_remaining'] = max(0, limit - int(r.get('steps') or 0)) if r.get('status') in ('running', 'queued') else None
        return rows

    def cancel(self, wid):
        st = self.live.get(wid)
        if not st:
            return False
        st['task'].cancel()
        return True

    def redirect(self, wid, text):
        st = self.live.get(wid)
        if not st or not text.strip():
            return False
        with self.mem.db:  # persisted queue => survives restarts; many redirects queue in order
            r = self.mem.db.execute('SELECT queue_json FROM workers WHERE id=?', (wid,)).fetchone()
            q = json.loads(r[0] or '[]') + [text.strip()[:2000]]
            self.mem.db.execute('UPDATE workers SET queue_json=? WHERE id=?', (json.dumps(q, ensure_ascii=False), wid))
        st['wake'].set()  # interrupts the in-flight model call
        return True

    def _pop_queue(self, wid):
        with self.mem.db:
            r = self.mem.db.execute('SELECT queue_json FROM workers WHERE id=?', (wid,)).fetchone()
            q = json.loads((r[0] if r else None) or '[]')
            self.mem.db.execute("UPDATE workers SET queue_json='[]' WHERE id=?", (wid,))
        return q

    def _set(self, wid, **kw):
        for k, v in kw.items():
            self.mem.x(f'UPDATE workers SET {k}=?, updated=? WHERE id=?', (v, time.time(), wid))

    def _save(self, wid, msgs, st):
        self.mem.x('UPDATE workers SET msgs_json=?, progress=?, steps=?, updated=? WHERE id=?',
                   (prune.fit_json(msgs), st['progress'][-1000:], st['steps'], time.time(), wid))  # L3: always valid JSON (old results projected, never sliced)

    async def _run(self, wid, conv, agent, task, model, msgs):
        b, st = self.brain, self.live[wid]
        CUR_AGENT.set(agent)
        dec = await b.router.decide(b.agents[agent], task, model, agent=agent)  # auto models (rules + rating if ambiguous)
        tier, reason, cands = dec['tier'], dec['reason'], dec['chain']
        if msgs is None:
            msgs = [{'role': 'system', 'content': await b.system_prompt(agent, task, WORKER_NOTE)}, {'role': 'user', 'content': task}]
        trusted = st.get('trusted', False)
        web_ctx = st.get('web_ctx')
        untrusted_ctx = web_ctx in UNTRUSTED_CTX  # L1: workers started from discord/imessage/automation get no memory-write tools
        tools = b.tool_schemas(agent, exclude=('spawn_worker', 'continue_worker') + (tuple(MEMORY_WRITE_TOOLS) if untrusted_ctx else ()), shell=trusted, web=b.web_allowed(web_ctx))
        wants_shell = trusted and any(t['function']['name'] in SHELL_TOOLS for t in tools) and needs_shell(task)
        web_on = any(t['function']['name'] == 'web_search' for t in tools)
        shell_calls, escalations, t_start, tainted = 0, [], time.time(), False
        result, used, stop_marker = '', None, None
        guard = ToolLoopGuard(b.cfg.get('guardrails'), kind='worker', implement=bool(IMPLEMENT_RE.search(task or '')))  # also enforces guardrails.worker_max_seconds
        try:
            while st['steps'] < int(b.ctx('worker_steps', 150)):
                st['steps'] += 1
                for t in self._pop_queue(wid):
                    msgs.append({'role': 'user', 'content': '[Redirect] ' + t})
                st['wake'].clear()
                # Keep the budget hint volatile; don't persist stale copies in worker history.
                msgs = strip_hints(msgs)
                limit = int(b.ctx('worker_steps', 150))
                budget_hint, wrap = make_budget_hint(st['steps'], limit, guard.elapsed(), guard.max_seconds, b.cfg.get('guardrails'), scope='worker')
                if wrap and not st.get('wrapup'):
                    st['wrapup'] = True
                    st['progress'] += ' ⏳wrap-up nudge⏳ '
                if budget_hint:
                    msgs.append(budget_hint)
                buf = []

                async def on_delta(d):
                    buf.append(d)
                    st['progress'] = (st['progress'] + d)[-1000:]
                call = asyncio.create_task(b.stream_guarded(([used] + [c_ for c_ in cands if c_ != used]) if used else cands, msgs, tools, on_delta, purpose='worker'))  # L3: chain + cooldown apply after the first call too
                waker = asyncio.create_task(st['wake'].wait())
                try:
                    done, _ = await asyncio.wait({call, waker}, return_when=asyncio.FIRST_COMPLETED)
                except asyncio.CancelledError:
                    call.cancel(); waker.cancel()
                    raise
                if call not in done:  # redirected mid-call: keep partial output, restart with the new instructions
                    call.cancel()
                    if msgs and msgs[-1] is budget_hint:
                        msgs.pop()
                    st['progress'] += ' ⟲redirect⟲ '
                    if buf:
                        msgs.append({'role': 'assistant', 'content': ''.join(buf) + ' [interrupted]'})
                    continue
                waker.cancel()
                msg, info = call.result()
                finish = info.get('finish_reason')
                if msgs and msgs[-1] is budget_hint:
                    msgs.pop()
                used = info.get('model_ref') or used
                if not (msg.get('content') or '').strip() and not msg.get('tool_calls') and used in cands \
                        and cands.index(used) + 1 < len(cands) and st.get('esc', 0) < 2:
                    st['esc'] = st.get('esc', 0) + 1  # auto models: empty answer -> next (stronger) model
                    escalations.append(f'{used} -> {cands[cands.index(used) + 1]}: empty answer')
                    used = cands[cands.index(used) + 1]
                    st['progress'] += f' ⤴{used}⤴ '
                    continue
                msgs.append(msg)
                if not msg.get('tool_calls'):
                    if wants_shell and not shell_calls and not st.get('nudged'):
                        st['nudged'] = True  # tool-skip guard: retry once, one tier up in auto mode (same model when fixed)
                        nxt = cands[cands.index(used) + 1] if dec['mode'] == 'auto' and used in cands and cands.index(used) + 1 < len(cands) else used
                        escalations.append(f'{used} -> {nxt}: skipped shell tools' + (' (nudge)' if nxt == used else ''))
                        b.router.log(conv, agent, 'escalate', f'worker {wid} tool-skip guard: needed shell, 0 exec calls', nxt, used)
                        st['progress'] += f' ⤴{nxt}⤴ '
                        used = nxt
                        msgs.append({'role': 'user', 'content': SHELL_NUDGE_W})
                        continue
                    if web_on and not st.get('web_nudged') and not any(m.get('role') == 'tool' and '"sources"' in (m.get('content') or '') for m in msgs) \
                            and (needs_search(task) and not wants_shell or (not any(m.get('role') == 'tool' for m in msgs) and looks_quoted(msg.get('content') or ''))):
                        st['web_nudged'] = True  # search-skip guard (same model)
                        escalations.append(f'{used} -> {used}: skipped web_search (nudge)')
                        msgs.append({'role': 'user', 'content': SEARCH_NUDGE})
                        continue
                    result = b.strip_ids(msg.get('content') or '')
                    if st['wake'].is_set() or self.mem.q("SELECT 1 FROM workers WHERE id=? AND queue_json!='[]'", (wid,)):
                        continue  # a redirect arrived as we finished: handle it
                    break
                d = guard.start_round()
                halted = d if d.action == 'halt' else None
                ncalls = len(msg['tool_calls'])
                par = ncalls > 1 and all(c['function']['name'] in PARALLEL_SAFE for c in msg['tool_calls']) and not halted  # L2-PAR

                def prep(ci_, c):
                    """-> (name, args, res|None): res set when the call must not run."""
                    nonlocal shell_calls
                    name = c['function']['name']
                    if halted and halted.reason in ('rounds', 'time'):
                        return name, {}, {'error': 'skipped: guardrail halt'}
                    args, arg_err = parse_tool_args(c['function']['arguments'])
                    if finish == 'length' and ci_ == ncalls - 1:  # output limit hit while this call was being written
                        arg_err = TRUNCATED_ERR
                    if arg_err:  # L1: never run a tool with broken/truncated arguments (used to run with {})
                        st['progress'] += ' ⚠bad-args⚠ '
                        return name, args, {'error': arg_err}
                    pd = guard.pre(name, args)  # similar-action guard: near-dup search, repeated exec/read
                    if pd.action == 'block':
                        st['progress'] += f' ⛔{pd.reason}⛔ '
                        return name, args, pd.result
                    if untrusted_ctx and name in MEMORY_WRITE_TOOLS:
                        return name, args, {'error': f"{name} is not available in this conversation"}
                    if name in SHELL_TOOLS:
                        shell_calls += 1
                    return name, args, None

                async def run_one(name, args):
                    try:
                        return await b.exec_tool(name, args, conv, agent, trusted, web_ctx=web_ctx, tainted=tainted)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        return {'error': str(e)[:200]}

                def finish_call(c, name, args, res, skipped=False):
                    nonlocal tainted, halted
                    if skipped:
                        msgs.append({'role': 'tool', 'tool_call_id': c['id'], 'content': '{"error": "skipped: guardrail halt"}'})
                        return
                    if taints(name, res):
                        tainted = True
                    d = guard.observe(name, args, res)
                    content = cap_result(name, json.dumps(res, ensure_ascii=False))
                    if d.action == 'warn':
                        content += '\n' + d.note
                    elif d.action == 'halt':
                        halted = halted or d
                    msgs.append({'role': 'tool', 'tool_call_id': c['id'], 'content': content})

                if par:
                    preps = [prep(i_, c) for i_, c in enumerate(msg['tool_calls'])]
                    todo = [i_ for i_, p_ in enumerate(preps) if p_[2] is None]
                    outs = dict(zip(todo, await asyncio.gather(*[run_one(preps[i_][0], preps[i_][1]) for i_ in todo]))) if todo else {}
                    for i_, c in enumerate(msg['tool_calls']):
                        finish_call(c, preps[i_][0], preps[i_][1], preps[i_][2] if preps[i_][2] is not None else outs[i_])
                else:
                    for ci_, c in enumerate(msg['tool_calls']):
                        if halted and halted.reason in ('rounds', 'time'):
                            finish_call(c, '', {}, None, skipped=True)
                            continue
                        name, args, res = prep(ci_, c)
                        if res is None:
                            res = await run_one(name, args)
                        finish_call(c, name, args, res)
                nd = guard.end_round()  # no-progress detector: N lookup-only rounds in a row -> "implement now" nudge
                if nd.action == 'warn' and not halted and msgs and msgs[-1].get('role') == 'tool':
                    msgs[-1]['content'] += '\n' + nd.note
                    st['progress'] += ' ⚠no-progress nudge⚠ '
                if halted:
                    stop_marker, stop_reason = f'[{halted.note}]', f'The run was stopped ({halted.note}).'
                    break
            else:
                stop_marker, stop_reason = '[worker step limit reached]', f'The worker step limit ({int(b.ctx("worker_steps", 40))} model rounds) was reached.'
            if stop_marker:  # final tools-free summary instead of a bare marker
                st['progress'] += ' 📝final summary '
                summary, _, err = await final_summary(b.providers, [used] if used else cands, msgs, stop_reason,
                                                      b.cfg.get('guardrails'), purpose='worker')
                if err:
                    escalations.append(f'final summary failed: {err}')
                    summary = fallback_text(msgs)
                result = (result.rstrip() + '\n' if result.strip() else '') + stop_marker + ((' ' if not err else '\n') + b.strip_ids(summary) if summary else '')
            msgs = strip_hints(msgs)
            self._save(wid, msgs, st)
            self._set(wid, status='done', result=result[:20000])
            text = f'🔧 Worker {wid} done ({agent}): {result.strip()}'
            meta = {'model': used, 'tier': b.router.tier_of(used, dec['tiers']) or tier if dec['mode'] == 'auto' else tier,
                    'mode': dec['mode'], 'route_by': dec['route_by'], 'steps': st['steps'], 'total_ms': round((time.time() - t_start) * 1000),
                    'first_ms': None, 'shell_calls': shell_calls}
            if escalations:
                meta['escalations'] = escalations
            self.mem.msg_add(conv, 'assistant', text, agent=agent, kind='worker', unread=True, meta=json.dumps(meta))
            target = self.mem.q('SELECT target FROM workers WHERE id=?', (wid,))[0]['target']
            if target and target != 'web' and self.outreach:
                self.outreach.enqueue(target, text, source=f'worker:{wid}')
        except asyncio.CancelledError:
            if getattr(self, 'shutting_down', False):
                self._save(wid, msgs, st)  # leave status 'running' => resumed on next start
                raise
            self._set(wid, status='cancelled', progress=st['progress'][-300:])
            self.mem.msg_add(conv, 'assistant', f'🔧 Worker {wid} cancelled.', agent=agent, kind='worker', unread=True)
        except Exception as e:
            self._set(wid, status='error', result=str(e)[:300])
            self.mem.msg_add(conv, 'assistant', f'🔧 Worker {wid} failed: {str(e)[:200]}', agent=agent, kind='worker', unread=True)
        finally:
            self.live.pop(wid, None)

    async def shutdown(self):
        self.shutting_down = True
        tasks = [s['task'] for s in self.live.values()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
