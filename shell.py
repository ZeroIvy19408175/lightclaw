"""Shell + work-dir file tools for LightClaw agents (owner/admin web turns and their workers only).
Host privileges, NOT a sandbox: commands run as the service user. Secret env vars are removed and known secret
values are redacted from output. Every result ends with a location line so the model knows where it is without
any location text in the system prompt; the exec description holds one short static line (prefix-cache friendly)."""
import asyncio, difflib, getpass, hashlib, json, os, re, shutil, signal, socket, subprocess, time, uuid
from pathlib import Path
from config import ROOT, WORK
from toolutil import head_tail

HOST = socket.gethostname().split('.')[0]
USER = getpass.getuser()
HOME = str(Path.home())
SHELL_TOOLS = ('exec', 'job_read', 'job_stop', 'file_read', 'file_write',
               'read_files', 'find_files', 'edit_file', 'apply_patch', 'write_files', 'run_build')
WAIT_SEC = 15          # exec waits this long for the command to finish before returning a job id
MAX_SEC = 300          # hard kill
OUT_CHARS = 16000      # per tool result; head+tail kept when longer (L1: was 4000, head only)
SHELL_BIN = '/bin/bash' if os.access('/bin/bash', os.X_OK) else '/bin/sh'  # exec runs bash (2026-11-26: models write bash syntax)
SECRET_ENV = re.compile(r'(KEY|TOKEN|SECRET|PASS|PW|AUTH|COOKIE|CREDENTIAL)', re.I)
NOT_FOUND = re.compile(r'No such file or directory|cannot access|not found|does not exist|cannot open', re.I)

S, I = {'type': 'string'}, {'type': 'integer'}


def _spec(name, desc, props, req=()):
    return {'type': 'function', 'function': {'name': name, 'description': desc,
            'parameters': {'type': 'object', 'properties': props, 'required': list(req)}}}


_FILE = {'type': 'object', 'properties': {
    'path': S, 'start': I, 'end': I,
    'grep': {'type': 'string', 'description': 'regex; matching lines plus context'},
    'context': I}, 'required': ['path']}
_EDIT = {'type': 'object', 'properties': {'oldText': S, 'newText': S, 'replaceAll': {'type': 'boolean'}}, 'required': ['oldText', 'newText']}
_WFILE = {'type': 'object', 'properties': {
    'path': S, 'content': S,
    'mode': {'type': 'string', 'enum': ['create', 'overwrite', 'append']}}, 'required': ['path', 'content']}
SPECS = {
    'exec': _spec('exec', f'Run a bash command ({SHELL_BIN}; bash syntax works). Host {HOST}, user {USER}, home {HOME}. '
                          'Starts in the session work dir unless cwd is set. Not sandboxed. Optional cwd, env, wait_sec (default 15, max 280), tail. '
                          'Long jobs return job_id: poll job_read.',
                  {'command': S, 'cwd': S, 'env': {'type': 'object', 'additionalProperties': S},
                   'wait_sec': I, 'tail': I}, ['command']),
    'job_read': _spec('job_read', 'Read more output of a running/finished exec job from a byte offset.', {'id': S, 'offset': I}, ['id']),
    'job_stop': _spec('job_stop', 'Stop an exec job and its children.', {'id': S}, ['id']),
    'file_read': _spec('file_read', 'Read a UTF-8 file inside the session work dir (relative path), up to 16000 chars per call (use offset to page).', {'path': S, 'offset': I}, ['path']),
    'file_write': _spec('file_write', 'Write a UTF-8 file inside the session work dir (relative path).', {'path': S, 'content': S}, ['path', 'content']),
    'read_files': _spec('read_files', 'Read UTF-8 files under $HOME (not secrets) with line numbers. Paths are absolute or ~/. Prefer this over cat/sed/nl.',
                        {'files': {'type': 'array', 'maxItems': 10, 'items': _FILE},
                         'max_chars': I}, ['files']),
    'find_files': _spec('find_files', 'Find files under $HOME by glob and optional regex. Returns path, size, mtime, and matching lines. Skips secrets. Prefer this over ls/find/grep.',
                        {'roots': {'type': 'array', 'items': S}, 'glob': S, 'grep': S, 'max_depth': I, 'limit': I}, ['roots']),
    'edit_file': _spec('edit_file', 'Exact-text replace in one file under $HOME (absolute or ~/ path), except secrets and live ~/lightclaw code. No change if oldText is missing or ambiguous. Returns a unified diff.',
                       {'path': S, 'edits': {'type': 'array', 'items': _EDIT}, 'dry_run': {'type': 'boolean'}}, ['path', 'edits']),
    'apply_patch': _spec('apply_patch', 'Apply an OpenClaw patch (*** Begin Patch / Add File / Update File / Delete File / Move to / End Patch). Paths are absolute or ~/. All or nothing. Not for secrets or live ~/lightclaw code.',
                         {'input': S, 'dry_run': {'type': 'boolean'}}, ['input']),
    'write_files': _spec('write_files', 'Create dirs and write several files under $HOME (not secrets, not live ~/lightclaw code). Returns the tree.',
                         {'base': S, 'dirs': {'type': 'array', 'items': S},
                          'files': {'type': 'array', 'maxItems': 30, 'items': _WFILE}}, ['files']),
    'run_build': _spec('run_build', 'Run a build or test to completion (<=300s). Returns exit code, duration, deduped error lines, tail, log path, artifact size and sha256.',
                       {'command': S, 'cwd': S, 'env': {'type': 'object', 'additionalProperties': S},
                        'error_regex': S, 'artifacts': {'type': 'array', 'items': S}}, ['command']),
}


