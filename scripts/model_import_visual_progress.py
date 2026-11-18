"""Bounded emulator screenshot capture and validation of visually read progress.

A screenshot captures the rendered label, not a file-system estimate or peak heap.
Use only with a separately scoped synthetic candidate and known synthetic selection.
"""
import hashlib
import re
import struct

from model_import_device import Budget, Failure
from model_import_live_callbacks import TARGET
from model_import_live_heap import verify_partial_interval

MAX_PNG_BYTES = 4 * 1024 * 1024
WINDOW_FOCUS = re.compile(rb'mCurrentFocus=Window\{[^\r\n}]*\bu0 ([A-Za-z0-9_.]+)/[^\r\n}]+\}')
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'


def png_dimensions(raw):
    if (type(raw) is not bytes or not 45 <= len(raw) <= MAX_PNG_BYTES
            or not raw.startswith(PNG_SIGNATURE) or not raw.endswith(b'\0\0\0\0IEND\xaeB`\x82')):
        raise Failure('bounded complete screenshot PNG required')
    width, height = struct.unpack_from('>II', raw, 16)
    if not (1 <= width <= 4096 and 1 <= height <= 4096):
        raise Failure('unexpected screenshot dimensions')
    return width, height


def capture_progress_frame(callbacks, deadline):
    """Return PNG + its interval proof, only when the bracket verifies.

    Persist both in the ignored case directory as they arrive. A reviewer must
    reject obstructed, unrelated or illegible frames before recording a reading.
    """
    before = callbacks.snapshot(deadline)
    expected = callbacks.expected
    if before is None or expected is None:
        raise Failure('owned partial candidate required for screenshot')

    def capture():
        d = callbacks.device
        def focused():
            raw = d.call(['shell','dumpsys','window'], Budget(5), cap=4, limit=1048576)
            if WINDOW_FOCUS.findall(raw) != [TARGET.encode()]:
                raise Failure('unique foreground app required for screenshot')
        focused()
        raw = d.call(['exec-out','screencap','-p'], Budget(5), cap=4, limit=MAX_PNG_BYTES)
        focused()
        return raw

    raw = callbacks._bound(deadline, capture)
    width, height = png_dimensions(raw)
    after = callbacks.snapshot(deadline)
    interval = verify_partial_interval(before, after, expected, callbacks.total)
    return raw, dict(interval, png_sha256=hashlib.sha256(raw).hexdigest(), width=width, height=height)


def verify_visible_progress(frames, total):
    """Check 3–12 visually reviewed (PNG, proof, exact label) tuples in capture order."""
    if type(total) is not int or not 2**31 < total < 2**63 or not 3 <= len(frames) <= 12:
        raise Failure('bounded visual progress series required')
    readings = []
    previous_after = -1
    identity = None
    seen = set()
    try:
        for raw, proof, label in frames:
            width, height = png_dimensions(raw)
            digest = hashlib.sha256(raw).hexdigest()
            current = tuple(proof[key] for key in ['pid','uid','process_start_ticks','candidate_inode'])
            before, after = proof['candidate_bytes_before'], proof['candidate_bytes_after']
            match = re.fullmatch(r'([0-9]{1,19}) of ([0-9]{1,19}) bytes \(([0-9]{1,3})%\)', label)
            if (not match or digest != proof['png_sha256'] or digest in seen
                    or (width, height) != (proof['width'], proof['height'])
                    or proof['partial_candidate_before_and_after'] is not True
                    or any(type(n) is not int or not 0 < n < 2**63 for n in current)
                    or (identity is not None and identity != current)
                    or type(before) is not int or type(after) is not int
                    or not 64 <= before <= after < total or before < previous_after):
                raise Failure('unproven visual progress frame')
            copied, reported_total, percent = map(int, match.groups())
            if (reported_total != total or not 0 < copied <= after or percent != copied*100//total
                    or (readings and copied <= readings[-1]['bytes'])):
                raise Failure('incorrect or non-increasing visual progress')
            readings.append(dict(bytes=copied,total=total,percent=percent,png_sha256=digest))
            identity, previous_after = current, after
            seen.add(digest)
    except (KeyError, TypeError, ValueError):
        raise Failure('incomplete visual progress evidence') from None
    if not readings[0]['bytes'] < 2**31 < readings[-1]['bytes']:
        raise Failure('visible progress did not span 2 GiB')
    return dict(status='VISUAL_PROGRESS_SERIES_ONLY',readings=readings,committed_import_proven=False,
                heap_proven=False)
