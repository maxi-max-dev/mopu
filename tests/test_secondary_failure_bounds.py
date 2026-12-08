import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mopu.device import Device
from mopu.multiscreen_backend import Screen
from mopu.transfers import Transfers
from mopu.transport_guard import stop_process


class SecondaryFailureBounds(unittest.IsolatedAsyncioTestCase):
    async def test_real_transfer_timeout_latches_and_blocks_next_spawn(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'fake-adb'
            path.write_text('#!/bin/sh\nexec sleep 30\n');path.chmod(0o700)
            device=Device({'adb':str(path),'serial':'fake'},tmp)
            device.connected=True;device.lockfile=object()
            transfer=Transfers(tmp,device);started=time.monotonic()
            with self.assertRaisesRegex(RuntimeError,'超时'):
                await transfer.run('test',lambda:None,timeout=.05)
            self.assertLess(time.monotonic()-started,1)
            self.assertEqual(json.loads((Path(tmp)/'transport-fault.json').read_text())['reason'],'transfer_timeout')
            with patch('mopu.transfers.asyncio.create_subprocess_exec',AsyncMock()) as spawn:
                with self.assertRaises(RuntimeError):await transfer.run('never',lambda:None)
                spawn.assert_not_called()

    async def test_screen_unkillable_children_cleanup_returns_and_records_failure(self):
        async def never():await asyncio.Event().wait()
        process=Mock(returncode=None,pid=123,wait=AsyncMock(side_effect=never))
        decoder=Mock(returncode=None,pid=124,wait=AsyncMock(side_effect=never),stdin=Mock())
        device=SimpleNamespace(fault_transport=Mock())
        screen=Screen(SimpleNamespace(c=SimpleNamespace(device=device)),'test')
        screen.proc=process;screen.decoder=decoder
        async def bounded(p):return await stop_process(p,grace=.01)
        started=time.monotonic()
        with patch('mopu.multiscreen_backend.stop_process',side_effect=bounded):await screen.close()
        self.assertLess(time.monotonic()-started,.3)
        self.assertFalse(screen.closed_processes)
        self.assertEqual(device.fault_transport.call_count,2)
        process.kill.assert_called_once();decoder.kill.assert_called_once()

    async def test_transfer_and_short_adb_share_one_process_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            device=Device({'adb':'unused','serial':'fake'},tmp)
            device.connected=True;device.lockfile=object()
            transfer=Transfers(tmp,device)
            with patch.object(transfer,'_run',AsyncMock(return_value=b'ok')) as run:
                async with device.adb_lock:
                    task=asyncio.create_task(transfer.run('test',lambda:None))
                    await asyncio.sleep(.01)
                    run.assert_not_called()
                self.assertEqual(await task,b'ok')

