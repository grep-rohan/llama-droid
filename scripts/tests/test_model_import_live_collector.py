"""Synthetic callback integration only; no Android events/memory are fabricated."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from model_import_device import Failure
from model_import_live_collector import LiveCollector
from test_model_import_progress_events import event


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.calls = []
        self.chunks = [event(package='other.app'), event(100, 2001),
                       event(2**31+1, 2002), event(3_000_000_000, 2003)]
        self.expected = dict(process=dict(pid=111, uid=10000, start_ticks=42),
                             root_identity={'inode': 2}, record_sha256='a'*64,
                             payload={'inode': 3, 'bytes': 2**32},
                             candidate=dict(inode=4, name_sha256='b'*64, prefix_sha256='c'*64))
        self.frames = []
        for size in [100, 2**31+1, 3_000_000_000]:
            for n in [size, size+50]:
                frame = copy.deepcopy(self.expected)
                frame['candidate'].update(mode=0o100600, links=1, bytes=n)
                self.frames.append(frame)
        self.closed = []
        self.collector = LiveCollector(self.read, self.close, 2**32, 20, clock=lambda: self.now)

    def read(self, deadline):
        self.calls.append('read'); self.now += .01
        self.assertEqual(deadline, 20)
        return self.chunks.pop(0) if self.chunks else b''

    def close(self, deadline):
        self.closed.append(deadline)

    def snapshot(self, deadline):
        self.calls.append('snapshot'); self.now += .01
        self.assertEqual(deadline, 20)
        return self.frames.pop(0)

    def memory(self, deadline):
        self.calls.append('memory'); self.now += .01
        return dict(pid=111, java_size_KiB=4000, java_alloc_KiB=2000,
                    native_size_KiB=24000, native_alloc_KiB=18000, total_PSS_KiB=55000)

    def collect(self):
        return self.collector.collect(self.snapshot, self.memory, self.expected, start_event_uptime_ms=2000)

    def test_fresh_arm_then_ordered_brackets_and_progress(self):
        self.collector.arm()
        result = self.collect()
        self.assertEqual(result['status'], 'OBSERVED_PARTIAL_COPY_ONLY')
        self.assertEqual(len(result['heap_samples']), 3)
        self.assertEqual([s['bytes'] for s in result['progress_samples']], [100, 2**31+1, 3000000000])
        self.assertEqual(self.calls, ['read']+['read', 'snapshot', 'memory', 'snapshot']*3)
        self.assertEqual(self.closed, [22])
        self.assertTrue(self.collector.closed)

    def test_heap_only_series_crossing_two_gib_succeeds_without_progress_events(self):
        # Re-scope (c) 2026-12-05: TYPE_VIEW_TEXT_CHANGED is platform-unavailable
        # for programmatic non-focusable text on the test image, so progress UI
        # events must NOT be required. Heap rows bracketing a genuinely partial
        # candidate that grows past 2 GiB are the sufficient live-progress proof
        # (paired with the separate screenshot channel for the on-screen number).
        self.collector.arm()
        self.chunks = []  # no progress events arrive during collection
        self.frames = []
        for size in [100, 2**31+1, 3_000_000_000]:
            for n in [size, size+50]:
                frame = copy.deepcopy(self.expected)
                frame['candidate'].update(mode=0o100600, links=1, bytes=n)
                self.frames.append(frame)
        result = self.collect()
        self.assertEqual(result['status'], 'OBSERVED_PARTIAL_COPY_ONLY')
        self.assertEqual(result['progress_samples'], [])
        self.assertEqual(len(result['heap_samples']), 3)
        self.assertTrue(result['sampled_not_peak_heap'])
        self.assertFalse(result['committed_import_proven'])
        self.assertEqual(self.calls.count('memory'), 3)
        self.assertEqual(self.closed, [22])

    def test_series_without_a_bracket_starting_above_two_gib_cannot_pass(self):
        # Re-scope alignment: MI-21 requires heap sampled while the copy is already
        # >2 GiB, i.e. a bracket whose candidate_bytes_before exceeds 2 GiB. A series
        # whose last bracket merely CROSSES 2 GiB (after > 2^31, no before > 2^31)
        # must not succeed, even with three rows.
        self.collector.arm()
        self.chunks = []
        limit = 2**31
        self.frames = []
        for size in [100, limit-148, limit-48]:
            for n in [size, size+50]:
                frame = copy.deepcopy(self.expected)
                frame['candidate'].update(mode=0o100600, links=1, bytes=n)
                self.frames.append(frame)
        self.assertGreater(self.frames[-1]['candidate']['bytes'], limit)  # last after crosses
        self.assertLess(self.frames[-2]['candidate']['bytes'], limit)      # but no before crosses
        with self.assertRaises(Failure): self.collect()
        self.assertEqual(self.calls.count('memory'), 3)
        self.assertEqual(self.closed, [22])

    def test_no_arm_means_no_snapshot_or_memory(self):
        with self.assertRaises(Failure): self.collect()
        self.assertEqual(self.calls, [])

    def test_previous_probe_flag_or_banner_does_not_arm(self):
        self.chunks = [b'LD_ARMED\n']+[b'']*128
        with self.assertRaises(Failure): self.collector.arm()
        self.assertEqual(self.closed, [22])
        self.assertNotIn('memory', self.calls)

    def test_pre_copy_numeric_feedback_is_not_carried_into_collect(self):
        self.chunks[0] += event(2**32, 1000)
        self.collector.arm()
        self.chunks[0] = event(2**32, 1000)+self.chunks[0]
        result = self.collect()
        self.assertEqual(result['progress_samples'][0]['bytes'], 100)

    def test_expired_deadline_has_no_next_io(self):
        self.now = 21
        with self.assertRaises(Failure): self.collector.arm()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.closed, [22])

    def test_callback_overrun_rejects_before_memory(self):
        self.collector.arm()
        def late(deadline):
            self.now = deadline+1
            return self.frames.pop(0)
        with self.assertRaises(Failure):
            self.collector.collect(late, self.memory, self.expected, start_event_uptime_ms=2000)
        self.assertNotIn('memory', self.calls)
        self.assertEqual(self.closed, [22])

    def test_process_change_during_meminfo_rejects(self):
        self.collector.arm(); self.frames[1]['process']['start_ticks'] += 1
        with self.assertRaises(Failure): self.collect()
        self.assertEqual(self.closed, [22])

    def test_copy_end_during_memory_does_not_accept_heap_sample(self):
        self.collector.arm(); self.frames[1] = None
        with self.assertRaises(Failure): self.collect()
        self.assertEqual(self.closed, [22])

    def collect_with_evidence(self, write):
        return self.collector.collect(self.snapshot, self.memory, self.expected,
                                      start_event_uptime_ms=2000, write_evidence=write)

    def test_streamed_progress_and_heap_survive_a_full_candidate_rejection(self):
        self.collector.arm()
        # One heap sample is valid; the next meminfo finishes after the partial window.
        self.frames[3]['candidate']['bytes'] = 2**32
        rows = []
        with self.assertRaises(Failure):
            self.collect_with_evidence(lambda row: rows.append((row, self.calls[-1])))
        self.assertEqual([row['kind'] for row, _ in rows], ['progress', 'heap', 'progress', 'reject', 'terminal'])
        self.assertEqual([when for _, when in rows[:3]], ['read', 'snapshot', 'read'])
        self.assertEqual(rows[-1][0], dict(kind='terminal', status='INCOMPLETE', stage='after_meminfo',
                                         reason='candidate_not_partial', candidate_bytes=2**32,
                                         observer_closed=True))
        self.assertEqual(self.calls.count('memory'), 2)

    def test_disk_journal_keeps_partial_samples_and_refuses_to_overwrite(self):
        self.collector.arm(); self.frames[3]['candidate']['bytes'] = 2**32
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'live-samples.jsonl'
            def memory(deadline):
                rows = [json.loads(line) for line in path.read_text().splitlines()]
                self.assertEqual(rows[-1]['kind'], 'progress')
                return self.memory(deadline)
            with self.assertRaises(Failure):
                self.collector.collect_to_file(path, self.snapshot, memory, self.expected, start_event_uptime_ms=2000)
            saved = path.read_bytes()
            self.assertEqual([json.loads(line)['kind'] for line in saved.splitlines()],
                             ['progress', 'heap', 'progress', 'reject', 'terminal'])
            other = LiveCollector(self.read, self.close, 2**32, 20, clock=lambda: self.now)
            with self.assertRaisesRegex(Failure, 'evidence file already exists'):
                other.collect_to_file(path, self.snapshot, self.memory, self.expected, start_event_uptime_ms=2000)
            self.assertTrue(other.closed)
            self.assertEqual(path.read_bytes(), saved)

    def test_missing_candidate_before_meminfo_records_stage_not_guessed_size(self):
        self.collector.arm(); self.frames[0] = None
        rows = []
        with self.assertRaises(Failure): self.collect_with_evidence(rows.append)
        self.assertEqual([row['kind'] for row in rows], ['progress', 'reject', 'terminal'])
        self.assertEqual(rows[-1]['stage'], 'before_meminfo')
        self.assertEqual(rows[-1]['reason'], 'candidate_missing')
        self.assertNotIn('candidate_bytes', rows[-1])
        self.assertNotIn('memory', self.calls)

    def test_valid_progress_in_same_read_as_reordered_event_is_not_lost(self):
        self.collector.arm(); self.chunks[0] += event(99, 2002)
        rows = []
        with self.assertRaises(Failure): self.collect_with_evidence(rows.append)
        self.assertEqual([row['kind'] for row in rows], ['progress', 'reject', 'terminal'])
        self.assertEqual(rows[0]['sample']['bytes'], 100)
        self.assertEqual(rows[-1]['stage'], 'read_events')
        self.assertNotIn('snapshot', self.calls)

    def test_evidence_writer_failure_is_redacted_and_stops_reads(self):
        self.collector.arm()
        def broken(_): raise OSError('private filesystem path')
        with self.assertRaisesRegex(Failure, 'evidence write failed') as error:
            self.collect_with_evidence(broken)
        self.assertNotIn('private', str(error.exception))
        self.assertNotIn('snapshot', self.calls)
        self.assertEqual(self.closed, [22])

    def test_teardown_failure_cannot_emit_successful_terminal(self):
        self.collector.arm()
        self.collector.close_events = lambda end: (_ for _ in ()).throw(RuntimeError('private diagnostic'))
        rows = []
        with self.assertRaises(Failure): self.collect_with_evidence(rows.append)
        self.assertEqual([row['kind'] for row in rows].count('heap'), 3)
        self.assertEqual(rows[-1], dict(kind='terminal', status='INCOMPLETE', stage='teardown',
                                       reason='observer_close_failed', observer_closed=False))
        self.assertNotIn('private', repr(rows))

    def test_completed_series_has_terminal_after_observer_close(self):
        self.collector.arm(); rows = []
        self.collect_with_evidence(lambda row: rows.append((row['kind'], bool(self.closed))))
        self.assertEqual(rows, [('progress', False), ('heap', False)]*3+[('reject', True), ('terminal', True)])

    def test_eof_and_truncated_events_block(self):
        self.chunks = [event()[:-2], None]
        with self.assertRaises(Failure): self.collector.arm()
        self.assertEqual(self.closed, [22])

    def test_one_shot_no_rearm_or_recollect(self):
        self.collector.arm(); self.collect(); count = len(self.calls)
        with self.assertRaises(Failure): self.collector.arm()
        with self.assertRaises(Failure): self.collect()
        self.assertEqual(len(self.calls), count)
        self.assertEqual(len(self.closed), 1)

    def test_teardown_failure_prevents_success(self):
        self.collector.arm()
        self.collector.close_events = lambda end: (_ for _ in ()).throw(RuntimeError('private diagnostic'))
        with self.assertRaises(Failure) as error: self.collect()
        self.assertNotIn('private', str(error.exception))

    def test_context_closes_if_caller_fails_between_arm_and_collect(self):
        with self.assertRaises(RuntimeError):
            with self.collector:
                self.collector.arm()
                raise RuntimeError('caller failed before source selection')
        self.assertEqual(self.closed, [22])

    def test_invalid_event_chunk_rejects_and_closes(self):
        self.chunks = [b'x'*16385]
        with self.assertRaises(Failure): self.collector.arm()
        self.assertEqual(self.closed, [22])

    def test_counter_rewind_between_heap_intervals_rejected(self):
        self.collector.arm()
        self.frames[2]['candidate']['bytes'] = 99
        with self.assertRaises(Failure): self.collect()
        self.assertEqual(self.closed, [22])

    def test_no_numeric_feedback_cannot_pass_or_poll_forever(self):
        self.collector.arm(); self.chunks = []
        self.frames = []
        for size in range(100, 3300, 100):
            for delta in [0, 50]:
                frame = copy.deepcopy(self.expected)
                frame['candidate'].update(mode=0o100600, links=1, bytes=size+delta)
                self.frames.append(frame)
        with self.assertRaisesRegex(Failure, 'sample bound'): self.collect()
        self.assertEqual(self.calls.count('memory'), 32)
        self.assertEqual(self.closed, [22])

    def test_invalid_deadline_rejected_without_callbacks(self):
        for end in [True, -1, float('inf'), 100]:
            with self.subTest(end=end), self.assertRaises(Failure):
                LiveCollector(self.read, self.close, 2**32, end, clock=lambda: 0)
        self.assertEqual(self.calls, [])


    def test_reject_summary_is_bounded_redacted_and_emitted_before_terminal(self):
        self.collector.arm()
        self.frames[3]['candidate']['bytes'] = 2**32
        rows = []
        with self.assertRaises(Failure):
            self.collect_with_evidence(rows.append)
        kinds = [row['kind'] for row in rows]
        self.assertIn('reject', kinds)
        reject = next(row for row in rows if row['kind'] == 'reject')
        self.assertEqual(reject['reject_total'], 1)
        self.assertEqual(reject['non_event_line_count'], 0)
        self.assertEqual(reject['rejects'], [dict(reason='wrong_package', event_type='TYPE_VIEW_TEXT_CHANGED')])
        self.assertNotIn('other.app', repr(reject))
        self.assertNotIn('private', repr(reject))
        self.assertLess(kinds.index('reject'), kinds.index('terminal'))

    def test_no_reject_row_when_nothing_was_rejected(self):
        self.chunks = [event(100, 1000), event(100, 2001), event(2**31+1, 2002), event(3_000_000_000, 2003)]
        self.collector.arm()
        rows = []
        self.collect_with_evidence(rows.append)
        self.assertNotIn('reject', [row['kind'] for row in rows])


if __name__ == '__main__':
    unittest.main()
