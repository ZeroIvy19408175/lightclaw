"""Privileged GitHub write integration is not included in the public profile."""
SPEC = {'type': 'function', 'function': {'name': 'github_write', 'description': 'Not included', 'parameters': {'type': 'object'}}}
def enabled(*args, **kwargs):
    return False
def run_sync(*args, **kwargs):
    return {'error': 'GitHub writes are disabled'}
