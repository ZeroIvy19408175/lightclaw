"""Encrypted-at-rest secret storage for API keys (Fernet = AES-128-CBC + HMAC-SHA256).

Master key: ~/.config/lightclaw/master.key (chmod 600, outside the project/web root).
Override path with LC_MASTER_KEY_FILE. Lose the master key => stored API keys are unrecoverable
(re-enter them in the UI; .env LLM_API_KEY still works as fallback for Gemini).
Requires `cryptography` (installed in .venv). No fallback: if it is missing, the server refuses to store keys.
"""
import os
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken

KEYFILE = Path(os.getenv('LC_MASTER_KEY_FILE', str(Path.home() / '.config' / 'lightclaw' / 'master.key')))


def _master():
    if not KEYFILE.exists():
        KEYFILE.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(KEYFILE.parent, 0o700)
        fd = os.open(KEYFILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(Fernet.generate_key())
    os.chmod(KEYFILE, 0o600)
    return Fernet(KEYFILE.read_bytes().strip())


class Vault:
    def __init__(self):
        self.f = _master()

    def seal(self, plaintext: str) -> bytes:
        return self.f.encrypt(plaintext.encode())

    def open(self, token: bytes) -> str:
        try:
            return self.f.decrypt(token).decode()
        except InvalidToken:
            raise ValueError('cannot decrypt stored key (master key changed?) — re-enter it')


def mask(key):
    return ('…' + key[-4:]) if key and len(key) >= 12 else ('set' if key else '')
