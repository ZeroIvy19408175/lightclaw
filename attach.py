"""Attachments + token budgeting for LightClaw.
- count_tokens(): tiktoken (o200k_base) when installed, else ~len/3 estimate (never raises).
- Files live in UPLOADS/<conv_id>/<att_id>_<safe name>; metadata in the `attachments` table (memory.py).
- Kinds: text (text/code/md/json/csv...), image (png/jpeg/webp/gif), pdf. Everything else is rejected.
- build_parts(): turns attachments into the model message content (text inlined, image/pdf in the provider's
  multimodal format; llm.py converts the neutral 'file' part per provider and can degrade to text on a 400)."""
import base64, mimetypes, os, re, subprocess, time
from pathlib import Path
from config import ROOT, DATA

UPLOADS = (DATA / 'uploads') if os.getenv('LC_DATA_DIR') else (ROOT / 'uploads')
MAX_BYTES = 10 * 1024 * 1024
GUEST_MAX_BYTES = 2 * 1024 * 1024
GUEST_KINDS = {'text', 'image'}
MAX_PER_MSG = 8
PASTE_CHARS = 6000
TEXT_EXT = {'.txt', '.md', '.markdown', '.csv', '.tsv', '.json', '.jsonl', '.yaml', '.yml', '.toml', '.ini', '.log', '.xml', '.html', '.htm', '.css',
            '.js', '.mjs', '.ts', '.tsx', '.jsx', '.py', '.sh', '.bash', '.zsh', '.c', '.h', '.cpp', '.hpp', '.cc', '.java', '.kt', '.go', '.rs', '.rb',
            '.php', '.swift', '.sql', '.cs', '.lua', '.r', '.tex', '.srt', '.vtt', '.env.example', '.conf', '.cfg', '.diff', '.patch', '.ipynb'}
IMG = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif'}

_enc = None


