"""LightClaw v0.2 web server (aiohttp). Loopback-only public source snapshot. All URLs relative => works under any proxy subpath."""
import emote as EM
import asyncio, hashlib, hmac, json, os, re, secrets, time
from pathlib import Path
import aiohttp
from aiohttp import web
from config import ROOT, BASE, KEY, DATA
from memory import Memory
from llm import LLMError
from providers import Providers
from brain import Brain
from workers import Workers
from automations import Scheduler
from router import Router, TIER_ORDER, LEGACY, GUEST_TIERS
from vectors import VectorIndex
from outreach import Outreach, parse_target
from integrations import Integrations
from discord_bots import DiscordManager
from bluebubbles import BlueBubbles
import attach
from bridge import Bridge

HOST = os.getenv('WEB_HOST', '127.0.0.1')
PORT = int(os.getenv('WEB_PORT', '7730'))
_PASS_FILE = ROOT / '.webpass'
PASS = (os.getenv('LC_WEB_PASSWORD') or (_PASS_FILE.read_text().strip() if _PASS_FILE.is_file() else '')).strip()
if not PASS:
    raise RuntimeError('Set LC_WEB_PASSWORD or create a private .webpass file; no default password.')
STATIC = ROOT / 'static'
GEN = {}  # conv id -> running generation task (for Stop)


def load_cfg():
    cfg = json.loads((ROOT / 'agents.json').read_text())
    # Public profile: no private identity connector or privileged tool execution.
    cfg['ivy_auth'] = {'enabled': False}
    allowed = {'pin_fact', 'unpin_fact', 'save_note', 'search_notes', 'read_note', 'spawn_worker'}
    for agent in cfg['agents'].values():
        agent['tools'] = [name for name in agent.get('tools', []) if name in allowed]
        agent.pop('avatar', None)
    return cfg


def J(x, status=200):
    return web.json_response(x, status=status, dumps=lambda o: json.dumps(o, ensure_ascii=False))


# ---- the host portal (IvyCloud) session auth: any registered user may use the chat; admin-ish endpoints stay the operator-only.
IVY_CFG = {}
_IVY_CACHE = {}  # sha256(cookie) -> (expires, user|None)
GUEST_OK = re.compile(r'^/(api/(bootstrap|state|avatar/model/[^/]+|convs|convs/[^/]+|convs/[^/]+/(chat|stop|attach|attachments|attachments/[^/]+))|logout)$')


def ivy_cfg():
    c = load_cfg().get('ivy_auth') or {}
    return {'enabled': bool(c.get('enabled', False)), 'url': (c.get('cloud_url') or 'http://127.0.0.1:18766').rstrip('/'),
            'allow': c.get('allow', 'admin')}  # allow: 'all' registered users | 'admin' IvyCloud admins only


async def ivy_user(req):
    """Validate the the host portal session cookie server-side via IvyCloud /api/me (cached 60s; failures 10s)."""
    tok = req.cookies.get('ivy_session')
    cfg = ivy_cfg()
    if not tok or not cfg['enabled']:
        return None
    key = hashlib.sha256(tok.encode()).hexdigest()
    hit = _IVY_CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    user = None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as s:
            async with s.get(cfg['url'] + '/api/me', headers={'Cookie': 'ivy_session=' + tok}) as r:
                if r.status == 200:
                    d = await r.json()
                    if d.get('id') is not None and d.get('isActive', True):
                        user = {'id': 'u' + str(d['id']), 'name': d.get('displayName') or d.get('username'), 'admin': bool(d.get('isAdmin'))}
    except Exception:
        user = None
    if len(_IVY_CACHE) > 500:
        _IVY_CACHE.clear()
    _IVY_CACHE[key] = (time.time() + (60 if user else 10), user)
    return user


async def whoami(req):
    """-> ('owner', None) .webpass session | ('admin', user) | ('guest', user) | (None, None)."""
    if req.app['mem'].session_ok(req.cookies.get('lc')):
        return 'owner', None
    u = await ivy_user(req)
    if u:
        if u['admin']:
            return 'admin', u
        if ivy_cfg()['allow'] == 'all':
            return 'guest', u
    return None, None


def conv_scope(role, u):
    return u['id'] if role == 'guest' else None


@web.middleware
async def guard(req, handler):
    p = req.path
    req['role'], req['ivy'] = 'owner', None
    if p.startswith(('/api/bridge/', '/api/outbox', '/hooks/')) or (p.startswith('/api/integrations') and req.method != 'GET'):
        return J({'error': 'not enabled in the public profile'}, 404)
    if p not in ('/', '/login', '/healthz') and not p.startswith(('/static/', '/hooks/')):
        role, u = await whoami(req)
        if not role:
            return J({'error': 'auth'}, 401)
        req['role'], req['ivy'] = role, u
        if role == 'guest' and not GUEST_OK.match(p):
            return J({'error': 'forbidden for this account'}, 403)
        m = re.match(r'^/api/convs/([^/]+)', p)
        if m and not req.app['mem'].conv_get(m.group(1)) is None:
            if req.app['mem'].conv_owner(m.group(1)) != conv_scope(role, u):
                return J({'error': 'not found'}, 404)
    resp = await handler(req)
    resp.headers.setdefault('Content-Security-Policy', "frame-ancestors 'self'")
    return resp


LOGIN = '''<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width"><title>LightClaw</title>
<style>body{font-family:system-ui;background:#111;color:#eee;display:grid;place-items:center;height:100vh;margin:0}
form{display:flex;flex-direction:column;gap:8px;width:260px}input,button{padding:10px;border-radius:8px;border:1px solid #444;background:#1c1c1c;color:#eee}
button{background:#3b6cf6;border:0}</style><form method=post action=login><h3>🦀 LightClaw</h3>
<input type=password name=password autofocus placeholder=password><button>Login</button>__ERR__</form>'''


