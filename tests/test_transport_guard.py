import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from mopu.device import Device
from mopu.launcher import ensure_console
from mopu.transport_guard import stop_process


class TransportGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = {'serial':'test', 'adb':'/not-a-real-adb', 'backend_command':['unused']}
        self.d = Device(self.config, self.tmp.name)

    async def test_unkillable_process_cleanup_is_bounded(self):
        async def never():
            await asyncio.Event().wait()
        p = Mock(returncode=None, pid=1234, wait=AsyncMock(side_effect=never))
        started = time.monotonic()
        self.assertFalse(await stop_process(p, grace=.02))
        self.assertLess(time.monotonic()-started, .5)
        p.terminate.assert_called_once()
        p.kill.assert_called_once()

    async def test_real_local_child_is_reaped(self):
        p = await asyncio.create_subprocess_exec(sys.executable, '-c', 'import time; time.sleep(60)')
        self.assertTrue(await stop_process(p, grace=.3))
        self.assertIsNotNone(p.returncode)

    async def test_exited_parent_does_not_hide_stuck_group(self):
        p = Mock(returncode=0, pid=1234, wait=AsyncMock(return_value=0))
        with patch('mopu.transport_guard.os.killpg') as signal_group, \
             patch('mopu.transport_guard.group_exists', return_value=True):
            self.assertFalse(await stop_process(p, group=True, grace=.02))
            self.assertEqual(signal_group.call_count, 2)

    async def test_timeout_latches_and_queued_command_cannot_spawn(self):
        started = asyncio.Event()
        async def blocked():
            started.set()
            await asyncio.Event().wait()
        p = Mock(pid=1234, returncode=None, communicate=AsyncMock(side_effect=blocked))
        with patch('mopu.device.asyncio.create_subprocess_exec', AsyncMock(return_value=p)) as spawn, \
             patch('mopu.device.stop_process', AsyncMock(return_value=False)) as cleanup:
            first = asyncio.create_task(self.d.adb('shell', 'input', 'tap', '1', '1', timeout=.02))
            await started.wait()
            second = asyncio.create_task(self.d.adb('devices'))
            result = await asyncio.gather(first, second, return_exceptions=True)
            self.assertTrue(all(isinstance(x, RuntimeError) for x in result))
            spawn.assert_awaited_once()
            cleanup.assert_awaited_once()
        self.assertEqual(json.loads((Path(self.tmp.name)/'transport-fault.json').read_text())['reason'], 'adb_timeout')

    async def test_latch_survives_new_device_and_blocks_all_entrypoints(self):
        self.d.fault_transport('adb_timeout', 1234)
        other = Device(self.config, self.tmp.name)
        other.connected = True
        other.control = Mock()
        with patch('mopu.device.asyncio.create_subprocess_exec', AsyncMock()) as spawn:
            for call in (other.adb('devices'), other.connect(), other.backend(), other.send(b'x')):
                with self.assertRaisesRegex(RuntimeError, '显式恢复'):
                    await call
            spawn.assert_not_called()
        other.control.write.assert_not_called()

    async def test_unwritable_state_still_blocks_this_instance(self):
        with patch('mopu.device.atomic', side_effect=OSError('disk full')):
            self.d.fault_transport('adb_timeout', 1234)
        with self.assertRaises(RuntimeError):
            self.d.check_transport()
        self.assertIn('无法写盘', self.d.error)

    async def test_successful_commands_are_serialized(self):
        active = 0
        peak = 0
        async def spawn(*args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            async def communicate():
                nonlocal active
                await asyncio.sleep(.01)
                active -= 1
                return b'ok\n', b''
            return Mock(returncode=0, communicate=AsyncMock(side_effect=communicate))
        with patch('mopu.device.asyncio.create_subprocess_exec', spawn):
            self.assertEqual(await asyncio.gather(*(self.d.adb('devices') for _ in range(4))), ['ok']*4)
        self.assertEqual(peak, 1)

    async def test_cancelled_stuck_command_latches(self):
        ready = asyncio.Event()
        async def blocked():
            ready.set()
            await asyncio.Event().wait()
        p = Mock(pid=1234, returncode=None, communicate=AsyncMock(side_effect=blocked))
        with patch('mopu.device.asyncio.create_subprocess_exec', AsyncMock(return_value=p)), \
             patch('mopu.device.stop_process', AsyncMock(return_value=False)):
            task = asyncio.create_task(self.d.adb('devices'))
            await ready.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.d.transport_fault, 'adb_cleanup_stuck')

    async def test_maintenance_blocks_launcher_without_probe_or_spawn(self):
        (Path(self.tmp.name)/'maintenance-paused.json').write_text('{}')
        with patch('mopu.launcher.subprocess.Popen') as spawn, patch('mopu.launcher.urllib.request.urlopen') as probe:
            with self.assertRaisesRegex(RuntimeError, '暂停维护'):
                ensure_console(self.tmp.name)
            spawn.assert_not_called()
            probe.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, '暂停维护'):
            await self.d.adb('devices')

    async def test_direct_serve_is_blocked_before_console_creation(self):
        from mopu.app import serve
        (Path(self.tmp.name)/'maintenance-paused.json').write_text('{}')
        with patch('mopu.app.Console') as console:
            with self.assertRaisesRegex(RuntimeError, '暂停维护'):
                await serve(self.config, self.tmp.name)
            console.assert_not_called()