def count_tokens(text):
    global _enc
    text = text or ''
    if _enc is None:
        try:
            os.environ.setdefault('TIKTOKEN_CACHE_DIR', str(DATA / 'tiktoken'))
            import tiktoken
            _enc = tiktoken.get_encoding('o200k_base')
        except Exception:
            _enc = False
    if _enc:
        try:
            return len(_enc.encode(text, disallowed_special=()))
        except Exception:
            pass
    return max(1, len(text) // 3) if text else 0


def tokenizer_name():
    count_tokens('x')
    return 'tiktoken:o200k_base' if _enc else 'estimate:len/3'


def safe_name(name):
    name = os.path.basename((name or 'file').replace('\\', '/'))
    name = re.sub(r'[^\w.\- \u3131-\u318e\uac00-\ud7a3]', '_', name).strip(' .') or 'file'
    return name[:100]


def classify(name, mime, data):
    """-> kind | None. Decides from extension first, then content sniffing."""
    ext = os.path.splitext((name or '').lower())[1]
    if ext in IMG:
        return 'image' if _sniff_image(data) else None
    if ext == '.pdf' or (mime == 'application/pdf' and not ext):
        return 'pdf' if data[:5] == b'%PDF-' else None
    if ext in TEXT_EXT or (mime or '').startswith('text/') or not ext:
        if b'\x00' in data[:4096]:
            return None
        try:
            data.decode('utf-8')
            return 'text'
        except UnicodeDecodeError:
            try:
                data.decode('cp949')
                return 'text'
            except UnicodeDecodeError:
                return None
    return None


def _sniff_image(d):
    return d[:8] == b'\x89PNG\r\n\x1a\n' or d[:3] == b'\xff\xd8\xff' or d[:6] in (b'GIF87a', b'GIF89a') or (d[:4] == b'RIFF' and d[8:12] == b'WEBP')


def image_mime(data):
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if data[:3] == b'GIF':
        return 'image/gif'
    return 'image/webp'


def decode_text(data):
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return data.decode('cp949', 'replace')


def pdf_text(path, first=None, last=None, timeout=30):
    cmd = ['pdftotext', '-layout']
    if first:
        cmd += ['-f', str(first)]
    if last:
        cmd += ['-l', str(last)]
    try:
        r = subprocess.run(cmd + [str(path), '-'], capture_output=True, timeout=timeout)
        return r.stdout.decode('utf-8', 'replace')
    except Exception:
        return ''


def auto_summary(kind, name, data, path):
    """Short deterministic summary kept in history instead of the file body (no model call)."""
    if kind == 'text':
        t = ' '.join(decode_text(data).split())
        return f'{len(t):,}자 텍스트. 시작: ' + t[:160] + ('…' if len(t) > 160 else '')
    if kind == 'pdf':
        t = ' '.join(pdf_text(path, 1, 2).split())
        return f'PDF {len(data) // 1024}KB. ' + ('시작: ' + t[:160] + ('…' if len(t) > 160 else '') if t else '(텍스트 추출 불가, 스캔본일 수 있음)')
    return f'이미지 {len(data) // 1024}KB ({image_mime(data)})'


def store(mem, conv, name, mime, data, guest=False, msg_id=None):
    """Validate + save + register. Returns the attachment row dict or raises ValueError(reason)."""
    name = safe_name(name)
    if not data:
        raise ValueError('empty file')
    if len(data) > (GUEST_MAX_BYTES if guest else MAX_BYTES):
        raise ValueError(f'file too large (max {(GUEST_MAX_BYTES if guest else MAX_BYTES) // 1048576}MB)')
    kind = classify(name, mime, data)
    if not kind:
        raise ValueError('unsupported file type (text/code/md, png/jpg/webp/gif, pdf only)')
    if guest and kind not in GUEST_KINDS:
        raise ValueError('guests can attach text and images only')
    if guest and mem.q('SELECT COUNT(*) c FROM attachments WHERE conv=?', (conv,))[0]['c'] >= 20:
        raise ValueError('too many attachments in this conversation')
    aid = os.urandom(5).hex()
    d = UPLOADS / conv
    d.mkdir(parents=True, exist_ok=True)
    path = d / f'{aid}_{name}'
    path.write_bytes(data)
    os.chmod(path, 0o600)
    if kind == 'image':
        mime = image_mime(data)
    elif kind == 'pdf':
        mime = 'application/pdf'
    else:
        mime = 'text/plain'
    chars = len(decode_text(data)) if kind == 'text' else None
    mem.x('INSERT INTO attachments(id,conv,msg_id,name,mime,kind,size,chars,path,summary,created) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
          (aid, conv, msg_id, name, mime, kind, len(data), chars, str(path), auto_summary(kind, name, data, path), time.time()))
    return mem.attachment(aid)


def read_text(row):
    p = Path(row['path'])
    data = p.read_bytes()
    if row['kind'] == 'text':
        return decode_text(data)
    if row['kind'] == 'pdf':
        return pdf_text(p)
    return ''


def note_line(row):
    """One line kept in history / summaries for an attachment of a past turn."""
    return f"[첨부: {row['name']} (id {row['id']}, {row['kind']}, {row['size'] // 1024 or 1}KB) — {row['summary']}]"


def build_parts(rows, inline_budget):
    """-> (text_blocks:list[str], media_parts:list[dict], notes:list[str]).
    Text/pdf-less files are inlined (truncated proportionally if over inline_budget tokens, with a pointer to read_attachment);
    images and PDFs go as native parts: image -> image_url data URL, pdf -> neutral {'type':'file',...} (llm.py adapts per provider)."""
    blocks, media, notes = [], [], []
    texts = [(r, read_text(r)) for r in rows if r['kind'] == 'text']
    total = sum(count_tokens(t) for _, t in texts)
    for r, t in texts:
        if total > inline_budget:  # keep the head of each file, rest via read_attachment
            keep = max(500, int(len(t) * inline_budget / max(total, 1)))
            cut = t[:keep]
            blocks.append(f"[첨부 파일 {r['name']} (id {r['id']}) — 앞부분 {len(cut):,}/{len(t):,}자만 포함. 나머지는 read_attachment 도구로 읽을 것]\n{cut}\n[/첨부 파일]")
            notes.append(f"{r['name']} truncated to fit")
        else:
            blocks.append(f"[첨부 파일 {r['name']} (id {r['id']})]\n{t}\n[/첨부 파일]")
    for r in rows:
        if r['kind'] == 'text':
            continue
        b64 = base64.b64encode(Path(r['path']).read_bytes()).decode()
        if r['kind'] == 'image':
            media.append({'type': 'image_url', 'image_url': {'url': f"data:{r['mime']};base64,{b64}"}, '_alt': f"[이미지 {r['name']} — 모델에 전달하지 못함]"})
        else:
            alt = pdf_text(r['path'])
            media.append({'type': 'file', 'file': {'filename': r['name'], 'file_data': f'data:application/pdf;base64,{b64}'},
                          '_alt': f"[PDF {r['name']} 텍스트 추출본]\n{alt[:60000]}" if alt.strip() else f"[PDF {r['name']} — 모델에 전달하지 못함]"})
    return blocks, media, notes


def flat(content):
    """message content (str | list of parts | None) -> plain text (for token counts, mock, logs)."""
    if isinstance(content, list):
        out = []
        for p in content:
            if p.get('type') == 'text':
                out.append(p.get('text') or '')
            elif p.get('type') == 'image_url':
                out.append('[image]')
            elif p.get('type') == 'file':
                out.append('[file:' + (p.get('file') or {}).get('filename', '') + ']')
        return '\n'.join(out)
    return content or ''
