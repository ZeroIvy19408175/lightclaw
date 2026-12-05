"""LightClaw v0.1 memory: one SQLite file shared by every agent.

Swap point for the vector backend (Risumemory-Backend):
replace Memory.search_notes(query, k) / Memory.add_note(...) with calls to that service.
Everything else only calls those two methods.
"""
import json, re, sqlite3, time, uuid


def _id(n=10):
    return uuid.uuid4().hex[:n]


class Memory:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS convs(id TEXT PRIMARY KEY, title TEXT, agent TEXT, created REAL, updated REAL, unread INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS msgs(id INTEGER PRIMARY KEY, conv TEXT, role TEXT, agent TEXT, kind TEXT DEFAULT 'chat', body TEXT, meta TEXT, created REAL);
        CREATE INDEX IF NOT EXISTS msgs_conv ON msgs(conv, id);
        CREATE TABLE IF NOT EXISTS turn_trail(msg_id INTEGER PRIMARY KEY, conv TEXT, payload TEXT, created REAL);
        CREATE INDEX IF NOT EXISTS trail_conv ON turn_trail(conv, msg_id);
        CREATE TABLE IF NOT EXISTS pins(id TEXT PRIMARY KEY, body TEXT, created REAL);
        CREATE TABLE IF NOT EXISTS notes(id TEXT PRIMARY KEY, title TEXT, body TEXT, created REAL);
        CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(id UNINDEXED, title, body, tokenize='trigram');
        CREATE TABLE IF NOT EXISTS workers(id TEXT PRIMARY KEY, conv TEXT, agent TEXT, task TEXT, status TEXT, progress TEXT, result TEXT, created REAL, updated REAL);
        CREATE TABLE IF NOT EXISTS automations(id TEXT PRIMARY KEY, name TEXT, agent TEXT, conv TEXT, prompt TEXT, every_sec INTEGER, at_hhmm TEXT,
            enabled INTEGER DEFAULT 1, model TEXT, last_run REAL, next_run REAL, last_status TEXT);
        CREATE TABLE IF NOT EXISTS sessions(tok TEXT PRIMARY KEY, created REAL);
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS conv_summary(conv TEXT PRIMARY KEY, upto_id INTEGER, body TEXT, updated REAL);
        CREATE TABLE IF NOT EXISTS conv_memo(conv TEXT PRIMARY KEY, upto_id INTEGER, updated REAL);
        CREATE TABLE IF NOT EXISTS routing_log(id INTEGER PRIMARY KEY, ts REAL, conv TEXT, agent TEXT, tier TEXT, reason TEXT, chosen TEXT, fallback TEXT);
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, ts REAL, target TEXT, text TEXT, status TEXT, attempts INTEGER DEFAULT 0,
            deliver_after REAL, err TEXT, source TEXT);
        CREATE TABLE IF NOT EXISTS integrations(id TEXT PRIMARY KEY, kind TEXT, agent TEXT, secret_enc BLOB, secret_hint TEXT,
            secret2_enc BLOB, enabled INTEGER DEFAULT 0, config TEXT, status TEXT, updated REAL);
        CREATE TABLE IF NOT EXISTS links(kind TEXT, ext TEXT, conv TEXT, PRIMARY KEY(kind, ext));
        CREATE TABLE IF NOT EXISTS note_vecs(note_id TEXT PRIMARY KEY, model TEXT, vec BLOB);
        CREATE TABLE IF NOT EXISTS attachments(id TEXT PRIMARY KEY, conv TEXT, msg_id INTEGER, name TEXT, mime TEXT, kind TEXT, size INTEGER,
            chars INTEGER, path TEXT, summary TEXT, created REAL);
        CREATE INDEX IF NOT EXISTS att_conv ON attachments(conv, msg_id);
        ''')
        for col in ('msgs_json TEXT', 'queue_json TEXT', 'steps INTEGER DEFAULT 0', 'model TEXT', 'target TEXT', 'resumes INTEGER DEFAULT 0'):
            self._addcol('workers', col)
        self._addcol('automations', 'target TEXT')
        self._addcol('notes', 'important INTEGER DEFAULT 0')
        self._addcol('notes', 'source TEXT')
        self._addcol('convs', 'owner TEXT')  # NULL = the operator/admin; else IvyCloud user id of a guest

    def _addcol(self, table, coldef):
        try:
            with self.db:
                self.db.execute(f'ALTER TABLE {table} ADD COLUMN {coldef}')
        except sqlite3.OperationalError:
            pass

    # ---- settings (JSON values)
    def get(self, k, default=None):
        r = self.q('SELECT v FROM settings WHERE k=?', (k,))
        return json.loads(r[0]['v']) if r else default

    def put(self, k, v):
        self.x('INSERT OR REPLACE INTO settings VALUES (?,?)', (k, json.dumps(v, ensure_ascii=False)))

    def q(self, sql, args=()):
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.db:
            return self.db.execute(sql, args).rowcount

    # ---- sessions (login survives restarts)
    def session_add(self, tok):
        self.x('INSERT INTO sessions VALUES (?,?)', (tok, time.time()))

    def session_ok(self, tok):
        return bool(tok) and bool(self.q('SELECT 1 FROM sessions WHERE tok=? AND created>?', (tok, time.time() - 30 * 86400)))

    def session_del(self, tok):
        self.x('DELETE FROM sessions WHERE tok=?', (tok,))

    # ---- conversations
    def conv_create(self, title='New chat', agent=None, owner=None):
        cid, now = _id(), time.time()
        self.x('INSERT INTO convs(id,title,agent,created,updated,unread,owner) VALUES (?,?,?,?,?,0,?)', (cid, title[:80], agent, now, now, owner))
        return self.conv_get(cid)

    def conv_get(self, cid):
        r = self.q('SELECT * FROM convs WHERE id=?', (cid,))
        return r[0] if r else None

    def conv_list(self, owner=None, scoped=False):
        if scoped:  # web UI: owner=None -> admin's own convs; owner=<id> -> that guest's convs
            if owner is None:
                return self.q('SELECT * FROM convs WHERE owner IS NULL ORDER BY updated DESC')
            return self.q('SELECT * FROM convs WHERE owner=? ORDER BY updated DESC', (owner,))
        return self.q('SELECT * FROM convs ORDER BY updated DESC')

    def conv_owner(self, cid):
        r = self.q('SELECT owner FROM convs WHERE id=?', (cid,))
        return r[0]['owner'] if r else None

    def conv_update(self, cid, **kw):
        for k, v in kw.items():
            if k in ('title', 'agent'):
                self.x(f'UPDATE convs SET {k}=? WHERE id=?', (v, cid))
        return self.conv_get(cid)

    def conv_delete(self, cid):
        try:
            import shutil, attach
            shutil.rmtree(attach.UPLOADS / cid, ignore_errors=True)
        except Exception:
            pass
        for t in ('msgs', 'links', 'conv_summary', 'conv_memo', 'attachments', 'turn_trail'):
            self.x(f'DELETE FROM {t} WHERE conv=?', (cid,))
        return self.x('DELETE FROM convs WHERE id=?', (cid,))

    def conv_read(self, cid):
        self.x('UPDATE convs SET unread=0 WHERE id=?', (cid,))

    # ---- messages
    def msg_add(self, conv, role, body, agent=None, kind='chat', unread=False, meta=None):
        now = time.time()
        with self.db:
            cur = self.db.execute('INSERT INTO msgs(conv,role,agent,kind,body,meta,created) VALUES (?,?,?,?,?,?,?)',
                                  (conv, role, agent, kind, body, meta, now))
            self.db.execute('UPDATE convs SET updated=?, unread=unread+? WHERE id=?', (now, 1 if unread else 0, conv))
        return cur.lastrowid

    # ---- L2: tool-call trail of a turn (assistant tool_calls + tool results), replayed in front of the final answer
    def trail_add(self, conv, msg_id, payload):
        self.x('INSERT OR REPLACE INTO turn_trail(msg_id,conv,payload,created) VALUES (?,?,?,?)', (msg_id, conv, payload, time.time()))

    def with_trails(self, conv, hist, budget_tokens, count):
        """hist = history() rows (oldest->newest, with 'id'). Returns provider messages (no ids) where assistant answers that
        used tools are preceded by their stored, pair-repaired tool trail. Newest trails first within budget_tokens; a trail that
        does not fit is shrunk once, then skipped. A trail is never put at the very start of the window (no leading orphans)."""
        import trail as T
        ids = [h['id'] for h in hist if h['role'] == 'assistant']
        got = {}
        if ids and budget_tokens > 0:
            q = ','.join('?' * len(ids))
            for r in self.q(f'SELECT msg_id,payload FROM turn_trail WHERE conv=? AND msg_id IN ({q})', (conv, *ids)):
                got[r['msg_id']] = r['payload']
        import prune as P
        chosen, used, kept = {}, 0, 0
        for h in reversed(hist):
            if h['id'] not in got or h is hist[0]:
                continue
            items = T.loads(got[h['id']])
            if not items:
                continue
            kept += 1
            if kept > 3:  # L3 soft-trim: results of older turns (not the newest 3 tool turns) keep head+tail only
                items = P.soft_trim(items)
            n = T.tokens(items, count)
            if used + n > budget_tokens:
                items = T.shrink(items)
                n = T.tokens(items, count)
                if used + n > budget_tokens:
                    continue
            used += n
            chosen[h['id']] = items
        if used > budget_tokens * 0.5 and len(chosen) > 3:  # L3 hard-clear: tool results take over half the budget -> clear the oldest ones
            for hid in sorted(chosen)[:max(0, len(chosen) - 3)]:
                chosen[hid] = P.hard_clear(chosen[hid])
                used = sum(T.tokens(v, count) for v in chosen.values())
                if used <= budget_tokens * 0.5:
                    break
        out = []
        for h in hist:
            out += chosen.get(h['id'], [])
            out.append({k: v for k, v in h.items() if k != 'id'})
        return out

    def messages(self, conv, limit=300):
        return self.q('SELECT * FROM (SELECT * FROM msgs WHERE conv=? ORDER BY id DESC LIMIT ?) ORDER BY id', (conv, limit))

    def recent(self, conv, n=12, max_chars=6000):
        """Last N chat messages for the prompt, trimmed to a char budget (token-lean)."""
        rows = self.q('SELECT role,body,kind FROM msgs WHERE conv=? ORDER BY id DESC LIMIT ?', (conv, n))
        out, used = [], 0
        for r in rows:
            body = r['body'] or ''
            if used + len(body) > max_chars:
                break
            used += len(body)
            out.append({'role': 'assistant' if r['role'] != 'user' else 'user', 'content': body})
        return out[::-1]


    # ---- attachments (files live under uploads/<conv>/; rows hold metadata + a short summary)
    def attachment(self, aid):
        r = self.q('SELECT * FROM attachments WHERE id=?', (aid,))
        return r[0] if r else None

    def attachments_of(self, conv, msg_ids=None):
        if msg_ids is None:
            return self.q('SELECT * FROM attachments WHERE conv=? ORDER BY created', (conv,))
        if not msg_ids:
            return []
        qm = ','.join('?' * len(msg_ids))
        return self.q(f'SELECT * FROM attachments WHERE conv=? AND msg_id IN ({qm}) ORDER BY created', (conv, *msg_ids))

    def attachments_bind(self, conv, ids, msg_id):
        """Attach pending (msg_id NULL) uploads of this conversation to a user message. Returns the rows bound."""
        rows = []
        for aid in ids or []:
            if self.x('UPDATE attachments SET msg_id=? WHERE id=? AND conv=? AND msg_id IS NULL', (msg_id, str(aid), conv)):
                rows.append(self.attachment(str(aid)))
        return rows

    def history(self, conv, exclude_id, budget_tokens, count, note_line):
        """Token-budgeted history for the prompt, filled newest -> oldest, never including exclude_id (the current user
        message, which is appended separately OUTSIDE this budget). Messages that no longer fit are left out (the caller
        folds them into the rolling summary). An oversized newest message is truncated instead of emptying the window.
        Attachments of past turns appear only as filename + short summary lines.
        Returns (messages oldest->newest, id of the oldest message included or None)."""
        rows = self.q("SELECT id,role,body FROM msgs WHERE conv=? AND id<>?  ORDER BY id DESC",
                      (conv, exclude_id or -1))
        att = {}
        for a in self.q('SELECT * FROM attachments WHERE conv=? AND msg_id IS NOT NULL', (conv,)):
            att.setdefault(a['msg_id'], []).append(a)
        out, used, oldest = [], 0, None
        for r in rows:
            body = r['body'] or ''
            if r['id'] in att:
                body = (body + '\n' if body else '') + '\n'.join(note_line(a) for a in att[r['id']])
            n = count(body) + 4
            if used + n > budget_tokens:
                if out:
                    break  # everything older is dropped from the window as a whole (no gaps), and gets summarized
                keep = max(200, int(len(body) * (budget_tokens - 4) / max(n, 1)))
                body, n = body[:keep] + ' ...[truncated]', budget_tokens
            used += n
            out.append({'role': 'assistant' if r['role'] != 'user' else 'user', 'content': body, 'id': r['id']})
            oldest = r['id']
        out.reverse()
        return out, oldest

    def unsummarized_before(self, conv, cut_id):
        """Messages older than the history window that the rolling summary does not cover yet."""
        row = self.q('SELECT upto_id FROM conv_summary WHERE conv=?', (conv,))
        upto = row[0]['upto_id'] if row else 0
        return self.q("SELECT id,role,body FROM msgs WHERE conv=? AND id>? AND id<? ORDER BY id",
                      (conv, upto, cut_id))

    def unread(self):
        return {r['id']: r['unread'] for r in self.q('SELECT id,unread FROM convs WHERE unread>0')}

    # ---- pinned facts (global, short, shown to every agent)
    def pins(self):
        return self.q('SELECT * FROM pins ORDER BY created')

    def pin_add(self, body):
        body = ' '.join(body.split())[:300]
        if not body:
            raise ValueError('empty fact')
        if len(self.pins()) >= 30:
            raise ValueError('max 30 pinned facts; unpin something first')
        pid = _id(6)
        self.x('INSERT INTO pins VALUES (?,?,?)', (pid, body, time.time()))
        return {'id': pid, 'body': body}

    def pin_del(self, pid):
        return self.x('DELETE FROM pins WHERE id=?', (pid,))

    # ---- long notes + search (FTS5 trigram now; vector backend later)
    vectors = None  # set to VectorIndex by the app; None => FTS only

    def add_note(self, title, body, important=False, source='manual'):
        nid = _id()
        with self.db:
            self.db.execute('INSERT INTO notes(id,title,body,created,important,source) VALUES (?,?,?,?,?,?)',
                            (nid, title[:120], body[:100000], time.time(), int(bool(important)), source))
            self.db.execute('INSERT INTO notes_fts VALUES (?,?,?)', (nid, title[:120], body[:100000]))
        if self.vectors:
            self.vectors.index_later(nid, title + '\n' + body[:2000])
        return {'id': nid, 'title': title[:120]}

    def note_del(self, nid):
        with self.db:
            self.db.execute('DELETE FROM notes_fts WHERE id=?', (nid,))
            self.db.execute('DELETE FROM note_vecs WHERE note_id=?', (nid,))
            return self.db.execute('DELETE FROM notes WHERE id=?', (nid,)).rowcount

    def notes(self, limit=100):
        return self.q('SELECT id,title,substr(body,1,300) AS excerpt,created,important,source FROM notes ORDER BY created DESC LIMIT ?', (limit,))

    def search_notes(self, query, k=3):
        """Sync keyword search (FTS5 trigram + substring). Vector search lives in vectors.py (async)."""
        words = [w for w in re.findall(r'\w+', query or '') if w][:16]
        if not words:
            return []
        long_ = [w for w in words if len(w) >= 3]
        rows = []
        if long_:
            match = ' OR '.join('"%s"' % w.replace('"', '') for w in long_)
            try:
                rows = self.q('SELECT id,title,substr(body,1,400) AS excerpt FROM notes_fts WHERE notes_fts MATCH ? ORDER BY rank LIMIT ?', (match, k))
            except sqlite3.OperationalError:
                rows = []
        if len(rows) < k:
            seen = {r['id'] for r in rows}
            for w in words:
                for r in self.q('SELECT id,title,substr(body,1,400) AS excerpt FROM notes WHERE instr(title,?)>0 OR instr(body,?)>0 LIMIT ?', (w, w, k)):
                    if r['id'] not in seen and len(rows) < k:
                        rows.append(r); seen.add(r['id'])
        return rows

    def note_read(self, nid, offset=0):
        r = self.q('SELECT title,body FROM notes WHERE id=?', (nid,))
        if not r:
            raise ValueError('note not found')
        return {'title': r[0]['title'], 'text': r[0]['body'][offset:offset + 4000]}
