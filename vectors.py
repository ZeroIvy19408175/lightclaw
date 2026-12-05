"""Vector memory for LightClaw notes.

Selection logic ported from the operator's Risumemory-Backend (HypaMemoryV3: important memories always first, then a
similarity share and a recency share of the budget). Embeddings: local CPU model via fastembed
(sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2, 384-dim, Korean+English, ~240 MB, ~10 ms/text)
instead of the repo's Gemini text-embedding-004 calls => zero API cost. Falls back to FTS5 if the model is not loaded.
"""
import asyncio, time
import numpy as np

MODEL = 'sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2'


class VectorIndex:
    def __init__(self, mem, cache_dir, model=MODEL, threads=2):
        self.mem, self.cache_dir, self.model_name, self.threads = mem, str(cache_dir), model, threads
        self.model, self.ready, self.error = None, False, ''
        self._mat, self._ids, self._dirty = None, [], True
        self.lock = asyncio.Lock()

    async def start(self):
        loop = asyncio.get_running_loop()
        try:
            def load():
                from fastembed import TextEmbedding
                return TextEmbedding(self.model_name, cache_dir=self.cache_dir, threads=self.threads)
            self.model = await loop.run_in_executor(None, load)
            self.ready = True
            await self.backfill()
        except Exception as e:  # missing package / no model download => FTS-only
            self.error = f'{type(e).__name__}: {str(e)[:150]}'

    async def embed(self, texts):
        loop = asyncio.get_running_loop()
        async with self.lock:
            vecs = await loop.run_in_executor(None, lambda: [np.asarray(v, dtype=np.float32) for v in self.model.embed(texts)])
        return [v / (np.linalg.norm(v) or 1.0) for v in vecs]

    def index_later(self, nid, text):
        if not self.ready:
            return
        try:
            asyncio.get_running_loop().create_task(self._index([(nid, text)]))
        except RuntimeError:
            pass

    async def _index(self, items):
        vecs = await self.embed([t for _, t in items])
        with self.mem.db:
            for (nid, _), v in zip(items, vecs):
                self.mem.db.execute('INSERT OR REPLACE INTO note_vecs VALUES (?,?,?)', (nid, self.model_name, v.tobytes()))
        self._dirty = True

    async def backfill(self):
        rows = self.mem.q('SELECT id,title,substr(body,1,2000) AS b FROM notes WHERE id NOT IN (SELECT note_id FROM note_vecs WHERE model=?)', (self.model_name,))
        for i in range(0, len(rows), 32):
            await self._index([(r['id'], r['title'] + '\n' + r['b']) for r in rows[i:i + 32]])

    def _matrix(self):
        if self._dirty:
            rows = self.mem.q('SELECT note_id, vec FROM note_vecs WHERE model=?', (self.model_name,))
            self._ids = [r['note_id'] for r in rows]
            self._mat = np.stack([np.frombuffer(r['vec'], dtype=np.float32) for r in rows]) if rows else None
            self._dirty = False
        return self._ids, self._mat

    async def search(self, query, k=3, min_score=0.25, sim_ratio=0.7):
        """HypaV3-style pick: important notes first, then ~70% by similarity, rest by recency (among relevant)."""
        t0 = time.perf_counter()
        if not self.ready or not (query or '').strip():
            return self.mem.search_notes(query, k), {'mode': 'fts', 'ms': 0}
        ids, mat = self._matrix()
        if mat is None:
            return self.mem.search_notes(query, k), {'mode': 'fts', 'ms': 0}
        q = (await self.embed([query[:2000]]))[0]
        scores = mat @ q
        order = np.argsort(-scores)
        cand = [(ids[i], float(scores[i])) for i in order[:max(20, k * 4)] if scores[i] >= min_score]
        meta = {r['id']: r for r in self.mem.q(
            f"SELECT id,title,substr(body,1,400) AS excerpt,created,important FROM notes WHERE id IN ({','.join('?' * len(cand))})",
            [c[0] for c in cand])} if cand else {}
        picked, out = set(), []

        def take(nid, score, why):
            if nid in meta and nid not in picked and len(out) < k:
                picked.add(nid); r = meta[nid]
                out.append({'id': nid, 'title': r['title'], 'excerpt': r['excerpt'], 'score': round(score, 3), 'why': why})
        for nid, sc in cand:
            if meta.get(nid, {}).get('important'):
                take(nid, sc, 'important')
        n_sim = max(1, round(k * sim_ratio))
        for nid, sc in cand:
            if len(out) >= n_sim:
                break
            take(nid, sc, 'similar')
        for nid, sc in sorted(cand, key=lambda c: -meta.get(c[0], {}).get('created', 0)):
            take(nid, sc, 'recent')
        if len(out) < k:  # top up with keyword hits (exact names, ids, numbers)
            for r in self.mem.search_notes(query, k):
                if r['id'] not in picked and len(out) < k:
                    picked.add(r['id']); out.append({**r, 'why': 'keyword'})
        return out, {'mode': 'vector', 'ms': round((time.perf_counter() - t0) * 1000), 'candidates': len(cand)}