async def index(req):
    if (await whoami(req))[0] is None:
        return web.Response(text=LOGIN.replace('__ERR__', ''), content_type='text/html')
    return web.FileResponse(STATIC / 'index.html', headers={'Cache-Control': 'no-cache'})


async def login(req):
    d = await req.post()
    if hmac.compare_digest(str(d.get('password', '')).strip().encode(), PASS.encode()):
        tok = secrets.token_urlsafe(24)
        req.app['mem'].session_add(tok)
        r = web.HTTPFound('./')
        https = req.headers.get('X-Forwarded-Proto') == 'https' or req.secure
        r.set_cookie('lc', tok, httponly=True, samesite='Lax', max_age=30 * 86400, secure=https)
        raise r
    await asyncio.sleep(1)
    return web.Response(text=LOGIN.replace('__ERR__', '<p>wrong password</p>'), content_type='text/html', status=401)


async def logout(req):
    req.app['mem'].session_del(req.cookies.get('lc'))
    r = J({'ok': True}); r.del_cookie('lc'); return r


AVATAR_DIR = DATA / 'avatar'  # owner-supplied VRM files (gitignored data dir), served only to logged-in users
VRM_NAME = re.compile(r'^[\w.-]{1,80}\.vrm$')


def avatar_public(name, a):
    """agents.json "avatar": {"enabled", "vrm"} -> what the web UI needs. vrm: '' (placeholder figure),
    a bare file name in data/avatar/ (served by /api/avatar/model/<agent>), or a same-origin static path."""
    av = a.get('avatar') if isinstance(a.get('avatar'), dict) else {}
    if not av.get('enabled'):
        return None
    v = str(av.get('vrm') or '').strip()
    if VRM_NAME.match(v):
        url = f'api/avatar/model/{name}'
    elif v.startswith(('static/', '/static/')):
        url = v
    else:
        url = ''
    return {'enabled': True, 'vrm': url, 'fps': av.get('fps')}


async def avatar_model(req):
    a = req.app['brain'].cfg['agents'].get(req.match_info['agent']) or {}
    v = str(((a.get('avatar') or {}) if isinstance(a.get('avatar'), dict) else {}).get('vrm') or '')
    f = AVATAR_DIR / v
    if not VRM_NAME.match(v) or not f.is_file() or f.resolve().parent != AVATAR_DIR.resolve():
        return J({'error': 'no model'}, 404)
    return web.FileResponse(f, headers={'Content-Type': 'model/gltf-binary', 'Cache-Control': 'private, max-age=3600',
                                        'X-Content-Type-Options': 'nosniff'})


async def bootstrap(req):
    cfg = req.app['brain'].cfg
    rt = req.app['router']
    return J({'agents': {k: {**{kk: v.get(kk) for kk in ('persona', 'specialty', 'tools', 'model')}, 'mode': rt.agent_mode(k, v),
                             'avatar': avatar_public(k, v)}
                         for k, v in cfg['agents'].items()},
              'models': req.app['prov'].models(), 'default_model': cfg.get('default_model'), 'tiers': rt.conf()['tiers'],
              'targets_help': 'web | discord:<agent>:dm:<user_id> | discord:<agent>:ch:<channel_id> | imessage:<handle>'})


async def state(req):
    mem = req.app['mem']
    if req['role'] == 'guest':
        return J({'unread': 0, 'generating': [], 'workers': [], 'budget': {}, 'vectors': False, 'outbox_queued': 0})
    return J({'unread': mem.unread(), 'generating': list(GEN), 'generation_steps': req.app.get('generation_steps', {}), 'workers': [
        {k: w.get(k) for k in ('id', 'status', 'agent', 'conv', 'steps', 'step_limit', 'step_remaining', 'progress', 'queued')} for w in req.app['workers'].list()[:20]],
        'budget': req.app['prov'].budget_status(), 'vectors': req.app['vec'].ready, 'web_search': req.app['brain'].web.usage(),
        'outbox_queued': mem.q("SELECT COUNT(*) AS n FROM outbox WHERE status='queued'")[0]['n']})


# ---- conversations
async def convs(req):
    mem = req.app['mem']
    if req.method == 'POST':
        d = await req.json() if req.can_read_body else {}
        return J(mem.conv_create(d.get('title') or 'New chat', d.get('agent'), owner=conv_scope(req['role'], req['ivy'])))
    return J(mem.conv_list(owner=conv_scope(req['role'], req['ivy']), scoped=True))


async def conv_one(req):
    mem, cid = req.app['mem'], req.match_info['cid']
    if not mem.conv_get(cid):
        return J({'error': 'not found'}, 404)
    if req.method == 'DELETE':
        t = GEN.pop(cid, None)
        if t: t.cancel()
        return J({'deleted': mem.conv_delete(cid)})
    if req.method == 'PATCH':
        return J(mem.conv_update(cid, **(await req.json())))
    mem.conv_read(cid)
    return J({'conv': mem.conv_get(cid), 'messages': mem.messages(cid), 'attachments': [pub_att(a) for a in mem.attachments_of(cid) if a['msg_id']]})


def pub_att(a):
    return {k: a[k] for k in ('id', 'msg_id', 'name', 'mime', 'kind', 'size', 'chars', 'summary')}


