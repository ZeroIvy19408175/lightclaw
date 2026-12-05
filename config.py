import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')
DATA = Path(os.getenv('LC_DATA_DIR') or ROOT / 'data')  # LC_DATA_DIR: isolated data dir (smoke tests)
DATA.mkdir(exist_ok=True)
WORK = DATA / 'work'
WORK.mkdir(exist_ok=True)
TOKEN = os.getenv('DISCORD_TOKEN', '')
OWNERS = set(filter(None, os.getenv('OWNER_IDS', '').split(',')))
CHANNELS = set(filter(None, os.getenv('CHANNEL_IDS', '').split(',')))
BASE = os.getenv('LLM_BASE_URL', 'https://api.openai.com/v1').rstrip('/')
KEY = os.getenv('LLM_API_KEY', '')
MODEL = os.getenv('LLM_MODEL', 'gpt-6.1-sol')
MAX_STEPS = int(os.getenv('MAX_STEPS', '40'))
CONTEXT_CHARS = int(os.getenv('CONTEXT_CHARS', '24000'))

def redact(text):
    for secret in (TOKEN, KEY):
        if secret:
            text = text.replace(secret, '[REDACTED]')
    return text
