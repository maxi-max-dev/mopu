import unittest,struct
from types import SimpleNamespace
from unittest.mock import Mock,AsyncMock
from mopu.multiscreen_touch import dispatch

class TouchTests(unittest.IsolatedAsyncioTestCase):
 def setUp(self):
  self.writer=SimpleNamespace(write=Mock(),drain=AsyncMock())
  self.screen=SimpleNamespace(display=5,size=(720,1280),cw=self.writer,broadcast=Mock())
  self.manager=SimpleNamespace(guard=Mock(),inventory=AsyncMock(return_value={'screens':[{'display':5,'paused':False}]}))
 async def test_home_uses_display_bound_socket(self):
  await dispatch(self.manager,{},self.screen,'home')
  self.assertEqual(self.writer.write.call_args_list[0].args[0],struct.pack('>BBIII',0,0,3,0,0))
 async def test_main_display_rejected(self):
  self.screen.display=0
  with self.assertRaises(ValueError):await dispatch(self.manager,{},self.screen,'home')
  self.writer.write.assert_not_called()
 async def test_bad_coordinates_no_down(self):
  with self.assertRaises(ValueError):await dispatch(self.manager,{},self.screen,'tap',[720,20])
  self.writer.write.assert_not_called()
 async def test_human_takeover_no_input(self):
  self.manager.inventory.return_value={'screens':[{'display':5,'paused':True}]}
  with self.assertRaises(PermissionError):await dispatch(self.manager,{},self.screen,'tap',[20,20])
  self.writer.write.assert_not_called()
 async def test_takeover_during_gesture_stops_remaining_packets(self):
  job={}
  async def drain():job['_held']={5}
  self.writer.drain.side_effect=drain
  with self.assertRaises(PermissionError):await dispatch(self.manager,job,self.screen,'swipe',[20,400,20,100])
  self.assertEqual(self.writer.write.call_count,1)
 async def test_slow_inventory_does_not_stretch_finger_down(self):
  import asyncio,time
  async def inv(job):
   await asyncio.sleep(.1)
   return {'screens':[{'display':5,'paused':False}]}
  self.manager.inventory.side_effect=inv
  times=[];self.writer.write.side_effect=lambda packet:times.append(time.monotonic())
  await dispatch(self.manager,{},self.screen,'swipe',[20,400,20,100])
  self.assertLess(times[-1]-times[0],.5)
 async def test_tap_down_up(self):
  await dispatch(self.manager,{},self.screen,'tap',[100,200])
  packets=[c.args[0] for c in self.writer.write.call_args_list]
  self.assertEqual([p[1] for p in packets],[0,1])
