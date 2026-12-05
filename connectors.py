"""Portable adapter: deployment-specific connectors are not distributed in this snapshot."""
NAMES = frozenset()
EXTERNAL = frozenset()
RULE = ''
def specs(*args, **kwargs):
    return []
def github_token():
    return ''
def github_enabled():
    return False
def status(*args, **kwargs):
    return {}
async def run(*args, **kwargs):
    return {'error': 'private connector is not included'}
