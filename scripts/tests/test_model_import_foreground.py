"""Host guards for bracketing app -> Home -> app during one partial copy."""
import copy
import unittest

from model_import_device import Failure
from model_import_foreground import display_focus, observe_home_return


class ForegroundTest(unittest.TestCase):
    def setUp(self):
        self.expected = dict(process=dict(pid=1, uid=2, start_ticks=3), root_identity={},
                             record_sha256='a'*64, payload={},
                             candidate=dict(inode=10,name_sha256='b'*64,prefix_sha256='c'*64))
        self.focus = iter(['app.pkg', 'home.pkg', 'app.pkg'])
        self.sizes = iter([100, 120, 140, 160, 180, 200])
        self.rows = []

    def snapshot(self):
        size = next(self.sizes)
        if size is None:
            return None
        row = copy.deepcopy(self.expected)
        row['candidate'].update(mode=0o100600, links=1, bytes=size)
        return row

    def observe(self):
        return observe_home_return(self.snapshot, lambda:next(self.focus), self.expected,
                                   'app.pkg','home.pkg',2**32,self.rows.append)

    def test_order_and_continuity(self):
        self.assertEqual(self.observe()['status'],'VERIFIED_IN_FLIGHT_HOME_RETURN')
        self.assertEqual([x['phase'] for x in self.rows],['app','home','return'])

    def test_completion_during_return_preserves_home_bracket(self):
        self.sizes = iter([100,120,140,160,180,None])
        self.assertEqual(self.observe()['status'],'INCOMPLETE')
        self.assertEqual([x['phase'] for x in self.rows],['app','home'])

    def test_missing_home_focus_cannot_pass(self):
        self.focus = iter(['app.pkg','app.pkg','other.pkg'])
        self.sizes = iter([100,120,140,160,None])
        self.assertEqual(self.observe()['status'],'INCOMPLETE')
        self.assertEqual(len(self.rows),1)

    def test_transient_transport_failure_retries_without_guessing(self):
        events = iter(['app.pkg', Failure('device command failed'), 'home.pkg', 'app.pkg'])
        def focus():
            result = next(events)
            if isinstance(result, Failure):
                raise result
            return result
        self.focus = iter(focus, 'never');self.sizes=iter([100,120,130,140,160,180,200])
        self.assertEqual(self.observe()['status'],'VERIFIED_IN_FLIGHT_HOME_RETURN')
        self.assertEqual(len(self.rows),3)

    def test_oversized_or_duplicate_focus_does_not_validate(self):
        line=b'  mCurrentFocus=Window{a123 u0 app.pkg/.MainActivity}\r\n'
        self.assertEqual(display_focus(line),'app.pkg')
        self.assertIsNone(display_focus(line+line))
        self.assertIsNone(display_focus(b'mCurrentFocus=null\n'))
        self.assertIsNone(display_focus(b'  mCurrentFocus=Window{a123 u10 app.pkg/.MainActivity}\n'))
        with self.assertRaises(Failure):display_focus(b'a'*262145)
