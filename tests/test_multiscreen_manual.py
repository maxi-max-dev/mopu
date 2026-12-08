import asyncio,time,unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock
from mopu.contracts import Observations
from mopu.multiscreen_manual import control

class ManualTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.task={'id':'task','long_task':True,'steps':0}
  self.q=Mock();self.q.generation=1
  self.c=SimpleNamespace(queue=self.q,op=asyncio.Lock(),observations=Observations())
  self.tree={'snapshot':'s1','nodes':[{'node':1,'visible':True,'enabled':True,'package':'com.example.recruit.a','text':'立即沟通','description':'','view':'contact'},{'node':2,'visible':True,'enabled':True,'package':'com.example.recruit.a','editable':True,'text':'输入消息','description':'','view':'message'}]}
  self.b=SimpleNamespace(screens=[SimpleNamespace(display=4),SimpleNamespace(display=5)],bridge=AsyncMock())
  async def bridge(method,args):
   if method=='status':return {'screens':[{'id':4,'paused':False},{'id':5,'paused':False}]}
   if method=='tree':return self.tree
   return {'dispatched':True}
  self.b.bridge.side_effect=bridge
  self.job={'id':'job','task_id':'task','components':['com.example.recruit.a/a','com.example.recruit.b/a'],'_backend':self.b}
  self.m=SimpleNamespace(c=self.c,guard=Mock(),displays=SimpleNamespace(check_primary=AsyncMock()),inventory=AsyncMock(return_value={'screens':[{'display':4,'paused':False},{'display':5,'paused':False}]}))
 async def observe(self):return await control(self.m,self.job,{'operation':'observe','display':4},self.task)
 async def test_navigation_cannot_send(self):
  obs=await self.observe()
  with self.assertRaises(PermissionError):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'navigation'},self.task)
  self.assertFalse(any(c.args[0]=='action' for c in self.b.bridge.await_args_list))
 async def test_chat_text_blocked(self):
  obs=await self.observe()
  with self.assertRaises(ValueError):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'text','node':2,'value':'hello','input_kind':'navigation'},self.task)
 async def test_takeover_invalidates_old_epoch(self):
  obs=await self.observe();self.job['_display_epochs']={4:1}
  with self.assertRaises(ValueError):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'send','delivery_key':'x'},self.task)
 async def test_captcha_holds_only_affected_display(self):
  self.tree['nodes'][0]['text']='安全验证'
  result=await self.observe()
  self.assertEqual(result['blocked'],'captcha_or_risk');self.assertEqual(self.job['_held'],{4})
 async def test_pending_prevents_mutation(self):
  obs=await self.observe();self.task['pending_delivery']='x'
  with self.assertRaises(PermissionError):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'navigation'},self.task)
 async def test_unrelated_tree_changes_allow_same_node(self):
  self.tree['nodes'][0]['text']='职位详情'
  obs=await self.observe();self.tree['snapshot']='new'
  result=await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'navigation'},self.task)
  self.assertTrue(result['dispatched'])
 async def test_changed_target_refuses_dispatch(self):
  self.tree['nodes'][0]['text']='职位详情'
  obs=await self.observe();self.tree={'snapshot':'new','nodes':[{**self.tree['nodes'][0],'text':'立即沟通'}]}
  with self.assertRaises(ValueError):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'navigation'},self.task)

 async def test_phone_pause_resume_invalidates_observation_even_if_tree_unchanged(self):
  self.tree['nodes'][0]['text']='职位详情'
  self.tree['control_epoch']=10
  obs=await self.observe()
  self.tree['control_epoch']=12
  with self.assertRaises(ValueError):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'navigation'},self.task)
  self.assertFalse(any(c.args[0]=='action' for c in self.b.bridge.await_args_list))

 async def test_observation_exposes_exact_platform_for_each_display(self):
  first=await self.observe()
  second=await control(self.m,self.job,{'operation':'observe','display':5},self.task)
  self.assertEqual(first['send_contract']['platform'],'招聘平台 A')
  self.assertEqual(second['send_contract']['platform'],'招聘平台 B')

 async def test_platform_mismatch_explains_value_without_dispatch(self):
  obs=await self.observe()
  with self.assertRaisesRegex(ValueError,"candidate.platform must be '招聘平台 A'.*action_dispatched=false"):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'send','delivery_key':'same-key','candidate':{'platform':'boss','delivery_key':'same-key'}},self.task)
  self.q.begin_delivery.assert_not_called()
  self.assertFalse(any(c.args[0]=='action' for c in self.b.bridge.await_args_list))

 def test_tool_catalog_documents_candidate_platform(self):
  from mopu.mcp import TOOLS
  tool=next(t for t in TOOLS if t['name']=='phone_multiscreen')
  candidate=tool['inputSchema']['properties']['candidate']
  self.assertEqual(candidate['properties']['platform']['enum'],['招聘平台 A','招聘平台 B'])
  self.assertIn('platform',candidate['required'])

 async def test_known_jd_expansion_does_not_classify_prose_as_action(self):
  self.job['components'][0]='com.example.recruit.a/.Welcome'
  self.tree['nodes'][0].update(package='com.example.recruit.a',view='com.example.recruit.a:id/tv_description',**{'class':'android.widget.TextView'},text='工作职责：内容发布、微信运营、申请流程设计...  查看更多')
  obs=await self.observe()
  result=await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'navigation'},self.task)
  self.assertTrue(result['dispatched']);self.q.begin_delivery.assert_not_called()

 async def test_more_label_does_not_allow_unknown_publish_control(self):
  self.tree['nodes'][0].update(text='发布 查看更多',view='publish',**{'class':'android.widget.TextView'})
  obs=await self.observe()
  with self.assertRaises(PermissionError):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'navigation'},self.task)
  self.assertFalse(any(c.args[0]=='action' for c in self.b.bridge.await_args_list))

 async def test_visual_tap_requires_recent_screenshot(self):
  obs=await self.observe()
  with self.assertRaisesRegex(ValueError,'fresh screenshot'):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'tap','node':1,'x':20,'y':20,'input_kind':'navigation'},self.task)
  self.assertFalse(any(c.args[0]=='action' for c in self.b.bridge.await_args_list))
 async def test_launcher_icon_navigation_allowed(self):
  self.job['_launcher_packages']={'launcher'}
  self.tree['nodes'][0].update(package='launcher',text='招聘平台 A',view='launcher:id/icon')
  obs=await self.observe()
  r=await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'navigation'},self.task)
  self.assertTrue(r['dispatched'])

 async def test_home_launches_only_resolved_secondary_home_on_owned_display(self):
  self.job['_secondary_home']=['launcher/.Secondary'];self.b.adb=AsyncMock(return_value='ok')
  obs=await self.observe()
  r=await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'home','input_kind':'navigation'},self.task)
  self.assertTrue(r['dispatched']);self.b.adb.assert_awaited_once_with('shell','am','start','--display','4','-f','0x18000000','-n','launcher/.Secondary')
 async def test_home_without_secondary_launcher_fails_without_main_fallback(self):
  self.b.adb=AsyncMock();obs=await self.observe()
  with self.assertRaisesRegex(ValueError,'secondary launcher unavailable'):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'home','input_kind':'navigation'},self.task)
  self.b.adb.assert_not_awaited()
 async def test_literal_null_label_is_not_navigation_label(self):
  self.tree['nodes'][0].update(text='null',description='null',view='root')
  obs=await self.observe()
  with self.assertRaises(PermissionError):
   await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'click','node':1,'input_kind':'navigation'},self.task)
 async def test_static_live_frame_is_valid_screenshot(self):
  import tempfile,struct,os
  from pathlib import Path
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'frame.png';p.write_bytes(b'\x89PNG'+b'0'*12+struct.pack('>II',720,1280));os.utime(p,(time.time()-60,time.time()-60))
   self.b.screens[0].framepath=p;self.b.screens[0].video=Mock();self.b.screens[0].video.done.return_value=False
   async def refreshed():os.utime(p,None)
   self.b.screens[0].cw=SimpleNamespace(write=Mock(),drain=AsyncMock(side_effect=refreshed))
   r=await control(self.m,self.job,{'operation':'screenshot','display':4},self.task)
   self.assertEqual(r['width'],720);self.assertLess(r['frame_age_seconds'],1);self.b.screens[0].cw.write.assert_called_once_with(bytes([17]))

 async def test_apps_uses_device_resolved_launcher_component(self):
  self.job['_all_apps']=['launcher/.Apps'];self.b.adb=AsyncMock(return_value='ok')
  obs=await self.observe()
  r=await control(self.m,self.job,{'operation':'step','display':4,'observation_id':obs['observation']['id'],'step_action':'apps','input_kind':'navigation'},self.task)
  self.assertTrue(r['dispatched']);self.b.adb.assert_awaited_once_with('shell','am','start','--display','4','-f','0x18000000','-n','launcher/.Apps')

 async def test_delayed_static_capture_retries_read_without_app_input(self):
  import tempfile,struct,os
  from pathlib import Path
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'frame.png';p.write_bytes(b'\x89PNG'+b'0'*12+struct.pack('>II',720,1280));os.utime(p,(time.time()-60,time.time()-60))
   screen=self.b.screens[0];screen.framepath=p;screen.video=Mock();screen.video.done.return_value=False
   count=0
   async def refreshed():
    nonlocal count;count+=1
    if count==2:os.utime(p,None)
   screen.cw=SimpleNamespace(write=Mock(),drain=AsyncMock(side_effect=refreshed))
   r=await control(self.m,self.job,{'operation':'screenshot','display':4},self.task)
   self.assertLess(r['frame_age_seconds'],1)
   self.assertEqual([c.args[0] for c in screen.cw.write.call_args_list],[bytes([17]),bytes([17])])
   self.assertFalse(any(c.args[0]=='action' for c in self.b.bridge.await_args_list))
