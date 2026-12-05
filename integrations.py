"""Channel integrations (Discord bots per agent, BlueBubbles iMessage). Secrets are Fernet-encrypted and write-only:
the API only ever returns set/unset + a 4-char hint."""
import json, time
from vault import mask


class Integrations:
    def __init__(self, mem, vault, audit):
        self.mem, self.vault, self.audit = mem, vault, audit

    def _row(self, iid):
        r = self.mem.q('SELECT * FROM integrations WHERE id=?', (iid,))
        return r[0] if r else None

    @staticmethod
    def public(r):
        return {'id': r['id'], 'kind': r['kind'], 'agent': r['agent'], 'enabled': bool(r['enabled']),
                'secret_set': bool(r['secret_enc']), 'secret_hint': r['secret_hint'] or '', 'secret2_set': bool(r['secret2_enc']),
                'config': json.loads(r['config'] or '{}'), 'status': r['status'] or '', 'updated': r['updated']}

    def list(self, kind=None):
        rows = self.mem.q('SELECT * FROM integrations' + (' WHERE kind=?' if kind else '') + ' ORDER BY id', (kind,) if kind else ())
        return [self.public(r) for r in rows]

    def ensure(self, iid, kind, agent=None):
        if not self._row(iid):
            self.mem.x('INSERT INTO integrations(id,kind,agent,enabled,config,status,updated) VALUES (?,?,?,0,?,?,?)',
                       (iid, kind, agent, '{}', 'not configured', time.time()))
        return self._row(iid)

    def update(self, iid, enabled=None, config=None):
        r = self._row(iid)
        if not r:
            raise ValueError('unknown integration')
        if enabled is not None:
            self.mem.x('UPDATE integrations SET enabled=?, updated=? WHERE id=?', (int(bool(enabled)), time.time(), iid))
        if config is not None:
            if not isinstance(config, dict):
                raise ValueError('config must be an object')
            self.mem.x('UPDATE integrations SET config=?, updated=? WHERE id=?', (json.dumps(config, ensure_ascii=False)[:20000], time.time(), iid))
        self.audit('integration_update', iid, f'enabled={enabled} config_keys={sorted((config or {}).keys())}')
        return self.public(self._row(iid))

    def set_secret(self, iid, value, which='secret'):
        value = (value or '').strip()
        if not self._row(iid):
            raise ValueError('unknown integration')
        if len(value) < 6 or len(value) > 500 or any(c.isspace() for c in value):
            raise ValueError('secret looks invalid')
        col = 'secret_enc' if which == 'secret' else 'secret2_enc'
        had = self._row(iid)[col]
        self.mem.x(f'UPDATE integrations SET {col}=?, updated=?' + (', secret_hint=?' if which == 'secret' else '') + ' WHERE id=?',
                   ((self.vault.seal(value), time.time(), mask(value), iid) if which == 'secret' else (self.vault.seal(value), time.time(), iid)))
        self.audit(('secret_replace' if had else 'secret_add') + ('' if which == 'secret' else '2'), iid, '')
        return self.public(self._row(iid))

    def del_secret(self, iid, which='secret'):
        col = 'secret_enc' if which == 'secret' else 'secret2_enc'
        n = self.mem.x(f'UPDATE integrations SET {col}=NULL' + (', secret_hint=NULL' if which == 'secret' else '') + f' WHERE id=? AND {col} IS NOT NULL', (iid,))
        if n:
            self.audit('secret_delete' + ('' if which == 'secret' else '2'), iid, '')
        return self.public(self._row(iid))

    def secret(self, iid, which='secret'):
        r = self._row(iid)
        tok = r and r['secret_enc' if which == 'secret' else 'secret2_enc']
        return self.vault.open(tok) if tok else ''

    def set_status(self, iid, status):
        self.mem.x('UPDATE integrations SET status=? WHERE id=?', (status[:200], iid))
