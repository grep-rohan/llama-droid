"""Bounded, redacting parser for `uiautomator events`; no device operations.

An event is UI feedback, not proof of payload bytes, process identity or heap use.
Callers must establish listener readiness and separately correlate a single owned
copy with PID/UID and partial-candidate/memory observations.
"""
import re

from model_import_device import Failure


# Any complete real accessibility event proves delivery through the installed
# listener. It does NOT prove target focus, progress, heap use or future liveness.
_ACCESSIBILITY_EVENT = re.compile(
    rb'[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3} '
    rb'EventType: TYPE_[A-Z_]+; EventTime: [0-9]{1,19}; '
    rb'PackageName: [A-Za-z0-9_.]+; MovementGranularity: [0-9]+; Action: [0-9]+'
    rb'(?:; ContentChangeTypes: [^;\r\n]+; WindowChangeTypes: [^;\r\n]+)?'
    rb'(?:; TextChangeTypes: [^;\r\n]+)?'
    rb' \[ ClassName: [A-Za-z0-9_.$]+;[^\r\n]* \]; (?:recordCount|RecordCount): [0-9]+'
)

_EVENT = re.compile(
    rb'[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3} '
    rb'EventType: TYPE_VIEW_TEXT_CHANGED; EventTime: ([0-9]{1,19}); '
    rb'PackageName: io\.github\.greprohan\.llamadroid; '
    rb'MovementGranularity: [0-9]+; Action: [0-9]+'
    rb'(?:; ContentChangeTypes: [^;\r\n]+; WindowChangeTypes: [^;\r\n]+)?'
    rb'(?:; TextChangeTypes: [^;\r\n]+)?'
    rb' \[ ClassName: android\.widget\.TextView; Text: '
    rb'\[([0-9]{1,19}) of ([0-9]{1,19}) bytes \(([0-9]{1,3})%\)\]; '
    rb'ContentDescription: null;[^\r\n]* \]; (?:recordCount|RecordCount): 0'
)


_REJECT_MAX_ENTRIES = 32
_EVENT_TYPE_LABEL = re.compile(rb'EventType: ([A-Za-z0-9_]{1,64})')
_TARGET_EVENT_TYPE = b'T Y P E'.replace(b' ', b'') + b'_VIEW_TEXT_CHANGED'
_CLASS_TEXT_VIEW = re.compile(rb'\[ ClassName: android\.widget\.TextView;')
_TEXT_PAYLOAD = re.compile(rb'Text: \[[0-9]{1,19} of [0-9]{1,19} bytes \([0-9]{1,3}%\)\]')
_CONTENT_DESCRIPTION_NULL = re.compile(rb'; ContentDescription: null;')
_RECORD_COUNT_ZERO = re.compile(rb'\];[ 	]*(?:recordCount|RecordCount):[ 	]*0$')


def _bounded_event_type(line):
    label = _EVENT_TYPE_LABEL.search(line)
    if label is None:
        return None
    return label.group(1).decode('ascii')




def event_schema(line):
    """Return only allowlisted field names and structural separator metadata."""
    if len(line) > 16384 or b' EventType: ' not in line:
        raise Failure('bounded event line required for schema')
    allowed = set(('EventType EventTime PackageName MovementGranularity Action '
                   'ContentChangeTypes WindowChangeTypes TextChangeTypes ClassName Text ContentDescription '
                   'ItemCount CurrentItemIndex IsEnabled IsPassword IsChecked IsFullScreen '
                   'Scrollable Enabled Password Checked FullScreen BeforeText FromIndex ToIndex '
                   'ScrollX ScrollY MaxScrollX MaxScrollY ScrollDeltaX ScrollDeltaY AddedCount '
                   'RemovedCount ParcelableData DisplayId ConnectionId SourceWindowId '
                   'SourceNodeId SourceDisplayId recordCount RecordCount').split())
    keys = re.findall(rb'\b([A-Za-z][A-Za-z0-9_]*):', line)
    if len(keys) > 128:
        raise Failure('event schema field limit')
    footer = re.search(rb'([ \t]*\];[ \t]*(?:recordCount|RecordCount):[ \t]*)[0-9]+$', line)
    header = line.partition(b' [ ClassName:')[0]
    signed = {}
    for key in ['MovementGranularity', 'Action']:
        match = re.search(key.encode()+rb': (-?[0-9]+)(?:;|$)', header)
        signed[key] = ('negative' if match[1].startswith(b'-') else 'nonnegative') if match else 'unrecognized'
    # Before ClassName, Android emits only event metadata fields (no Text,
    # BeforeText or content descriptions). Retain bounded field labels, never values.
    header_start = header.partition(b'EventType: ')[2]
    header_keys = re.findall(rb'(?:^|; )([A-Za-z][A-Za-z0-9_]{0,47}): ', b'EventType: '+header_start)
    return dict(header_field_order=[key.decode('ascii') for key in header_keys],
                field_order=[key.decode('ascii') if key.decode('ascii') in allowed else 'UNKNOWN' for key in keys],
                footer_separator=footer[1].decode('ascii') if footer else None,
                timestamp_prefix=bool(re.match(rb'^[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3} EventType:', line)),
                header_integer_shapes=signed)


