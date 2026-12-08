import asyncio
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mopu.device import Device
from mopu.local_transport import adb_env, backend_env, create_forward, open_forward, private_directory


class LocalTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mopu-', dir='/tmp')
        self.state = Path(self.temp.name)
        self.config = {'host_transport': 'unix', 'serial': 'test', 'adb': sys.executable}

    def tearDown(self):
        self.temp.cleanup()

    def test_private_directory_and_conflicting_environment(self):
        with patch.dict(os.environ, {'ADB_SERVER_SOCKET': 'tcp:5037', 'ANDROID_ADB_SERVER_PORT': '5038'}):
            env = adb_env(self.config, self.state)
            self.assertEqual(env['ADB_SERVER_SOCKET'], 'localfilesystem:' + str(self.state/'sockets/adb.sock'))
            self.assertNotIn('ANDROID_ADB_SERVER_PORT', env)
            self.assertEqual(os.environ['ADB_SERVER_SOCKET'], 'tcp:5037')
        self.assertEqual(stat.S_IMODE((self.state/'sockets').stat().st_mode), 0o700)

    def test_symlink_directory_is_rejected_without_chmod(self):
        target = self.state/'other'; target.mkdir(mode=0o755)
        (self.state/'sockets').symlink_to(target, target_is_directory=True)
        with self.assertRaises(PermissionError):
            adb_env(self.config, self.state)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)

    def test_shared_directory_and_regular_file_are_preserved_and_rejected(self):
        directory = self.state/'sockets'; directory.mkdir(mode=0o755)
        with self.assertRaises(PermissionError): adb_env(self.config, self.state)
        directory.chmod(0o700)
        target = directory/'adb.sock'; target.write_text('preserve')
        with self.assertRaises(PermissionError): adb_env(self.config, self.state)
        self.assertEqual(target.read_text(), 'preserve')

    def test_unknown_mode_does_not_fall_back(self):
        with self.assertRaises(ValueError):
            adb_env(dict(self.config, host_transport='typo'), self.state)

    def test_unix_backend_avoids_native_agents_tcp_forward(self):
        env = backend_env(self.config, self.state)
        self.assertEqual(env['MOBILEMCP_LEGACY_ROBOT'], '1')
        self.assertTrue(env['ADB_SERVER_SOCKET'].startswith('localfilesystem:'))

    async def test_foreground_read_preserves_guard_and_unknown_state(self):
        device = Device(self.config, self.state)
        device.connected = True; device.lockfile = object()
        guard = unittest.mock.Mock()
        with patch('mopu.app_activity.read_foreground', AsyncMock(return_value={'status': 'known', 'label': 'Settings', 'package': 'com.android.settings'})), patch('mopu.device.asyncio.create_subprocess_exec') as spawn:
            result = await device.backend('mobile_get_foreground_app', generation=1, guard=guard)
            self.assertIn('com.android.settings', result['content'][0]['text'])
            self.assertEqual(guard.call_count, 2)
            spawn.assert_not_called()
        with patch('mopu.app_activity.read_foreground', AsyncMock(return_value={'status': 'locked'})):
            result = await device.backend('mobile_get_foreground_app')
            self.assertTrue(result['isError'])

    async def test_device_child_uses_private_server(self):
        script = self.state/'child.py'
        script.write_text('import os,json;print(json.dumps({k:v for k,v in os.environ.items() if k.startswith("ADB_SERVER") or k=="ANDROID_ADB_SERVER_PORT"}))')
        device = Device(self.config, self.state)
        with patch.dict(os.environ, {'ANDROID_ADB_SERVER_PORT': '5037'}):
            result = json.loads(await device.adb(str(script)))
        self.assertEqual(result, {'ADB_SERVER_SOCKET': 'localfilesystem:' + str(self.state/'sockets/adb.sock')})

    async def test_forward_uses_private_socket_and_no_rebind(self):
        adb = AsyncMock(return_value='')
        endpoint = await create_forward(self.config, self.state, adb, 'localabstract:screen')
        args = adb.call_args.args
        self.assertEqual(args, ('forward', '--no-rebind', endpoint, 'localabstract:screen'))
        self.assertTrue(endpoint.startswith('localfilesystem:' + str(self.state/'sockets/f-')))
        adb.side_effect = RuntimeError('unsupported')
        with self.assertRaisesRegex(RuntimeError, 'unsupported'):
            await create_forward(self.config, self.state, adb, 'localabstract:screen')
        self.assertEqual(adb.call_count, 2)

    async def test_private_stream_roundtrip(self):
        path = private_directory(self.config, self.state)/'stream.sock'
        async def echo(reader, writer):
            writer.write(await reader.readexactly(5)); await writer.drain()
            writer.close(); await writer.wait_closed()
        server = await asyncio.start_unix_server(echo, str(path))
        try:
            with patch('mopu.local_transport.asyncio.open_connection', side_effect=AssertionError('TCP forbidden')):
                reader, writer = await open_forward('localfilesystem:' + str(path))
                writer.write(b'video'); await writer.drain()
                self.assertEqual(await reader.readexactly(5), b'video')
                writer.close(); await writer.wait_closed()
        finally:
            server.close(); await server.wait_closed()

    async def test_failed_unix_connect_does_not_try_tcp(self):
        with patch('mopu.local_transport.asyncio.open_connection', side_effect=AssertionError('TCP fallback')):
            with self.assertRaises(OSError):
                await open_forward('localfilesystem:' + str(self.state/'missing.sock'))

    async def test_unix_http_keeps_host_origin_and_token_checks(self):
        from types import SimpleNamespace
        from aiohttp import web, ClientSession, UnixConnector
        from mopu.app import secure
        app = web.Application(middlewares=[secure])
        app['console'] = SimpleNamespace(origin='http://127.0.0.1:12345', token='test-only-token')
        async def ok(request): return web.json_response({'ok': True})
        app.router.add_get('/api/probe', ok)
        runner = web.AppRunner(app); await runner.setup()
        path = private_directory(self.config, self.state)/'http.sock'
        await web.UnixSite(runner, str(path)).start()
        try:
            async with ClientSession(connector=UnixConnector(path=str(path))) as session:
                async with session.get('http://127.0.0.1:12345/api/probe') as response:
                    self.assertEqual(response.status, 403)
                async with session.get('http://127.0.0.1:12345/api/probe', headers={'X-Phone-Token': 'test-only-token'}) as response:
                    self.assertEqual(response.status, 200)
                async with session.get('http://127.0.0.1:12345/api/probe', headers={'X-Phone-Token': 'test-only-token', 'Origin': 'https://untrusted.example'}) as response:
                    self.assertEqual(response.status, 403)
        finally:
            await runner.cleanup()


if __name__ == '__main__':
    unittest.main()
