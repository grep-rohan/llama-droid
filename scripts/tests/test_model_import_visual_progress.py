"""Host tests use synthetic views/labels; no Android progress result is fabricated."""
import copy
import hashlib
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
import zlib

from model_import_device import Failure
from model_import_visual_progress import TARGET, capture_progress_frame, png_dimensions, verify_visible_progress

TOTAL = 2**32


def png(value):
    def chunk(kind, data):
        return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data))
    return (b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR', struct.pack('>IIBBBBB',1,1,8,0,0,0,0))
            +chunk(b'IDAT',zlib.compress(bytes([0,value])))+chunk(b'IEND',b''))


class FrameTest(unittest.TestCase):
    def setUp(self):
        self.expected = dict(process=dict(pid=7,uid=10234,start_ticks=90), root_identity={'inode':1},
                             record_sha256='a'*64, payload={'inode':2},
                             candidate=dict(inode=3,name_sha256='b'*64,prefix_sha256='c'*64))
        before = copy.deepcopy(self.expected)
        before['candidate'].update(mode=0o100600,links=1,bytes=64)
        after = copy.deepcopy(before);after['candidate']['bytes'] = 100
        self.focus = f'mCurrentFocus=Window{{123 u0 {TARGET}/.MainActivity}}\n'.encode()
        self.device = SimpleNamespace(call=Mock(side_effect=[self.focus,png(1),self.focus]))
        self.callback = SimpleNamespace(snapshot=Mock(side_effect=[before,after]), expected=self.expected,
                                        device=self.device,total=TOTAL,_bound=lambda end,fn:fn())

    def test_capture_uses_screencap_not_ui_automation_and_binds_bytes(self):
        raw,proof=capture_progress_frame(self.callback, 20)
        self.assertEqual(png_dimensions(raw),(1,1))
        self.assertEqual(proof['png_sha256'],hashlib.sha256(raw).hexdigest())
        self.assertEqual(proof['candidate_bytes_after'],100)
        self.assertEqual([c.args[0] for c in self.device.call.call_args_list],
                         [['shell','dumpsys','window'],['exec-out','screencap','-p'],['shell','dumpsys','window']])

    def test_missing_candidate_and_unfocused_app_do_not_take_screenshot(self):
        self.callback.snapshot.side_effect=[None]
        with self.assertRaises(Failure):capture_progress_frame(self.callback,20)
        self.device.call.assert_not_called()
        self.callback.snapshot=Mock(return_value={})
        self.device.call.side_effect=[b'mCurrentFocus=null']
        with self.assertRaises(Failure):capture_progress_frame(self.callback,20)
        self.assertEqual(self.device.call.call_count,1)

    def test_unfocused_after_or_completed_candidate_rejects_frame(self):
        self.device.call.side_effect=[self.focus,png(1),b'mCurrentFocus=null']
        with self.assertRaises(Failure):capture_progress_frame(self.callback,20)
        before=copy.deepcopy(self.expected);before['candidate'].update(mode=0o100600,links=1,bytes=64)
        end=copy.deepcopy(before);end['candidate']['bytes']=TOTAL
        self.callback.snapshot.side_effect=[before,end];self.device.call.side_effect=[self.focus,png(1),self.focus]
        with self.assertRaises(Failure):capture_progress_frame(self.callback,20)

    def test_truncated_or_wrong_format_rejected(self):
        for raw in [b'bad',png(1)[:-1]]:
            with self.assertRaises(Failure):png_dimensions(raw)


class SeriesTest(unittest.TestCase):
    def setUp(self):
        self.frames=[]
        for i,copied in enumerate([500_000_000,1_500_000_000,2_500_000_000]):
            raw=png(i)
            self.frames.append((raw,dict(png_sha256=hashlib.sha256(raw).hexdigest(),width=1,height=1,
                              pid=7,uid=10234,process_start_ticks=90,candidate_inode=3,
                              candidate_bytes_before=copied-10,candidate_bytes_after=copied+10,
                              partial_candidate_before_and_after=True),
                              f'{copied} of {TOTAL} bytes ({copied*100//TOTAL}%)'))

    def test_verified_exact_label_series_across_two_gib(self):
        result=verify_visible_progress(self.frames, TOTAL)
        self.assertEqual(result['status'],'VISUAL_PROGRESS_SERIES_ONLY')
        self.assertEqual(result['readings'][-1]['bytes'],2_500_000_000)
        self.assertFalse(result['committed_import_proven'])

    def test_wrong_label_hash_candidate_and_order_rejected(self):
        cases=[]
        for label in ['500000000 of 4294967296 bytes (12%)','500000011 of 4294967296 bytes (11%)','0 of 4294967296 bytes (0%)','500000000 of 4 bytes (11%)']:
            cases.append([(self.frames[0][0],self.frames[0][1],label),*self.frames[1:]])
        cases.extend([[self.frames[0],*reversed(self.frames[1:])], [self.frames[0]]*3])
        for key,value in [('candidate_inode',4),('png_sha256','f'*64),('partial_candidate_before_and_after',False)]:
            changed=copy.deepcopy(self.frames);changed[1][1][key]=value;cases.append(changed)
        for case in cases:
            with self.assertRaises(Failure):verify_visible_progress(case,TOTAL)


if __name__ == '__main__': unittest.main()