def _under(path, root):
    try:
        path.resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def _is_secret(path):
    path = Path(path)
    if path.name in {'.env', '.webpass', 'master.key'} or path.suffix.lower() in {'.key', '.pem', '.sqlite'}:
        return True
    return path.name == 'vault' or '.ssh' in path.parts


def _live_code(path):
    return _under(path, ROOT) and not _under(path, WORK)


def _secret_values():
    vals = set()
    for f in (ROOT / '.env', ROOT / '.webpass'):
        try:
            for line in f.read_text().splitlines():
                v = line.split('=', 1)[1] if '=' in line and f.name == '.env' else line
                v = v.strip().strip('"\'')
                if len(v) >= 8:
                    vals.add(v)
        except Exception:
            pass
    for k, v in os.environ.items():
        if SECRET_ENV.search(k) and v and len(v) >= 8:
            vals.add(v)
    return sorted(vals, key=len, reverse=True)


class Shell:
    def __init__(self):
        self.jobs = {}
        self._secrets = _secret_values()

    # ---- paths / formatting
    def workdir(self, session):
        base = (WORK / hashlib.sha256(str(session).encode()).hexdigest()[:16]).resolve()
        base.mkdir(parents=True, exist_ok=True)
        return base

    @staticmethod
    def short(p):
        p = str(p)
        return '~' + p[len(HOME):] if p == HOME or p.startswith(HOME + '/') else p

    def loc(self, cwd):
        return f'[{USER}@{HOST} {self.short(cwd)}]'

    def hint(self, session):
        return f'path not found; home is {HOME}; session work dir is {self.short(self.workdir(session))}'

    def redact(self, text):
        for v in self._secrets:
            if v in text:
                text = text.replace(v, '[REDACTED]')
        return text

    def _wd_path(self, session, path):
        base = self.workdir(session)
        target = (base / os.path.expanduser(path)).resolve()
        if not target.is_relative_to(base):
            raise PermissionError(f'path {path!r} is outside the session work dir {self.short(base)}; file_read/file_write only work '
                                  f'inside it (use exec, e.g. cat/ls, for other paths such as {self.short(HOME)})')
        return target

    # ---- jobs
    async def _kill(self, job):
        p = job['proc']
        if p.returncode is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await p.wait()

    async def _watch(self, job):
        try:
            await asyncio.wait_for(asyncio.shield(job['proc'].wait()), MAX_SEC)
        except asyncio.TimeoutError:
            job['timed_out'] = True
            await self._kill(job)

    def _read(self, job, offset):
        with open(job['log'], 'rb') as f:
            f.seek(offset)
            raw = f.read(OUT_CHARS * 2)
        return raw

    def _cwd_of(self, job):
        try:
            c = Path(job['cwdfile']).read_text().strip()
            return c or job['start']
        except Exception:
            return job['start']

    def _result(self, session, job, offset=0, tail=None):
        if tail:
            with open(job['log'], 'rb') as f:
                f.seek(0, os.SEEK_END)
                end = f.tell()
                f.seek(max(0, end - 200_000))
                raw = f.read()
            next_offset = end
        else:
            raw = self._read(job, offset)
            next_offset = offset + len(raw)
        text = self.redact(raw.decode('utf-8', 'replace'))
        if tail:
            text = '\n'.join(text.splitlines()[-int(tail):])
        elif job['proc'].returncode is not None:  # finished job with much more output than the read window: show the real END too
            with open(job['log'], 'rb') as f:
                f.seek(0, os.SEEK_END)
                end = f.tell()
                if end - next_offset > OUT_CHARS // 2:
                    f.seek(end - OUT_CHARS // 2)
                    tail_text = self.redact(f.read().decode('utf-8', 'replace'))
                    head_text = text[:OUT_CHARS // 2]
                    next_offset = offset + len(head_text.encode('utf-8'))  # job_read can continue with the middle from here
                    text = (head_text + f'\n…[~{end - next_offset} bytes not shown: job_read with next_offset for the middle, or exec tail]…\n' + tail_text)
        if len(text) > OUT_CHARS + 400:  # keep head AND tail: the end of a build/test log is usually what matters
            text = head_tail(text, OUT_CHARS, '…[{n} chars truncated from the middle; narrow the command, use exec tail, or job_read with next_offset]…')
        rc = job['proc'].returncode
        out = {'output': text, 'exit_code': rc, 'running': rc is None, 'next_offset': next_offset, 'job_id': job['id']}
        if job.get('timed_out'):
            out['timed_out'] = True
        if rc not in (0, None) and NOT_FOUND.search(text):
            out['hint'] = self.hint(session)
        cwd = self._cwd_of(job) if rc is not None else job['start']
        out['output'] = (out['output'].rstrip('\n') + '\n' if out['output'].strip() else '') + self.loc(cwd)
        return out

    async def run(self, session, name, a):
        try:
            return await self._run(session, name, a or {})
        except FileNotFoundError:
            return {'error': self.hint(session), 'location': self.loc(self.workdir(session))}
        except PermissionError as e:
            return {'error': str(e), 'location': self.loc(self.workdir(session))}
        except Exception as e:
            return {'error': self.redact(f'{type(e).__name__}: {e}')[:500], 'location': self.loc(self.workdir(session))}

    async def _run(self, session, name, a):
        if name == 'exec':
            cmd = str(a.get('command') or '').strip()
            if not cmd:
                raise ValueError('empty command')
            wait = WAIT_SEC if a.get('wait_sec') is None else int(a.get('wait_sec'))
            if wait < 0 or wait > 280:
                raise ValueError('wait_sec must be 0..280')
            tail = a.get('tail')
            if tail is not None:
                tail = int(tail)
                if tail < 1 or tail > 400:
                    raise ValueError('tail must be 1..400')
            job = await self._spawn(session, cmd, self._start_dir(session, a.get('cwd')), self._env_extra(a.get('env')), wait)
            return self._result(session, job, tail=tail)
        if name == 'run_build':
            return await self._run_build(session, a)
        if name == 'read_files':
            return await asyncio.to_thread(self._read_files, session, a)
        if name == 'find_files':
            return await asyncio.to_thread(self._find_files, session, a)
        if name == 'edit_file':
            return await asyncio.to_thread(self._edit_file, session, a)
        if name == 'apply_patch':
            return await asyncio.to_thread(self._apply_patch, session, a)
        if name == 'write_files':
            return await asyncio.to_thread(self._write_files, session, a)
        if name in ('job_read', 'job_stop'):
            job = self.jobs.get(str(a.get('id')))
            if not job or job['session'] != session:
                raise ValueError('job not found in this session (jobs do not survive a restart)')
            if name == 'job_stop':
                await self._kill(job)
            return self._result(session, job, max(0, int(a.get('offset') or 0)))
        if name == 'file_read':
            p = self._wd_path(session, a.get('path') or '')
            text = await asyncio.to_thread(p.read_text, encoding='utf-8')
            off = max(0, int(a.get('offset') or 0))
            return {'text': self.redact(text[off:off + OUT_CHARS]), 'total_chars': len(text), 'location': self.loc(p.parent)}
        if name == 'file_write':
            p = self._wd_path(session, a.get('path') or '')
            p.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(p.write_text, str(a.get('content') or ''), encoding='utf-8')
            return {'bytes': p.stat().st_size, 'path': self.short(p), 'location': self.loc(p.parent)}
        raise ValueError('unknown shell tool')

    def _abs(self, session, path, base=None):
        raw = os.path.expanduser(str(path or ''))
        p = Path(raw)
        if not p.is_absolute():
            p = Path(base if base is not None else self.workdir(session)) / p
        return p.resolve()

    def _write_roots(self):
        listed = ['~']
        try:
            listed = (json.loads((ROOT / 'agents.json').read_text()).get('fs') or {}).get('write_roots') or ['~']
        except Exception:
            pass
        return [Path(os.path.expanduser(str(r))).resolve() for r in listed]

    def _check_read(self, session, path):
        target = self._abs(session, path)
        if not _under(target, HOME):
            raise PermissionError(f'read path {path!r} is outside $HOME')
        if _is_secret(target):
            raise PermissionError(f'refusing secret path {self.short(target)}')
        return target

    def _check_write(self, session, path, base=None):
        target = self._abs(session, path, base)
        if not _under(target, HOME):
            raise PermissionError(f'write path {path!r} is outside $HOME')
        if _is_secret(target):
            raise PermissionError(f'refusing secret path {self.short(target)}')
        if _live_code(target):
            raise PermissionError(f'refusing live LightClaw code {self.short(target)}')
        if not any(_under(target, r) for r in self._write_roots()):
            raise PermissionError(f'write path {path!r} is outside write roots')
        return target

    def _start_dir(self, session, cwd):
        if not cwd:
            return self.workdir(session)
        target = self._abs(session, cwd)
        if not target.is_dir():
            raise FileNotFoundError(str(target))
        if not _under(target, HOME):
            raise PermissionError('cwd must be under $HOME')
        if _is_secret(target):
            raise PermissionError('cwd is a secret path')
        return target

    def _env_extra(self, extra):
        env = {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}
        env['HOME'] = HOME
        env.pop('BASH_ENV', None)
        env.pop('ENV', None)
        if not extra:
            return env
        if not isinstance(extra, dict):
            raise ValueError('env must be an object')
        for k, v in extra.items():
            if SECRET_ENV.search(str(k)):
                raise PermissionError(f'refusing secret-looking env name {k}')
            env[str(k)] = str(v)
        return env

    async def _spawn(self, session, cmd, wd, env, wait):
        if sum(j['proc'].returncode is None for j in self.jobs.values()) >= 4:
            raise ValueError('maximum four running jobs; job_stop one first')
        jid = uuid.uuid4().hex[:10]
        jobdir = WORK / '_jobs'
        jobdir.mkdir(exist_ok=True)
        log, cwdfile = jobdir / f'{jid}.log', jobdir / f'{jid}.cwd'
        script = f'{cmd}\n__lc_rc=$?; pwd > {cwdfile}; exit $__lc_rc'
        with open(log, 'wb') as out:
            proc = await asyncio.create_subprocess_exec(SHELL_BIN, '-c', script, cwd=str(wd), env=env, stdout=out,
                                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        job = {'id': jid, 'proc': proc, 'session': session, 'log': log, 'cwdfile': cwdfile, 'start': str(wd), 'cmd': cmd[:200], 't': time.time()}
        self.jobs[jid] = job
        job['watch'] = asyncio.create_task(self._watch(job))
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), wait)
        except asyncio.TimeoutError:
            pass
        self._gc()
        return job

    def _diff(self, path, old, new):
        return ''.join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), fromfile=self.short(path), tofile=self.short(path)))

    def _backup(self, paths):
        dest = WORK / '_edits' / (time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:6])
        dest.mkdir(parents=True)
        for i, p in enumerate(paths):
            p = Path(p)
            if p.is_file():
                shutil.copy2(p, dest / f'{i}-{p.name}')
        return dest

    def _read_files(self, session, a):
        files = a.get('files') or []
        if not isinstance(files, list) or not files:
            raise ValueError('files required')
        cap = a.get('max_chars')
        cap = 16000 if cap is None else min(40000, max(1000, int(cap)))
        blocks, meta, used = [], [], 0
        for spec in files[:10]:
            if not isinstance(spec, dict):
                raise ValueError('files items must be objects')
            p = self._check_read(session, spec.get('path'))
            if not p.is_file():
                raise ValueError(f'not found: {self.short(p)}')
            lines = p.read_bytes()[:2_000_000].decode('utf-8', 'replace').splitlines()
            start = max(1, int(spec.get('start') or 1))
            end = int(spec.get('end') or start + 199)
            if end < start:
                end = start
            end = min(end, start + 1999)
            grep = spec.get('grep')
            if grep:
                if len(str(grep)) > 200:
                    raise ValueError('grep too long')
                rx = re.compile(str(grep))
                ctxn = min(10, max(0, int(spec.get('context') or 3)))
                hit = set()
                for i, line in enumerate(lines, 1):
                    if rx.search(line):
                        hit.update(range(max(1, i - ctxn), min(len(lines), i + ctxn) + 1))
                chosen = sorted(hit)
            else:
                chosen = list(range(start, min(end, len(lines)) + 1))
            body, truncated, prev = [], False, None
            for n in chosen:
                if n < 1 or n > len(lines):
                    continue
                row = f'{n:6}|{lines[n - 1]}'
                if used + len(row) + 1 > cap:
                    truncated = True
                    break
                if prev is not None and n > prev + 1:
                    body.append('------')
                body.append(row)
                used += len(row) + 1
                prev = n
            header = f'--- {self.short(p)} ({len(lines)} lines)' + (' [truncated]' if truncated else '')
            blocks.append(header + ('\n' + '\n'.join(body) if body else ''))
            meta.append({'path': self.short(p), 'lines': len(lines), 'truncated': truncated})
        return {'text': self.redact('\n'.join(blocks)), 'files': meta, 'location': self.loc(self.workdir(session))}

    def _match_glob(self, path, base, pattern):
        if not pattern:
            return True
        try:
            rel = path.name if path == base else str(path.relative_to(base))
        except ValueError:
            rel = path.name
        if '/' not in pattern and '**' not in pattern:
            return Path(path.name).match(pattern)
        return Path(rel).match(pattern)

    def _iter_files(self, base, max_depth):
        skip = {'.git', '__pycache__', '.venv', 'node_modules', '.cache'}
        base = base.resolve()
        if base.is_file():
            if _under(base, HOME) and not _is_secret(base):
                yield base
            return
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            current = Path(dirpath)
            try:
                depth = len(current.resolve().relative_to(base).parts)
            except ValueError:
                dirnames[:] = []
                continue
            if not _under(current, HOME) or _is_secret(current):
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in skip and not _is_secret(current / d)]
            if depth >= max_depth:
                dirnames[:] = []
            for name in filenames:
                p = current / name
                if _is_secret(p):
                    continue
                try:
                    rp = p.resolve()
                except OSError:
                    continue
                if rp.is_file() and _under(rp, HOME) and not _is_secret(rp):
                    yield rp

    def _find_files(self, session, a):
        roots = a.get('roots') or []
        if not isinstance(roots, list) or not roots:
            raise ValueError('roots required')
        pattern = str(a.get('glob') or '')
        rx = None
        if a.get('grep'):
            if len(str(a.get('grep'))) > 200:
                raise ValueError('grep too long')
            rx = re.compile(str(a.get('grep')))
        max_depth = 8 if a.get('max_depth') is None else min(20, max(0, int(a.get('max_depth'))))
        limit = 50 if a.get('limit') is None else min(200, max(1, int(a.get('limit'))))
        found, scanned, truncated, chars = [], 0, False, 0
        for root in roots[:8]:
            base = self._check_read(session, root)
            if not base.exists():
                raise ValueError(f'not found: {self.short(base)}')
            for p in self._iter_files(base, max_depth):
                scanned += 1
                if scanned > 20000:
                    truncated = True
                    break
                if not self._match_glob(p, base if base.is_dir() else p.parent, pattern):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                matches = []
                if rx is not None:
                    if st.st_size > 2_000_000:
                        continue
                    data = p.read_bytes()[:2_000_000]
                    if b'\0' in data[:8192]:
                        continue
                    for i, line in enumerate(data.decode('utf-8', 'replace').splitlines(), 1):
                        if rx.search(line):
                            matches.append(f'{i}:{line[:200]}')
                            if len(matches) >= 8:
                                break
                    if not matches:
                        continue
                row = {'path': self.short(p), 'size': st.st_size, 'mtime': int(st.st_mtime)}
                if rx is not None:
                    row['matches'] = [self.redact(m) for m in matches]
                blob = len(row['path']) + sum(len(m) for m in row.get('matches', []))
                if chars + blob > 16000:
                    truncated = True
                    break
                chars += blob
                found.append(row)
                if len(found) >= limit:
                    truncated = True
                    break
            if truncated:
                break
        return {'files': found, 'count': len(found), 'truncated': truncated, 'location': self.loc(self.workdir(session))}

    def _edit_file(self, session, a):
        p = self._check_write(session, a.get('path'))
        if not p.is_file():
            raise ValueError(f'not found: {self.short(p)}')
        original = p.read_text(encoding='utf-8')
        text, edits = original, a.get('edits') or []
        if not edits:
            raise ValueError('edits required')
        for ed in edits:
            if not isinstance(ed, dict):
                raise ValueError('edit must be an object')
            old = ed.get('oldText')
            new = ed.get('newText')
            if not isinstance(old, str) or old == '' or not isinstance(new, str):
                raise ValueError('oldText and newText must be strings')
            n = text.count(old)
            if n == 0:
                raise ValueError('oldText not found')
            if n > 1 and not ed.get('replaceAll'):
                raise ValueError(f'oldText is ambiguous ({n} matches)')
            text = text.replace(old, new) if ed.get('replaceAll') else text.replace(old, new, 1)
        diff = self._diff(p, original, text)
        if a.get('dry_run'):
            return {'dry_run': True, 'changed': text != original, 'diff': diff, 'path': self.short(p), 'location': self.loc(p.parent)}
        out = {'changed': text != original, 'diff': diff, 'path': self.short(p), 'location': self.loc(p.parent)}
        if text != original:
            out['backup'] = self.short(self._backup([p]))
            p.write_text(text, encoding='utf-8')
        return out

    def _parse_patch(self, text):
        lines = str(text or '').splitlines()
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines or lines[0].strip() != '*** Begin Patch':
            raise ValueError('patch must start with *** Begin Patch')
        if lines[-1].strip() != '*** End Patch':
            raise ValueError('patch must end with *** End Patch')
        ops, i, n = [], 1, len(lines) - 1
        while i < n:
            line = lines[i]
            if line.startswith('*** Add File:'):
                path, i, body = line.split(':', 1)[1].strip(), i + 1, []
                while i < n and not lines[i].startswith('***'):
                    if not lines[i].startswith('+'):
                        raise ValueError('Add File line must start with +')
                    body.append(lines[i][1:])
                    i += 1
                ops.append(('add', path, '\n'.join(body) + ('\n' if body else '')))
            elif line.startswith('*** Delete File:'):
                ops.append(('delete', line.split(':', 1)[1].strip()))
                i += 1
            elif line.startswith('*** Update File:'):
                path = line.split(':', 1)[1].strip()
                i += 1
                move = None
                if i < n and lines[i].startswith('*** Move to:'):
                    move = lines[i].split(':', 1)[1].strip()
                    i += 1
                if i >= n or not lines[i].startswith('@@'):
                    raise ValueError(f'Update File {path} needs a @@ hunk')
                hunks = []
                while i < n and lines[i].startswith('@@'):
                    i += 1
                    hunk = []
                    while i < n and not lines[i].startswith('@@') and not lines[i].startswith('***'):
                        hunk.append(lines[i])
                        i += 1
                    hunks.append(hunk)
                ops.append(('update', path, hunks, move))
            else:
                raise ValueError(f'bad patch line: {line[:120]}')
        if not ops:
            raise ValueError('empty patch')
        return ops

    def _apply_hunks(self, text, hunks):
        raw = text.splitlines()
        for hunk in hunks:
            old, new = [], []
            for h in hunk:
                if h.startswith('\\'):
                    continue
                if h.startswith('+'):
                    new.append(h[1:])
                elif h.startswith('-'):
                    old.append(h[1:])
                else:
                    ctx = h[1:] if h.startswith(' ') else h
                    old.append(ctx)
                    new.append(ctx)
            if not old:
                if not new:
                    raise ValueError('empty hunk')
                raw.extend(new)
                continue
            found = None
            for i in range(len(raw) - len(old) + 1):
                if raw[i:i + len(old)] == old:
                    if found is not None:
                        raise ValueError('hunk context matches more than once')
                    found = i
            if found is None:
                raise ValueError('hunk context not found')
            raw[found:found + len(old)] = new
        out = '\n'.join(raw)
        if text.endswith('\n'):
            out += '\n'
        return out

    def _apply_patch(self, session, a):
        ops = self._parse_patch(a.get('input') or '')
        disk, virtual = {}, {}

        def load(p):
            if p in virtual:
                return virtual[p]
            if p not in disk:
                disk[p] = p.read_text(encoding='utf-8') if p.is_file() else None
            return disk[p]

        for op in ops:
            kind = op[0]
            if kind == 'add':
                _, rel, content = op
                if len(content) > 500_000:
                    raise ValueError('file too large')
                p = self._check_write(session, rel)
                if load(p) is not None:
                    raise ValueError(f'add target exists: {self.short(p)}')
                virtual[p] = content
            elif kind == 'delete':
                p = self._check_write(session, op[1])
                if load(p) is None:
                    raise ValueError(f'delete target missing: {self.short(p)}')
                virtual[p] = None
            else:
                _, rel, hunks, move = op
                p = self._check_write(session, rel)
                cur = load(p)
                if cur is None:
                    raise ValueError(f'update target missing: {self.short(p)}')
                updated = self._apply_hunks(cur, hunks)
                if move:
                    dest = self._check_write(session, move)
                    if load(dest) is not None:
                        raise ValueError(f'move target exists: {self.short(dest)}')
                    virtual[dest] = updated
                    virtual[p] = None
                else:
                    virtual[p] = updated
        diffs = []
        touched = set(disk) | set(virtual)
        for p in touched:
            before = disk.get(p)
            if before is None and p not in disk:
                before = p.read_text(encoding='utf-8') if p.is_file() else None
            after = virtual.get(p, before)
            if before == after:
                continue
            if after is None:
                diffs.append(self._diff(p, before or '', ''))
            elif before is None:
                diffs.append(self._diff(p, '', after))
            else:
                diffs.append(self._diff(p, before, after))
        diff = '\n'.join(d for d in diffs if d)
        if a.get('dry_run'):
            return {'dry_run': True, 'diff': diff, 'files': [self.short(p) for p in virtual], 'location': self.loc(self.workdir(session))}
        bak = self._backup([p for p in virtual if p.is_file()])
        for p, content in virtual.items():
            if content is not None:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding='utf-8')
        for p, content in virtual.items():
            if content is None and p.exists():
                p.unlink()
        return {'diff': diff, 'files': [self.short(p) for p in virtual], 'backup': self.short(bak), 'location': self.loc(self.workdir(session))}

    def _write_files(self, session, a):
        base = self._check_write(session, a.get('base') or self.workdir(session))
        base.mkdir(parents=True, exist_ok=True)
        if not base.is_dir():
            raise ValueError('base is not a directory')
        for d in (a.get('dirs') or [])[:30]:
            self._check_write(session, d, base).mkdir(parents=True, exist_ok=True)
        files = a.get('files') or []
        if not isinstance(files, list) or not files:
            raise ValueError('files required')
        if len(files) > 30:
            raise ValueError('at most 30 files')
        planned = []
        for spec in files:
            if not isinstance(spec, dict):
                raise ValueError('files items must be objects')
            content = spec.get('content')
            if not isinstance(content, str):
                raise ValueError('content must be a string')
            if len(content) > 500_000:
                raise ValueError('content too large')
            mode = spec.get('mode') or 'overwrite'
            if mode not in ('create', 'overwrite', 'append'):
                raise ValueError('mode must be create, overwrite, or append')
            p = self._check_write(session, spec.get('path'), base)
            if mode == 'create' and p.exists():
                raise ValueError(f'exists: {self.short(p)}')
            planned.append((p, mode, content))
        written = []
        for p, mode, content in planned:
            p.parent.mkdir(parents=True, exist_ok=True)
            if mode == 'append' and p.is_file():
                p.write_text(p.read_text(encoding='utf-8') + content, encoding='utf-8')
            else:
                p.write_text(content, encoding='utf-8')
            written.append(self.short(p))
        return {'tree': written, 'base': self.short(base), 'location': self.loc(base)}

    async def _run_build(self, session, a):
        cmd = str(a.get('command') or '').strip()
        if not cmd:
            raise ValueError('empty command')
        wd = self._start_dir(session, a.get('cwd'))
        t0 = time.time()
        job = await self._spawn(session, cmd, wd, self._env_extra(a.get('env')), MAX_SEC - 1)
        raw = Path(job['log']).read_bytes()
        text = self.redact((raw[-400_000:] if len(raw) > 400_000 else raw).decode('utf-8', 'replace'))
        rx_src = str(a.get('error_regex') or r'error|warning|fail|exception|Traceback')
        if len(rx_src) > 200:
            raise ValueError('error_regex too long')
        rx = re.compile(rx_src, re.I)
        errors, seen = [], set()
        for line in text.splitlines():
            s = line.strip()
            if s and rx.search(s) and s not in seen:
                seen.add(s)
                errors.append(s[:300])
                if len(errors) >= 60:
                    break
        arts = []
        for pattern in (a.get('artifacts') or [])[:20]:
            pat = str(pattern)
            if pat.startswith('/') or '..' in Path(pat).parts:
                raise PermissionError(f'artifact glob must stay under cwd: {pat}')
            for p in sorted(wd.glob(pat))[:30]:
                if not p.is_file():
                    continue
                size = p.stat().st_size
                digest = hashlib.sha256(p.read_bytes()).hexdigest() if size <= 50_000_000 else None
                arts.append({'path': self.short(p), 'size': size, 'sha256': digest})
        rc = job['proc'].returncode
        return {'exit_code': rc, 'running': rc is None, 'seconds': round(time.time() - t0, 2), 'errors': errors,
                'tail': '\n'.join(text.splitlines()[-40:])[-4000:], 'log': self.short(job['log']), 'artifacts': arts,
                'timed_out': bool(job.get('timed_out')), 'job_id': job['id'],
                'location': self.loc(self._cwd_of(job) if rc is not None else wd)}

    def _gc(self):
        old = [k for k, j in self.jobs.items() if j['proc'].returncode is not None and time.time() - j['t'] > 3600]
        for k in old:
            j = self.jobs.pop(k)
            for f in (j['log'], j['cwdfile']):
                try:
                    Path(f).unlink()
                except Exception:
                    pass

    async def close(self):
        for j in list(self.jobs.values()):
            await self._kill(j)
            j['watch'].cancel()


