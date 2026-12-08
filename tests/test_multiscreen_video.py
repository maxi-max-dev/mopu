import asyncio, unittest
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock
from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from mopu.multiscreen_console import console_view
from mopu.multiscreen_backend import Screen, Backend

class LiveTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.s=Screen(None,'test'); self.s.display=4;self.s.size=(720,1280);self.s.video=Mock();self.s.video.done.return_value=False;self.s.cw=Mock();self.s.cw.drain=AsyncMock();self.s.config_packet=b'config'
  self.job={'_backend':SimpleNamespace(screens=[self.s])};self.manager=SimpleNamespace(jobs={'j':self.job},guard=Mock());app=web.Application();app['console']=SimpleNamespace(multiscreen_jobs=self.manager);app.router.add_route('*','/api/multiscreen/{job}/{operation}/{display}',console_view);self.client=TestClient(TestServer(app));await self.client.start_server()
 async def asyncTearDown(self): await self.client.close()
 async def test_stream_and_revoke(self):
  ws=await self.client.ws_connect('/api/multiscreen/j/stream/4');self.assertEqual((await ws.receive_json())['width'],720);self.assertEqual((await ws.receive()).data,b'config');self.s.cw.write.assert_called_once_with(bytes([17]));self.s.broadcast(b'frame');self.assertEqual((await ws.receive()).data,b'frame');self.manager.guard.side_effect=PermissionError('revoked');msg=await asyncio.wait_for(ws.receive(),2);self.assertIn(msg.type,(WSMsgType.CLOSE,WSMsgType.CLOSED));await ws.close()
 async def test_slow_viewer_bounded(self):
  q=asyncio.Queue(maxsize=1);self.s.viewers.add(q);self.s.broadcast(b'a');self.s.broadcast(b'b');self.assertIsNone(q.get_nowait());self.assertNotIn(q,self.s.viewers)
 async def test_action_receipts(self):
  b=object.__new__(Backend);b.screens=[self.s];b.adb=AsyncMock(return_value='Result: Bundle[{result={"dispatched":true}}]');q=asyncio.Queue();self.s.viewers.add(q);await b.bridge('action',{'display':4,'target':{'bounds':[2,3,20,30]},'action':'click'});self.assertEqual((await q.get())['state'],'pending');self.assertEqual((await q.get())['state'],'dispatched');b.adb.side_effect=RuntimeError('lost');
  with self.assertRaises(RuntimeError):await b.bridge('action',{'display':4,'target':{'bounds':[2,3,20,30]},'action':'click'})
  self.assertEqual((await q.get())['state'],'pending');self.assertEqual((await q.get())['state'],'unknown')
 async def test_publish_list_is_not_an_action(self):
  b=object.__new__(Backend);b.screens=[self.s];b.adb=AsyncMock(return_value='Result: Bundle[{result={"ok":true}}]')
  self.assertEqual(await b.bridge('publish',[{'id':4}]),{'ok':True})
 async def test_negative_dispatch_receipt(self):
  b=object.__new__(Backend);b.screens=[self.s];b.adb=AsyncMock(return_value='Result: Bundle[{result={"dispatched":false}}]');q=asyncio.Queue();self.s.viewers.add(q)
  await b.bridge('action',{'display':4,'target':{'bounds':[0,0,2,2]},'action':'click'})
  self.assertEqual((await q.get())['state'],'pending');self.assertEqual((await q.get())['state'],'not_dispatched')
 async def test_viewer_cannot_inject_input(self):
  ws=await self.client.ws_connect('/api/multiscreen/j/stream/4')
  await ws.receive_json();await ws.receive()
  await ws.send_json({'type':'touch','action':0,'x':20,'y':30})
  await ws.send_json({'type':'text','text':'must not dispatch'})
  self.s.broadcast(b'read-only-frame');self.assertEqual((await ws.receive()).data,b'read-only-frame')
  await ws.close();await asyncio.sleep(1.1)
  self.s.cw.write.assert_called_once_with(bytes([17]));self.assertEqual(len(self.s.viewers),0)
 async def test_unowned_display_and_missing_job_rejected(self):
  for url in ['/api/multiscreen/j/stream/999','/api/multiscreen/missing/stream/4']:
   response=await self.client.get(url);self.assertEqual(response.status,409)
  self.s.cw.write.assert_not_called();self.assertEqual(len(self.s.viewers),0)
 async def test_static_stream_survives_heartbeat(self):
  ws=await self.client.ws_connect('/api/multiscreen/j/stream/4')
  await ws.receive_json();await ws.receive()
  reader=asyncio.create_task(ws.receive())
  await asyncio.sleep(32)
  self.assertFalse(ws.closed);self.assertFalse(reader.done())
  self.s.broadcast(b'after-idle');self.assertEqual((await asyncio.wait_for(reader,2)).data,b'after-idle')
  await ws.close();await asyncio.sleep(1.1);self.assertEqual(len(self.s.viewers),0)
if __name__=='__main__':unittest.main()

