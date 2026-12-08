import struct
import unittest
from unittest.mock import AsyncMock, patch
from mopu.device import Device

class SparseTouchTests(unittest.IsolatedAsyncioTestCase):
    def device(self):
        d=Device({'serial':'test'},'/unused')
        d.width,d.height=720,1600
        d.send=AsyncMock();d.broadcast=AsyncMock()
        return d

    async def test_collapsed_drag_gets_continuous_moves_before_release(self):
        d=self.device()
        with patch('mopu.device.time.monotonic',return_value=10), patch('mopu.device.asyncio.sleep',new=AsyncMock()) as sleep:
            await d.touch(0,360,1500,720,1600)
            await d.touch(1,360,500,720,1600)
        packets=[struct.unpack('>BBQiiHHHII',c.args[0]) for c in d.send.await_args_list]
        self.assertEqual(packets[0][1],0); self.assertEqual(packets[-1][1],1)
        moves=packets[1:-1]
        self.assertGreater(len(moves),3)
        self.assertTrue(all(p[1]==2 for p in moves))
        self.assertTrue(all(a[4]>b[4] for a,b in zip(packets[:1]+moves,moves)))
        self.assertAlmostEqual(sum(c.args[0] for c in sleep.await_args_list),.252)
        self.assertIsNone(d.active_touch)

    async def test_live_motion_and_stationary_taps_do_not_get_delays(self):
        d=self.device()
        with patch('mopu.device.asyncio.sleep',new=AsyncMock()) as sleep:
            await d.touch(0,360,1500,720,1600)
            await d.touch(2,360,1490,720,1600)
            d.touch_feedback['last_packet']-=1
            await d.touch(2,360,500,720,1600)
            await d.touch(1,360,500,720,1600)
        sleep.assert_not_awaited()
        self.assertEqual(d.send.await_count,4)

    async def test_revocation_stops_remaining_interpolation_without_replay(self):
        d=self.device(); calls=0
        def guard():
            nonlocal calls
            calls+=1
            if calls==3: raise PermissionError('revoked')
        with patch('mopu.device.time.monotonic',return_value=10), patch('mopu.device.asyncio.sleep',new=AsyncMock()):
            await d.touch(0,360,1500,720,1600)
            with self.assertRaises(PermissionError): await d.touch(1,360,500,720,1600,guard)
        self.assertEqual(d.send.await_count,3)
        self.assertGreater(d.active_touch[1],500)
