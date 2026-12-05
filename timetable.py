"""School-specific timetable integrations are not part of this snapshot."""
SPEC = {'type': 'function', 'function': {'name': 'school_timetable', 'description': 'Not included', 'parameters': {'type': 'object'}}}
TIMETABLE_RULE = TIMETABLE_SEARCH_EXCEPTION = TIMETABLE_NUDGE = ''
def needs_timetable(*args, **kwargs):
    return False
async def school_timetable(*args, **kwargs):
    return {'error': 'private timetable is not included'}
