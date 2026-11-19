"""Bounded proof of app -> Home -> app while a single owned copy is partial."""
import re

from model_import_device import Failure
from model_import_live_heap import verify_partial_interval

FOCUS_LIMIT = 262144


def display_focus(raw):
    """Return a uniquely focused primary-user package, or None during ambiguity."""
    if not isinstance(raw, bytes) or len(raw) > FOCUS_LIMIT:
        raise Failure('bounded display policy output required')
    lines = re.findall(rb'(?m)^[ \t]*mCurrentFocus=([^\r\n]+)', raw)
    if len(lines) != 1:
        return None
    match = re.fullmatch(rb'Window\{[^}]*\bu0 ([A-Za-z0-9_.]+)/[^}]+\}[ \t]*', lines[0])
    return match[1].decode('ascii') if match else None


def read_display_focus(device, budget):
    return display_focus(device.call(['shell', 'dumpsys', 'window', 'displays'], budget, cap=3, limit=FOCUS_LIMIT))


def observe_home_return(snapshot, read_focus, expected, target, home, total, retain, *, max_polls=48):
    """Read only; callers share a deadline across snapshots and display reads.

    Retain each successful bracket before looking for the next phase. Incomplete
    observation never proves app return, commit, or interruption.
    """
    if not target or not home or target == home or type(max_polls) is not int or not 1 <= max_polls <= 48:
        raise Failure('unique app and launcher and bounded poll count required')
    phases = iter(zip(('app', 'home', 'return'), (target, home, target)))
    phase, wanted = next(phases)
    completed = 0
    last = 0
    try:
        for _ in range(max_polls):
            before = snapshot()
            if before is None:
                break
            verify_partial_interval(before, before, expected, total)
            if before['candidate']['bytes'] < last:
                raise Failure('partial counter rewound between phases')
            try:
                focus = read_focus()
            except Failure as exc:
                if str(exc) not in ('transport deadline expired', 'device command failed'):
                    raise
                continue  # Discard this whole bracket; never reuse the pre-read sample.
            if focus != wanted:
                continue
            after = snapshot()
            if after is None:
                break
            pair = verify_partial_interval(before, after, expected, total)
            last = pair['candidate_bytes_after']
            retain(dict(pair, phase=phase))
            completed += 1
            if completed == 3:
                return {'status':'VERIFIED_IN_FLIGHT_HOME_RETURN','verified_phases':completed}
            phase, wanted = next(phases)
    except Failure as exc:
        return {'status':'INCOMPLETE','verified_phases':completed,'pending_phase':phase,'reason':str(exc)}
    return {'status':'INCOMPLETE','verified_phases':completed,'pending_phase':phase,
            'reason':'partial interval or poll budget ended'}
