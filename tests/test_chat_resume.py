import tempfile,time,copy,unittest
from unittest.mock import AsyncMock
from mopu.app import Console
from test_control import CONFIG

class ChatResumeTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.c=Console(CONFIG,self.tmp.name);self.q=self.c.queue
  self.c.device.connected=True;self.c.device.clear_actions=AsyncMock();self.c.device.release_touch=AsyncMock()
  self.c.agents['a']={'name':'A','token':'secret','seen':time.monotonic()}
  self.t=self.q.get(self.q.add('Test','Synthetic only','a','A')['id'])
  self.t.update(status='blocked',steps=4112,deliveries=[dict(key=str(i),review_id='old',outcome='delivered') for i in range(72)])
  self.q.owner='human';self.issued=time.time()
 async def asyncTearDown(self):self.tmp.cleanup()
 def request(self,**kw):
  return dict(agent='a',agent_token='secret',action='resume',task_id=self.t['id'],authorization_id='chat-resume-test',user_authorization='Resume synthetic task',authorization_source='synthetic conversation / message',authorization_issued_at=self.issued,expected_generation=self.q.generation,review_version=self.q.review_version(self.t),scope='Synthetic only',review_note='Checked evidence',checked_progress=True,checked_uncertainty=True,total_max_calls=20000,total_max_deliveries=250,expires_at=time.time()+7200,**kw)
 async def test_resume_wait_observe_no_console_and_takeover_replay_denied(self):
  req=self.request();r=await self.c.agent_request(req)
  self.assertEqual(r['task_limits']['call_ceiling'],20000);self.assertEqual(r['continuation']['remaining_calls'],15888)
  self.assertTrue(self.q.intake_open);lease=self.q.claim('a')['lease']
  self.c.device.backend=AsyncMock(return_value={'content':[]})
  await self.c.agent_request(dict(agent='a',agent_token='secret',action='call',lease=lease,name='mobile_list_elements_on_screen'))
  self.assertEqual(self.t['steps'],4113)
  await self.c.transition_to('human','User takeover')
  replay=await self.c.agent_request(req);self.assertTrue(replay['duplicate']);self.assertFalse(self.q.intake_open)
  with self.assertRaises(PermissionError):await self.c.agent_request(dict(agent='a',agent_token='secret',action='heartbeat',lease=lease))
  req2=self.request();req2['authorization_id']='renamed-old-instruction'
  with self.assertRaises(PermissionError):await self.c.agent_request(req2)
 async def test_new_instruction_after_takeover_can_resume(self):
  await self.c.agent_request(self.request());self.q.claim('a')
  await self.c.transition_to('human','User takeover');self.issued=time.time()
  req=self.request();req['authorization_id']='genuinely-new-user-message'
  await self.c.agent_request(req);self.assertEqual(self.q.owner,'agent')
 async def test_wrong_client_stale_digest_generation_and_missing_source(self):
  for field,value in [('review_version','old'),('expected_generation',-1),('authorization_source',''),('authorization_issued_at',0),('authorization_issued_at',float('nan'))]:
   req=self.request();req[field]=value
   with self.assertRaises((ValueError,PermissionError)):await self.c.agent_request(req)
  self.assertNotIn('reviews',self.t)
 async def test_other_live_lease_not_preempted(self):
  other=self.q.get(self.q.add('Other','Synthetic','b','B')['id']);self.q.prioritize(other['id']);self.q.owner='agent';self.q.intake_open=True;self.q.intake_task=other['id']
  lease=self.q.claim('b')['lease']
  with self.assertRaises(PermissionError):await self.c.agent_request(self.request())
  self.assertEqual(self.q.lease['token'],lease)
 async def test_pending_retained_and_send_blocked(self):
  self.t['pending_delivery']='old-uncertain';before=copy.deepcopy(self.t['deliveries'])
  await self.c.agent_request(self.request());self.assertEqual(self.t['deliveries'],before)
  with self.assertRaises(PermissionError):self.q.begin_delivery(self.t,'new-send')
 async def test_connection_failure_consumes_grant(self):
  self.c.device.connected=False;self.c.device.connect=AsyncMock(side_effect=RuntimeError('offline'))
  req=self.request()
  with self.assertRaises(RuntimeError):await self.c.agent_request(req)
  self.assertFalse(self.q.intake_open)
  self.assertTrue((await self.c.agent_request(req))['duplicate']);self.c.device.connect.assert_awaited_once()
 async def test_new_task_chat_authorization_needs_no_handoff(self):
  self.t['status']='cancelled'
  req=dict(agent='a',agent_token='secret',action='start',title='New synthetic',instruction='No sends',user_authorization='Start new task now',authorization_id='new-chat-task',authorization_source='test chat',authorization_issued_at=self.issued,expected_generation=self.q.generation,max_calls=50,max_deliveries=0)
  await self.c.agent_request(req);self.assertEqual(self.q.owner,'agent');self.assertTrue(self.q.intake_open)
  await self.c.transition_to('human','Human takeover')
  self.assertTrue((await self.c.agent_request(req))['duplicate']);self.assertFalse(self.q.intake_open)
 async def test_restart_retains_stop_fence_and_does_not_reclaim(self):
  await self.c.transition_to('human','Takeover');stamp=self.q.data['last_human_stop_at']
  from mopu.tasks import Queue
  q=Queue(self.q.path);self.assertEqual(q.data['last_human_stop_at'],stamp);self.assertFalse(q.intake_open)