_BARE = r'ls|ll|pwd|df|du|ps|uptime|whoami|uname|hostname|cat|grep|rg|head|tail|systemctl|journalctl|nvidia-smi|crontab|lsblk|free'
_ANY = _BARE + r'|find|less|top|htop|docker|git|python3?|pip|npm|node|curl|wget|ping|ss|netstat|mkdir|rm|cp|mv|chmod|chown|touch|tar|unzip|wc|sqlite3|which'
SHELL_HINT_RE = re.compile(
    r'`[^`\n]{1,200}`'                                                  # backticked command
    rf'|(^|\n)\s*({_BARE})(\s|$)'                                       # line starting with a common command
    rf'|\b({_ANY})\s+(-{{1,2}}\w|[~./]\S)'                              # command + flag or path
    rf'|\b({_ANY})\s*(해|좀|돌려|쳐|실행|명령|결과|출력)'                     # "ls 해봐", "df 결과"
    r'|\b(git|docker|systemctl|pip|npm)\s+(status|ps|log|logs|diff|pull|images|list|install|restart|start|stop)\b'
    r'|(^|\s)~?/[\w.\-]+(/[\w.\-]*)+|(^|\s)~/[\w.\-]*'                    # paths like /home/x/y, ~/dir
    r'|\b(run|execute)\s+(the\s+|this\s+)?(command|script)|명령어?\s*(실행|돌려|쳐)|터미널|셸에서|쉘에서|\bin the shell\b|실행해\s?봐',
    re.I)


def needs_shell(text):
    """Cheap heuristic: does this request clearly need the shell? (commands, backticks, paths, 'run the command'...)"""
    t = text or ''
    if len(t) > 4000:
        t = t[:4000]
    return bool(SHELL_HINT_RE.search(t))
