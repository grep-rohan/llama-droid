"""One-shot observation orchestration; never selects a device or sends app input.

The reader must belong to one fresh event session. Every callback must honor the
absolute deadline supplied to it. A successful return is partial-copy evidence,
not a committed import, peak heap or MI-21 acceptance result.
"""
import copy
import json
import math
from pathlib import Path
import time

from model_import_device import Failure
from model_import_live_heap import CandidateNotPartial, require_partial_size, verify_live_heap
from model_import_progress_events import ProgressEvents


class LiveCollector:
    def __init__(self, read_events, close_events, total, deadline, *, clock=time.monotonic):
        now = clock()
        if (type(deadline) not in [int, float] or not math.isfinite(deadline)
                or not 0 < deadline-now <= 90 or not callable(read_events) or not callable(close_events)):
            raise Failure('bounded collector callbacks/deadline required')
        self._events = ProgressEvents(total)
        self._arm_rejects = None
        self._armed = self._arm_attempted = self._used = False
        self.read_events = read_events
        self.close_events = close_events
        self.total = total
        self.deadline = deadline
        self.clock = clock
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _check(self):
        if self.closed or self.clock() >= self.deadline:
            raise Failure('collector closed or deadline expired')

    def _call(self, callback):
        self._check()
        try:
            result = callback(self.deadline)
        except Failure:
            raise
        except Exception:
            raise Failure('collector callback failed; details suppressed') from None
        self._check()
        return result

    def _pump(self):
        chunk = self._call(self.read_events)
        if chunk is None:
            self._events.finish()
            raise Failure('event session ended before collector completion')
        if type(chunk) is not bytes or len(chunk) > 16384:
            raise Failure('bounded byte event chunk required')
        self._events.feed(chunk)

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.close_events(self.deadline+2)
            if self.clock() > self.deadline+2:
                raise Failure('collector teardown exceeded grace')
        except Exception:
            raise Failure('collector teardown failed; details suppressed') from None

    def arm(self):
        if self._arm_attempted or self.closed:
            raise Failure('collector listener is one-shot')
        self._arm_attempted = True
        try:
            for _ in range(128):
                self._pump()
                if self._events.listener_event_seen:
                    self._armed = True
                    return
            raise Failure('fresh collector listener not observed within poll bound')
        finally:
            if not self._armed:
                self.close()

    def collect_to_file(self, path, snapshot, meminfo, expected, *, start_event_uptime_ms):
        """Use a new run-local JSONL file; flush each row without claiming fsync."""
        with self:
            try:
                stream = Path(path).open('x', encoding='utf-8', buffering=1, newline='\n')
            except FileExistsError:
                raise Failure('live evidence file already exists; no overwrite') from None
            except OSError:
                raise Failure('live evidence file unavailable; details suppressed') from None
            with stream:
                return self.collect(snapshot, meminfo, expected, start_event_uptime_ms=start_event_uptime_ms,
                                    write_evidence=lambda row: stream.write(json.dumps(row, separators=(',', ':'))+'\n'))

    def collect(self, snapshot, meminfo, expected, *, start_event_uptime_ms, write_evidence=None):
        """Stream bounded numeric samples and a terminal outcome to an optional sink.

        Heap rows are the sufficient live-progress proof: each is emitted only after
        both partial snapshots pass the guard, and a series that grows a genuinely
        partial candidate past 2 GiB is accepted on its own. Progress rows are
        validated UI events that are optional (platform may deliver none for
        programmatic text) and, when present, must not exceed the heap-measured size.
        The sink owns persistence and must return promptly.
        """
        if not self._armed or self._used or self.closed:
            raise Failure('fresh armed collector required; collection is one-shot')
        self._used = True
        stage, reason, size = 'setup', 'setup_failed', None
        result = None
        sink_failed = False

        def emit(row):
            nonlocal sink_failed
            if write_evidence is None or sink_failed:
                return
            try:
                write_evidence(copy.deepcopy(row))
            except Exception:
                sink_failed = True
                raise Failure('live evidence write failed; details suppressed') from None

        try:
            if write_evidence is not None and not callable(write_evidence):
                sink_failed = True
                raise Failure('callable evidence sink required')
            if (not callable(snapshot) or not callable(meminfo) or not isinstance(expected, dict)
                    or type(start_event_uptime_ms) is not int or not 0 < start_event_uptime_ms < 2**63):
                raise Failure('copy baseline, event cutoff and bounded callbacks required')
            expected = copy.deepcopy(expected)
            # Discard arm-phase numeric feedback. The same live reader is retained;
            # no past probe/parser readiness is accepted as an arm capability. Arm-phase
            # rejects are retained as bounded fixed labels for the evidence row.
            self._arm_rejects = self._events.reject_summary()
            self._events = ProgressEvents(self.total, not_before_uptime_ms=start_event_uptime_ms)
            heaps = []
            for _ in range(32):
                stage, reason = 'read_events', 'event_read_or_validation_failed'
                start = len(self._events.samples)
                try:
                    self._pump()
                finally:
                    for point in self._events.samples[start:]:
                        if 0 < point['bytes'] < self.total:
                            emit(dict(kind='progress', sample=point))
                stage, reason = 'before_meminfo', 'snapshot_failed'
                before = self._call(snapshot)
                if before is None:
                    reason = 'candidate_missing'
                    raise Failure('owned partial candidate no longer observed')
                try:
                    require_partial_size(before['candidate']['bytes'], self.total)
                except (KeyError, TypeError):
                    raise Failure('missing candidate metadata before meminfo') from None
                stage, reason = 'meminfo', 'memory_read_failed'
                memory = self._call(meminfo)
                stage, reason = 'after_meminfo', 'snapshot_failed'
                after = self._call(snapshot)
                if after is None:
                    reason = 'candidate_missing'
                    raise Failure('copy interval ended during memory; sample rejected')
                reason = 'heap_bracket_rejected'
                sample = verify_live_heap(before, memory, after, expected, self.total)
                if heaps and sample['candidate_bytes_before'] < heaps[-1]['candidate_bytes_after']:
                    reason = 'candidate_counter_rewound'
                    raise Failure('candidate counter decreased between heap intervals')
                heaps.append(sample)
                emit(dict(kind='heap', sample=sample))
                progress = [p for p in self._events.samples if 0 < p['bytes'] < self.total]
                # Re-scope (c) 2026-12-05: progress UI events are OPTIONAL. On images
                # where programmatic non-focusable text emits no TYPE_VIEW_TEXT_CHANGED,
                # heap rows bracketing a genuinely partial candidate that grows past
                # 2 GiB are the sufficient live-progress proof (paired off-collector
                # with the screenshot channel). Progress rows, when delivered, stay
                # recorded and must not exceed the heap-measured candidate size.
                if (len(heaps) >= 3
                        and heaps[0]['candidate_bytes_before'] < 2**31 < heaps[-1]['candidate_bytes_after']
                        and (not progress or progress[-1]['bytes'] <= heaps[-1]['candidate_bytes_after'])):
                    stage, reason = 'read_events', 'event_read_or_validation_failed'
                    self._events.finish()
                    result = dict(status='OBSERVED_PARTIAL_COPY_ONLY', progress_samples=copy.deepcopy(progress),
                                  heap_samples=heaps, sampled_not_peak_heap=True, committed_import_proven=False)
                    return result
            stage, reason = 'sample_limit', 'insufficient_samples'
            raise Failure('insufficient live progress/heap within sample bound')
        except CandidateNotPartial as failure:
            reason, size = 'candidate_not_partial', failure.size
            raise
        finally:
            observer_closed = False
            try:
                self.close()
                observer_closed = True
            finally:
                reject = self._reject_row()
                if reject is not None:
                    emit(reject)
                if observer_closed and result is not None:
                    emit(dict(kind='terminal', status=result['status'], observer_closed=True))
                else:
                    if result is not None:
                        stage, reason = 'teardown', 'observer_close_failed'
                    terminal = dict(kind='terminal', status='INCOMPLETE', stage=stage, reason=reason,
                                    observer_closed=observer_closed)
                    if type(size) is int and 0 <= size < 2**63:
                        terminal['candidate_bytes'] = size
                    emit(terminal)

    def _reject_row(self):
        """Bounded arm/collection reject record; fixed labels only, never raw text."""
        arm = self._arm_rejects or dict(reject_total=0, non_event_line_count=0, rejects=[])
        collection = self._events.reject_summary()
        reject_total = arm['reject_total'] + collection['reject_total']
        non_event_line_count = arm['non_event_line_count'] + collection['non_event_line_count']
        if reject_total == 0 and non_event_line_count == 0:
            return None
        return dict(kind='reject', reject_total=reject_total,
                    non_event_line_count=non_event_line_count,
                    rejects=(arm['rejects'] + collection['rejects'])[:32])