async def attach_upload(req):
    """POST multipart (field 'file', repeatable) -> pending attachments of this conversation (bound to the next chat message).
    Limits: 10MB each (guests: 2MB, text/images only), max 8 pending per message."""
    mem, cid = req.app['mem'], req.match_info['cid']
    if not mem.conv_get(cid):
        return J({'error': 'not found'}, 404)
    guest = req['role'] == 'guest'
    out, errs = [], []
    try:
        rd = await req.multipart()
        async for part in rd:
            if part.name != 'file':
                continue
            if len(mem.q('SELECT 1 FROM attachments WHERE conv=? AND msg_id IS NULL', (cid,))) + len(out) >= attach.MAX_PER_MSG:
                errs.append(f'{part.filename}: too many files (max {attach.MAX_PER_MSG})'); continue
            lim = (attach.GUEST_MAX_BYTES if guest else attach.MAX_BYTES) + 1
            data = bytearray()
            while True:
                chunk = await part.read_chunk(1 << 20)
                if not chunk:
                    break
                data += chunk
                if len(data) > lim:
                    break
            try:
                out.append(pub_att(attach.store(mem, cid, part.filename or 'file', part.headers.get('Content-Type', ''), bytes(data), guest=guest)))
            except ValueError as e:
                errs.append(f'{part.filename}: {e}')
    except Exception as e:
        return J({'error': 'bad upload: ' + type(e).__name__}, 400)
    return J({'attachments': out, 'errors': errs}, 200 if out or not errs else 400)


async def attach_get(req):
    mem, cid, aid = req.app['mem'], req.match_info['cid'], req.match_info.get('aid')
    if not aid:
        return J({'attachments': [pub_att(a) for a in mem.attachments_of(cid)]})
    a = mem.attachment(aid)
    if not a or a['conv'] != cid:
        return J({'error': 'not found'}, 404)
    hdr = {'X-Content-Type-Options': 'nosniff', 'Content-Security-Policy': "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"}
    if a['kind'] == 'image':
        return web.FileResponse(a['path'], headers={**hdr, 'Content-Type': a['mime']})
    ctype = 'application/pdf' if a['kind'] == 'pdf' else 'text/plain; charset=utf-8'
    return web.FileResponse(a['path'], headers={**hdr, 'Content-Type': ctype, 'Content-Disposition': 'attachment; filename*=UTF-8\'\'' + __import__('urllib.parse').parse.quote(a['name'])})


