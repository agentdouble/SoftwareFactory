import time


def legacy_default(profile):
    return profile.get('timeout') == 900 and not profile.get('timeout_explicit')


def deadline_for(profile, *, started=None, elapsed=0):
    limit = profile.get('timeout')
    if limit is None or legacy_default(profile):
        return None
    return (time.monotonic() if started is None else started) + (limit - elapsed)


def can_resume_timeout(job):
    return (job['state'] in ('failed', 'retry') and legacy_default(job['profile'])
            and job['elapsed'] >= 900 and 'temps maximal atteint' in job['feedback'])