class ProgressEvents:
    """Bounded, redacting parser. Rejects are recorded as fixed bounded labels.

    No raw line text, foreign event values (package names, classes, text payloads,
    BeforeText) or source names are retained; only allowlisted structural labels.
    """

    def __init__(self, total, *, not_before_uptime_ms=0):
        if type(total) is not int or not 24 <= total < 2**63:
            raise Failure('positive signed-Long model size required')
        if type(not_before_uptime_ms) is not int or not 0 <= not_before_uptime_ms < 2**63:
            raise Failure('valid event uptime cutoff required')
        self._cutoff = not_before_uptime_ms
        self.total = total
        self.samples = []
        self.listener_event_seen = False
        self.rejects = []
        self.reject_total = 0
        self.non_event_line_count = 0
        self._pending = bytearray()
        self._received = 0
        self._last_tick = -1

    def feed(self, chunk):
        self._received += len(chunk)
        if self._received > 4*1024*1024:
            raise Failure('event transport output limit')
        # Process chunks without ever accumulating an unbounded line or retaining
        # source names, foreign event text, BeforeText or raw diagnostic output.
        for part in chunk.splitlines(keepends=True):
            self._pending.extend(part)
            if len(self._pending) > 16384:
                raise Failure('event line limit')
            if self._pending.endswith(b'\n'):
                line = bytes(self._pending[:-1]).removesuffix(b'\r')
                self._pending.clear()
                self._line(line)

    def reject_summary(self):
        """Bounded reject record; fixed labels only, never raw event values."""
        return dict(reject_total=self.reject_total,
                    non_event_line_count=self.non_event_line_count,
                    rejects=[dict(entry) for entry in self.rejects])

    def _record_reject(self, reason, event_type=None):
        self.reject_total += 1
        if len(self.rejects) < _REJECT_MAX_ENTRIES:
            entry = dict(reason=reason)
            if event_type is not None:
                entry['event_type'] = event_type
            self.rejects.append(entry)

    def _classify(self, line):
        if not _ACCESSIBILITY_EVENT.fullmatch(line):
            self._record_reject('event_shape_mismatch', _bounded_event_type(line))
            return
        header = line.partition(b' [ ClassName:')[0]
        type_only = re.search(rb'EventType: ([A-Za-z0-9_]+);', header)
        if type_only is None or type_only.group(1) != _TARGET_EVENT_TYPE:
            self._record_reject('wrong_event_type', _bounded_event_type(line))
            return
        if b'PackageName: io.github.greprohan.llamadroid;' not in header:
            self._record_reject('wrong_package', _bounded_event_type(line))
            return
        if _CLASS_TEXT_VIEW.search(line) is None:
            self._record_reject('wrong_class', _bounded_event_type(line))
            return
        if _TEXT_PAYLOAD.search(line) is None:
            self._record_reject('text_payload_mismatch', _bounded_event_type(line))
            return
        if _CONTENT_DESCRIPTION_NULL.search(line) is None:
            self._record_reject('content_description_mismatch', _bounded_event_type(line))
            return
        if _RECORD_COUNT_ZERO.search(line) is None:
            self._record_reject('record_count_mismatch', _bounded_event_type(line))
            return
        self._record_reject('event_shape_mismatch', _bounded_event_type(line))

    def _line(self, line):
        if _ACCESSIBILITY_EVENT.fullmatch(line):
            self.listener_event_seen = True
        match = _EVENT.fullmatch(line)
        if match is None:
            if b'EventType:' not in line:
                self.non_event_line_count += 1
                return
            self._classify(line)
            return
        tick, copied, total, percent = map(int, match.groups())
        if tick <= self._cutoff:
            self._record_reject('before_cutoff')
            return
        if tick >= 2**63:
            self._record_reject('tick_out_of_range')
            return
        if total != self.total:
            self._record_reject('total_mismatch')
            return
        if copied > total:
            self._record_reject('copied_over_total')
            return
        if percent != copied*100//total:
            self._record_reject('percent_mismatch')
            return
        if tick < self._last_tick or (self.samples and copied < self.samples[-1]['bytes']):
            raise Failure('progress event sequence changed or reordered')
        self._last_tick = tick
        if self.samples and copied == self.samples[-1]['bytes']:
            self._record_reject('duplicate_sample')
            return
        if len(self.samples) >= 512:
            raise Failure('progress sample limit')
        self.samples.append(dict(event_uptime_ms=tick, bytes=copied, total=total, percent=percent))

    def finish(self):
        if self._pending:
            raise Failure('truncated event line; observation incomplete')


if __name__ == '__main__':
    pass