async def chat(req):
    """POST {agent,text,model?,surface?} -> SSE stream: start, delta*, tool*, done|stopped|error.
    surface: 'web' (default), 'avatar_pip' (Mac avatar window) or 'mac_chat' (Mac menu-bar chat: no avatar rule)."""
    app, cid = req.app, req.match_info['cid']
    mem, brain = app['mem'], app['brain']
    d = await req.json()
    text, agent = (d.get('text') or '').strip(), d.get('agent')
    conv = mem.conv_get(cid)
    att_ids = [str(x) for x in (d.get('attachments') or [])][:attach.MAX_PER_MSG] if isinstance(d.get('attachments'), list) else []
    if att_ids:
        pend = {a['id'] for a in mem.q('SELECT id FROM attachments WHERE conv=? AND msg_id IS NULL', (cid,))}
        att_ids = [x for x in att_ids if x in pend]
    if not conv or (not text and not att_ids) or agent not in brain.agents:
        return J({'error': 'bad request'}, 400)
    if cid in GEN:
        return J({'error': 'already generating; stop first'}, 409)
    if conv['title'] == 'New chat':
        mem.conv_update(cid, title=(text or ((mem.attachment(att_ids[0]) or {}).get('name') or 'file'))[:40])
    mem.conv_update(cid, agent=agent)
    trusted = req['role'] in ('owner', 'admin') and not conv.get('owner')  # shell tools: the operator's own web chats only
    q = asyncio.Queue()
    app.setdefault('generation_steps', {})[cid] = {'used': 0, 'limit': int(brain.ctx('max_steps', 40)), 'remaining': int(brain.ctx('max_steps', 40))}

    async def emit(ev, data):
        if ev == 'step':
            app['generation_steps'][cid] = data
        await q.put((ev, data))

    async def job():
        try:
            await brain.run_turn(cid, agent, text, emit, d.get('models') if isinstance(d.get('models'), list) else d.get('model'),
                                 tiers_override=d.get('tiers'), trusted=trusted, attachments=att_ids, avatar=True, surface=EM.surface_of(d.get('surface')))  # 'tiers' is a test hook: accepted only if all mock models
        except asyncio.CancelledError:
            await q.put(('stopped', {}))
        except LLMError as e:
            await q.put(('error', str(e)))
        except Exception as e:
            await q.put(('error', type(e).__name__ + ': ' + str(e)[:200]))
        finally:
            GEN.pop(cid, None)
            app.get('generation_steps', {}).pop(cid, None)
            await q.put((None, None))
    task = GEN[cid] = asyncio.create_task(job())
    resp = web.StreamResponse(headers={'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
    await resp.prepare(req)
    try:
        while True:
            ev, data = await q.get()
            if ev is None:
                break
            await resp.write(f'event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'.encode())
    except (ConnectionResetError, asyncio.CancelledError):
        pass  # client went away; generation keeps going and is saved
    return resp


async def stop(req):
    t = GEN.get(req.match_info['cid'])
    if t: t.cancel()
    return J({'stopped': bool(t)})


# ---- Mac bridge (owner only; the Mac app long-polls out to us, nothing listens on the Mac)
def _owner_only(req):
    return None if req['role'] == 'owner' else J({'error': 'forbidden'}, 403)


async def bridge_hello(req):
    if (e := _owner_only(req)) is not None:
        return e
    d = await req.json() if req.can_read_body else {}
    return J(req.app['bridge'].hello(d.get('device'), d.get('caps') if isinstance(d.get('caps'), list) else [], d.get('app')))


async def bridge_poll(req):
    if (e := _owner_only(req)) is not None:
        return e
    try:
        wait = float(req.query.get('wait', 25))
    except ValueError:
        wait = 25
    return J(await req.app['bridge'].poll(req.query.get('device'), wait))


async def bridge_result(req):
    if (e := _owner_only(req)) is not None:
        return e
    d = await req.json()
    return J(req.app['bridge'].result(d.get('id'), d.get('ok'), d.get('result'), d.get('error')))


async def bridge_file(req):
    """Mac downloads the file staged by push_file (token = that one file; Range supported)."""
    if (e := _owner_only(req)) is not None:
        return e
    t = req.app['bridge'].token(req.match_info['tok'], 'push')
    if not t or not Path(t['path']).is_file():
        return J({'error': 'not found'}, 404)
    return web.FileResponse(t['path'], headers={'Content-Type': 'application/octet-stream', 'X-Content-Type-Options': 'nosniff',
                                                 'X-Content-SHA256': t['sha']})


async def _bridge_save(req, folder, name, max_bytes=None):
    from bridge import save_stream
    try:
        p, n, sha = await save_stream(req, folder, name, max_bytes=max_bytes, want_sha=req.headers.get('X-Content-SHA256'))
    except ValueError as ex:
        msg, code = ex.args[0] if isinstance(ex.args[0], tuple) else (str(ex), 400)
        return None, J({'error': msg}, code)
    return {'path': str(p), 'name': p.name, 'size': n, 'sha': sha}, None


async def bridge_upload(req):
    """Mac uploads the file requested by pull_file (one-time token)."""
    if (e := _owner_only(req)) is not None:
        return e
    b = req.app['bridge']
    t = b.token(req.match_info['tok'], 'pull')
    if not t or t.get('saved'):
        return J({'error': 'unknown, used or expired upload token'}, 404)
    from bridge import DROP
    saved, err = await _bridge_save(req, DROP, t['name'], t.get('max_bytes'))
    if err is not None:
        return err
    t['saved'] = saved
    return J({'ok': True, 'saved': saved['path'], 'size': saved['size'], 'sha256': saved['sha']})


async def bridge_drop(req):
    """The Mac app sends a file to server (POST raw body, ?name=) / lists the drop folder (GET)."""
    if (e := _owner_only(req)) is not None:
        return e
    from bridge import DROP, drop_list
    if req.method == 'GET':
        return J({'folder': str(DROP), 'files': drop_list()})
    saved, err = await _bridge_save(req, DROP, req.query.get('name') or 'file')
    if err is not None:
        return err
    return J({'ok': True, 'saved': saved['path'], 'name': saved['name'], 'size': saved['size'], 'sha256': saved['sha']})


async def bridge_status(req):
    if (e := _owner_only(req)) is not None:
        return e
    return J(req.app['bridge'].status())


# ---- memory
async def pins(req):
    mem = req.app['mem']
    if req.method == 'POST':
        try:
            return J(mem.pin_add((await req.json()).get('body', '')))
        except ValueError as e:
            return J({'error': str(e)}, 400)
    return J(mem.pins())


async def pin_del(req):
    return J({'removed': req.app['mem'].pin_del(req.match_info['id'])})


async def notes(req):
    mem = req.app['mem']
    if req.method == 'POST':
        d = await req.json()
        return J(mem.add_note(d.get('title') or 'note', d.get('body') or '', important=bool(d.get('important'))))
    qy = req.query.get('q')
    if qy:
        res, meta = await req.app['vec'].search(qy, int(req.query.get('k', 10)))
        return J(res) if not req.query.get('meta') else J({'results': res, 'meta': meta})
    return J(mem.notes())


async def note_del(req):
    return J({'removed': req.app['mem'].note_del(req.match_info['id'])})


# ---- workers
async def workers(req):
    w = req.app['workers']
    if req.method == 'POST':
        d = await req.json()
        if d.get('agent') not in req.app['brain'].agents or not d.get('task') or not req.app['mem'].conv_get(d.get('conv') or ''):
            return J({'error': 'need agent, task, conv'}, 400)
        try:
            if d.get('target'):
                parse_target(d['target'], req.app['brain'].agents)
        except ValueError as e:
            return J({'error': str(e)}, 400)
        trusted = req['role'] in ('owner', 'admin') and not req.app['mem'].conv_owner(d['conv'])
        return J(w.spawn(d['conv'], d['agent'], d['task'], d.get('model'), target=d.get('target') or None, trusted=trusted))
    return J(w.list())


async def worker_act(req):
    w, wid, act = req.app['workers'], req.match_info['id'], req.match_info['act']
    if act == 'cancel':
        return J({'ok': w.cancel(wid)})
    if act == 'redirect':
        return J({'ok': w.redirect(wid, (await req.json()).get('text', ''))})
    return J({'error': 'bad action'}, 400)


# ---- automations
async def autos(req):
    s = req.app['sched']
    if req.method == 'POST':
        d = await req.json()
        try:
            return J(s.add(d.get('name') or 'automation', d.get('agent'), d.get('prompt') or '', d.get('every_sec'),
                           d.get('at_hhmm') or None, d.get('conv') or None, d.get('model') or None, d.get('target') or None))
        except Exception as e:
            return J({'error': str(e) or 'bad input'}, 400)
    return J(s.list())


async def auto_act(req):
    s, mem, aid, act = req.app['sched'], req.app['mem'], req.match_info['id'], req.match_info['act']
    rows = mem.q('SELECT * FROM automations WHERE id=?', (aid,))
    if not rows:
        return J({'error': 'not found'}, 404)
    if act == 'run':
        s.fire(rows[0]); return J({'ok': True})
    if act == 'toggle':
        mem.x('UPDATE automations SET enabled=1-enabled WHERE id=?', (aid,)); return J({'ok': True})
    if act == 'delete':
        mem.x('DELETE FROM automations WHERE id=?', (aid,)); return J({'ok': True})
    return J({'error': 'bad action'}, 400)


# ---- API management (keys are write-only: responses only ever contain Providers.public())
async def providers(req):
    p = req.app['prov']
    if req.method == 'POST':
        try:
            return J(p.upsert(await req.json()))
        except ValueError as e:
            return J({'error': str(e)}, 400)
    return J(p.list())


async def provider_one(req):
    p, pid = req.app['prov'], req.match_info['pid']
    try:
        return J({'deleted': p.delete(pid)})
    except ValueError as e:
        return J({'error': str(e)}, 400)


async def provider_key(req):
    p, pid = req.app['prov'], req.match_info['pid']
    try:
        if req.method == 'DELETE':
            return J(p.del_key(pid) or {'error': 'unknown provider'})
        return J(p.set_key(pid, (await req.json()).get('key', '')))
    except ValueError as e:
        return J({'error': str(e)}, 400)


async def provider_test(req):
    try:
        return J(await req.app['prov'].test(req.match_info['pid']))
    except ValueError as e:
        return J({'error': str(e)}, 400)


async def usage(req):
    return J(req.app['prov'].usage(int(req.query.get('days', 14))))


async def usage_dashboard(req):
    """Usage page: summary cards, tokens per bucket grouped by model/agent/purpose, recent events. KST dates.
    Only real rows from the usage table (per-call logging since 2026-11-20 16:37 KST; agent column since 2026-11-21)."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    if req['role'] not in ('owner', 'admin'):
        return J({'error': 'forbidden'}, status=403)
    mem, KST = req.app['mem'], ZoneInfo('Asia/Seoul')
    now = dt.datetime.now(KST)
    try:
        d0 = dt.date.fromisoformat(req.query.get('from') or now.strftime('%Y-%m-01'))
        d1 = dt.date.fromisoformat(req.query.get('to') or now.strftime('%Y-%m-%d'))
    except ValueError:
        return J({'error': 'bad date (YYYY-MM-DD)'}, status=400)
    if d1 < d0:
        d0, d1 = d1, d0
    t0 = dt.datetime.combine(d0, dt.time(), KST).timestamp()
    t1 = dt.datetime.combine(d1 + dt.timedelta(days=1), dt.time(), KST).timestamp()
    group = {'model': 'model', 'agent': "COALESCE(agent,'(unknown)')", 'purpose': "COALESCE(purpose,'chat')", 'provider': 'provider'}.get(
        req.query.get('group'), 'model')
    bucket = {'day': "date(ts,'unixepoch','+9 hours')", 'week': "date(ts,'unixepoch','+9 hours','-6 days','weekday 1')",
              'month': "strftime('%Y-%m',ts,'unixepoch','+9 hours')"}.get(req.query.get('bucket'), "date(ts,'unixepoch','+9 hours')")
    rng = (t0, t1)
    summ = mem.q('SELECT COUNT(*) AS calls, COALESCE(SUM(in_tok),0) AS in_tok, COALESCE(SUM(out_tok),0) AS out_tok, '
                 'COALESCE(SUM(cached_tok),0) AS cached_tok, ROUND(COALESCE(SUM(cost_usd),0),6) AS cost_usd, COALESCE(SUM(1-ok),0) AS errors '
                 'FROM usage WHERE ts>=? AND ts<?', rng)[0]
    gq = mem.q('SELECT COALESCE(SUM(queries),0) AS q, COUNT(*) AS c FROM grounding_log WHERE ts>=? AND ts<?', rng)[0]
    series = mem.q(f'SELECT {bucket} AS b, {group} AS k, SUM(in_tok) AS in_tok, SUM(out_tok) AS out_tok, SUM(in_tok+out_tok) AS tok, '
                   f'ROUND(SUM(cost_usd),6) AS cost_usd, COUNT(*) AS calls FROM usage WHERE ts>=? AND ts<? GROUP BY b, k ORDER BY b', rng)
    by_key = mem.q(f'SELECT {group} AS k, COUNT(*) AS calls, SUM(in_tok) AS in_tok, SUM(out_tok) AS out_tok, ROUND(SUM(cost_usd),6) AS cost_usd '
                   f'FROM usage WHERE ts>=? AND ts<? GROUP BY k ORDER BY in_tok+out_tok DESC', rng)
    events = mem.q('SELECT ts, agent, provider, model, purpose, in_tok, out_tok, cached_tok, cost_usd, ok, latency_ms FROM usage '
                   'WHERE ts>=? AND ts<? ORDER BY id DESC LIMIT 150', rng)
    first = mem.q('SELECT MIN(ts) AS t FROM usage')[0]['t']
    return J({'from': d0.isoformat(), 'to': d1.isoformat(), 'group': req.query.get('group') or 'model', 'bucket': req.query.get('bucket') or 'day',
              'summary': {**summ, 'search_queries': gq['q'], 'search_calls': gq['c']}, 'series': series, 'by_key': by_key,
              'events': events, 'first_logged': first, 'web_search': req.app['brain'].web.usage()})


async def websearch_usage(req):
    if req['role'] not in ('owner', 'admin'):
        return J({'error': 'forbidden'}, status=403)
    w = req.app['brain'].web
    return J({**w.usage(), 'recent': req.app['mem'].q('SELECT ts, agent, ctx, model, query, queries, ok, err FROM grounding_log ORDER BY id DESC LIMIT 20')})


async def prices(req):
    p = req.app['prov']
    if req.method == 'POST':
        d = await req.json()
        try:
            p.set_price(str(d['model'])[:80], d['in_per_m'], d['out_per_m'], d.get('cached_per_m'))
        except (KeyError, ValueError, TypeError):
            return J({'error': 'need model, in_per_m, out_per_m'}, 400)
    return J(p.prices())


async def audit(req):
    return J(req.app['mem'].q('SELECT * FROM audit ORDER BY id DESC LIMIT 100'))


# ---- routing / token saving / memory jobs
async def routing(req):
    rt, mem = req.app['router'], req.app['mem']
    if req.method == 'POST':
        d = await req.json()
        allowed = {'tiers', 'fallback', 'cheap', 'short_chars', 'ambiguous_chars', 'long_chars', 'very_long_chars', 'pro_keywords',
                   'flash_keywords', 'tool_keywords', 'lite_patterns', 'model_opts', 'classifier', 'hard_keywords', 'code_keywords'}
        bad = set(d) - allowed
        if bad:
            return J({'error': f'unknown keys {sorted(bad)}'}, 400)
        if 'tiers' in d:
            if not isinstance(d['tiers'], dict) or set(d['tiers']) - set(TIER_ORDER) - set(LEGACY):
                return J({'error': 'tiers must be {low, mid, pro, max}'}, 400)
            d['tiers'] = {**rt.norm_tiers((mem.get('routing', {}) or {}).get('tiers') or {}), **rt.norm_tiers(d['tiers'])}
        mem.put('routing', {**(mem.get('routing', {}) or {}), **d})
        req.app['prov'].audit('routing_update', '', ','.join(sorted(d)))
        rt.ensure_models()
    if req.query.get('classify'):
        txt = req.query['classify']
        t, why, amb = rt.classify(txt)
        out = {'tier': t, 'reason': why, 'ambiguous': amb, 'candidates': rt.candidates({}, txt)[2]}
        if req.query.get('rate') == '1':  # also run the LLM rating for ambiguous texts (costs one tiny lite call)
            dd = await rt.decide({}, txt)
            out.update(tier=dd['tier'], reason=dd['reason'], candidates=dd['chain'], route_by=dd['route_by'], route_ms=dd['route_ms'])
        return J(out)
    return J({'config': rt.conf(), 'agent_models': {k: rt.agent_mode(k, v) for k, v in req.app['brain'].agents.items()},
              'log': mem.q('SELECT * FROM routing_log ORDER BY id DESC LIMIT 30')})


async def tiers_api(req):
    """Owner/admin only (guests are blocked by GUEST_OK). GET -> tiers + pickable models per provider.
    PUT {"low": "provider/model" | [primary, fallback...], "mid": ..., "pro": ..., "max": ...} -> saved in settings "routing".tiers.
    Pickable models = models() (enabled providers with a key). New provider (DeepSeek, OpenRouter for muse-ember, ...) =
    add key + enable + list models in Settings > API keys; it then shows up here."""
    if req['role'] not in ('owner', 'admin'):
        return J({'error': 'forbidden'}, 403)
    rt, mem, prov = req.app['router'], req.app['mem'], req.app['prov']
    avail = prov.models()
    cat = await prov.catalog(refresh=req.query.get('refresh') == '1')
    if req.method in ('PUT', 'POST'):
        d = await req.json()
        if not isinstance(d, dict) or not d or set(d) - set(TIER_ORDER):
            return J({'error': 'body must be {low|mid|pro|max: model or [models]}'}, 400)
        new = rt.norm_tiers(d)
        for t, refs in new.items():
            if not refs:
                return J({'error': f'{t}: pick a model'}, 400)
            for m in refs:
                if m not in avail and '/' in m and m.split('/', 1)[1] in (cat.get(m.split('/', 1)[0], {}).get('models') or []):
                    prov.add_model(*m.split('/', 1))
            avail = prov.models()
            bad = [m for m in refs if m not in avail]
            if bad:
                return J({'error': f'{t}: model not available: {bad[0]}'}, 400)
        r = dict(mem.get('routing', {}) or {})
        r['tiers'] = {**rt.norm_tiers(r.get('tiers') or {}), **new}
        mem.put('routing', r)
        prov.audit('tiers_update', '', '; '.join(f'{t}={",".join(v)}' for t, v in new.items()))
        rt.ensure_models()
    by = {}
    for m in avail:
        by.setdefault(m.split('/', 1)[0], []).append(m)
    return J({'order': list(TIER_ORDER), 'guest_tiers': list(GUEST_TIERS), 'tiers': rt.conf()['tiers'], 'models': avail, 'by_provider': by,
              'catalog': [f'{p}/{m}' for p, v in cat.items() for m in (v.get('models') or [])]})


async def agent_models(req):
    """Per-agent model mode: {"<agent>": "auto" | "<provider/model>"} (settings key agent_models)."""
    rt, mem, brain = req.app['router'], req.app['mem'], req.app['brain']
    if req.method == 'POST':
        d = await req.json()
        avail = set(req.app['prov'].models())
        cur = dict(mem.get('agent_models', {}) or {})
        for k, v in (d or {}).items():
            if k not in brain.agents:
                return J({'error': f'unknown agent {k}'}, 400)
            v = (v or 'auto').strip()
            if v != 'auto' and v not in avail:
                return J({'error': f'model not available: {v}'}, 400)
            cur[k] = v
        mem.put('agent_models', cur)
        req.app['prov'].audit('agent_models', '', ','.join(f'{k}={v}' for k, v in sorted((d or {}).items()))[:200])
    return J({k: rt.agent_mode(k, v) for k, v in brain.agents.items()})


async def conv_job(req):
    brain, cid, job = req.app['brain'], req.match_info['cid'], req.match_info['job']
    if not req.app['mem'].conv_get(cid):
        return J({'error': 'not found'}, 404)
    model = req.query.get('model') or None
    if job == 'summarize':
        return J({'summary': await brain.maybe_summarize(cid, force=True, model=model)})
    if job == 'memorize':
        return J({'saved': await brain.consolidate(cid, model=model)})
    return J({'error': 'bad job'}, 400)


async def settings(req):
    mem, key = req.app['mem'], req.match_info['key']
    if key not in ('outreach', 'memory'):
        return J({'error': 'unknown settings key'}, 400)
    if req.method == 'POST':
        d = await req.json()
        if key == 'outreach':
            for k in ('quiet_start', 'quiet_end'):
                if k in d and d[k]:
                    h, m = map(int, str(d[k]).split(':')); assert 0 <= h < 24 and 0 <= m < 60
        mem.put(key, {**(mem.get(key, {}) or {}), **d})
    base = req.app['outreach'].conf() if key == 'outreach' else {'auto': True, 'idle_sec': 900, 'min_new': 6, **(mem.get('memory', {}) or {})}
    out = {'settings': base}
    if key == 'outreach':
        out['outbox'] = mem.q('SELECT id,ts,target,substr(text,1,120) AS text,status,attempts,err,deliver_after,source FROM outbox ORDER BY id DESC LIMIT 30')
        out['quiet_now'] = bool(req.app['outreach'].quiet_until())
    return J(out)


async def outbox_cancel(req):
    return J({'cancelled': req.app['mem'].x("UPDATE outbox SET status='cancelled' WHERE id=? AND status='queued'", (int(req.match_info['id']),))})


async def outbox_send(req):
    d = await req.json()
    try:
        return J({'id': req.app['outreach'].enqueue(d.get('target', ''), d.get('text', ''), source='manual')})
    except ValueError as e:
        return J({'error': str(e)}, 400)


# ---- channel integrations (Discord bots, BlueBubbles) - secrets write-only
async def integrations(req):
    return J(req.app['integ'].list())


async def integration_one(req):
    app, iid = req.app, req.match_info['iid']
    integ = app['integ']
    if not integ._row(iid):
        return J({'error': 'unknown integration'}, 404)
    try:
        act = req.match_info.get('act', '')
        if act in ('secret', 'secret2'):
            if req.method == 'DELETE':
                res = integ.del_secret(iid, act)
            else:
                val = (await req.json()).get('value', '')
                if iid == 'gmail':  # Google shows app passwords as 'abcd efgh ijkl mnop'
                    val = ''.join(str(val or '').split())
                res = integ.set_secret(iid, val, act)
                if iid == 'gmail':
                    app['brain'].gmail._boxes = None
        elif act == 'test':
            if iid == 'imessage':
                return J(await app['bb'].ping())
            if iid == 'gmail':
                g = app['brain'].gmail
                if not g.enabled():
                    return J({'ok': False, 'ms': 0, 'detail': g.status()})
                r = await asyncio.to_thread(g.test)
                integ.set_status('gmail', ('connected · ' if r['ok'] else 'error · ') + r['detail'][:150])
                return J(r)
            r = integ.public(integ._row(iid))
            return J({'ok': r['status'].startswith('connected'), 'detail': r['status']})
        else:
            d = await req.json()
            cfg = d.get('config')
            if cfg is not None and iid.startswith('discord:'):
                cfg = {**{k: [str(x).strip() for x in (cfg.get(k) or []) if str(x).strip().isdigit()] for k in ('allowed_users', 'allowed_channels')},
                       'model': str(cfg.get('model') or '')[:80]}
            if cfg is not None and iid == 'gmail':
                import gmail as GM
                addr = str(cfg.get('address') or '').strip()
                if addr and not GM.EMAIL_RE.match(addr):
                    return J({'error': 'invalid Gmail address'}, 400)
                cfg = {'address': addr}
                app['brain'].gmail._boxes = None
            if cfg is not None and iid == 'imessage':
                hs = {str(k).strip(): v for k, v in (cfg.get('handles') or {}).items() if v in app['brain'].agents and str(k).strip()}
                cfg = {'server_url': str(cfg.get('server_url') or '').strip(), 'handles': hs, 'method': cfg.get('method') or 'apple-script',
                       'model': str(cfg.get('model') or '')[:80]}
            res = integ.update(iid, d.get('enabled'), cfg)
        if iid.startswith('discord:'):
            await app['discord'].reload()
            res = integ.public(integ._row(iid))
        return J(res)
    except ValueError as e:
        return J({'error': str(e)}, 400)


async def bb_hook(req):
    """BlueBubbles webhook. URL: <lightclaw>/hooks/bluebubbles?secret=<webhook secret>"""
    bb = req.app['bb']
    if not bb.check_secret(req.query.get('secret', '')):
        await asyncio.sleep(0.5)
        return J({'error': 'forbidden'}, 403)
    try:
        payload = await req.json()
    except Exception:
        return J({'error': 'bad json'}, 400)
    return J({'result': bb.accept(payload)})


async def healthz(req):
    return J({'ok': True, 't': time.time()})


async def on_start(app):
    app['http'] = aiohttp.ClientSession(connector=aiohttp.TCPConnector(keepalive_timeout=300, limit=20))
    app['mem'] = Memory(DATA / 'lightclaw.sqlite')  # LC_DATA_DIR overrides (smoke tests run on a throwaway copy)
    mem = app['mem']
    app['prov'] = prov = Providers(mem, app['http'], KEY)
    cfg = load_cfg()
    app['router'] = router = Router(mem, cfg, prov)
    app['vec'] = vec = VectorIndex(mem, Path(os.getenv('LC_MODELS_DIR') or ROOT / 'data' / 'models'))
    mem.vectors = vec
    if os.getenv('LC_ENABLE_EMBEDDINGS') == '1':
        app['vec_task'] = asyncio.create_task(vec.start())
    app['brain'] = brain = Brain(mem, cfg, prov, router, vec)
    app['outreach'] = outreach = Outreach(mem); outreach.agents = brain.agents; outreach.start()
    app['workers'] = brain.workers = Workers(mem, brain, outreach)
    app['bridge'] = brain.bridge = Bridge()
    app['sched'] = Scheduler(mem, brain, outreach); app['sched'].start()
    app['integ'] = integ = Integrations(mem, prov.vault, prov.audit)
    brain.gmail.integ = integ; brain.gmail.ensure()  # Gmail credential row (off until the operator sets address + app password)
    app['discord'] = dm = DiscordManager(mem, brain, integ); dm.seed()
    app['bb'] = bb = BlueBubbles(mem, brain, integ, app['http']); bb.seed()
    outreach.discord, outreach.imessage = dm, bb
    app['workers'].resume_all()

    async def keepwarm():  # keep TLS connections to enabled providers warm for low first-token latency
        while True:
            for r in app['mem'].q("SELECT * FROM providers WHERE enabled=1 AND type!='mock'"):
                try:
                    k = prov._key(r)
                    if k and r['base_url']:
                        await prov.compat.warm(r['base_url'], k)
                except Exception:
                    pass
            await asyncio.sleep(240)
    app['warm'] = asyncio.create_task(keepwarm())


async def on_stop(app):
    for t in list(GEN.values()):
        t.cancel()
    await app['workers'].shutdown()   # running workers stay 'running' in DB => resumed on next start
    await app['discord'].shutdown()
    await app['brain'].shell.close()
    await app['brain'].browser.close()  # headless Chrome + loopback guard proxy
    app['warm'].cancel()
    await app['http'].close()


def make_app():
    app = web.Application(middlewares=[guard], client_max_size=16 * 1024 * 1024)
    app.on_startup.append(on_start); app.on_cleanup.append(on_stop)
    r = app.router
    r.add_get('/', index); r.add_post('/login', login); r.add_post('/logout', logout); r.add_get('/healthz', healthz)
    r.add_get('/api/bootstrap', bootstrap); r.add_get('/api/avatar/model/{agent}', avatar_model); r.add_get('/api/state', state)
    r.add_route('*', '/api/convs', convs); r.add_route('*', '/api/convs/{cid}', conv_one)
    r.add_post('/api/convs/{cid}/chat', chat); r.add_post('/api/convs/{cid}/attach', attach_upload)
    r.add_get('/api/convs/{cid}/attachments', attach_get); r.add_get('/api/convs/{cid}/attachments/{aid}', attach_get); r.add_post('/api/convs/{cid}/stop', stop)
    r.add_route('*', '/api/pins', pins); r.add_delete('/api/pins/{id}', pin_del)
    r.add_route('*', '/api/notes', notes); r.add_delete('/api/notes/{id}', note_del)
    r.add_route('*', '/api/workers', workers); r.add_post('/api/workers/{id}/{act}', worker_act)
    r.add_route('*', '/api/automations', autos); r.add_post('/api/automations/{id}/{act}', auto_act)
    r.add_route('*', '/api/providers', providers); r.add_delete('/api/providers/{pid}', provider_one)
    r.add_route('*', '/api/providers/{pid}/key', provider_key); r.add_post('/api/providers/{pid}/test', provider_test)
    r.add_get('/api/usage', usage); r.add_get('/api/websearch', websearch_usage); r.add_get('/api/usage/dashboard', usage_dashboard); r.add_route('*', '/api/prices', prices); r.add_get('/api/audit', audit)
    r.add_route('*', '/api/routing', routing); r.add_route('*', '/api/tiers', tiers_api); r.add_route('*', '/api/agent_models', agent_models); r.add_post('/api/convs/{cid}/job/{job}', conv_job)
    r.add_route('*', '/api/settings/{key}', settings); r.add_post('/api/outbox', outbox_send); r.add_post('/api/outbox/{id}/cancel', outbox_cancel)
    r.add_get('/api/integrations', integrations); r.add_post('/api/integrations/{iid}', integration_one)
    r.add_route('*', '/api/integrations/{iid}/{act}', integration_one)
    r.add_post('/hooks/bluebubbles', bb_hook)
    r.add_post('/api/bridge/hello', bridge_hello); r.add_get('/api/bridge/poll', bridge_poll)
    r.add_post('/api/bridge/result', bridge_result); r.add_get('/api/bridge/status', bridge_status)
    r.add_get('/api/bridge/file/{tok}', bridge_file); r.add_post('/api/bridge/upload/{tok}', bridge_upload)
    r.add_route('*', '/api/bridge/drop', bridge_drop)
    r.add_static('/static/', STATIC, show_index=False)
    return app


if __name__ == '__main__':
    if HOST not in ('127.0.0.1', '::1'):
        raise RuntimeError('This public profile can only bind to a loopback address.')
    web.run_app(make_app(), host=HOST, port=PORT, access_log=None)
