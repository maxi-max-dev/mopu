import copy,time,unittest
import test_chat_resume

class DeliverySkipTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  await test_chat_resume.ChatResumeTests.asyncSetUp(self)
  self.t['deliveries'].append(dict(key='pending-key',review_id='old',outcome='uncertain',started_at=time.time()-10))
  self.t['pending_delivery']='pending-key'
 async def asyncTearDown(self):self.tmp.cleanup()
 def skip(self,**kw):
  r=dict(agent='a',agent_token='secret',action='delivery_skip',task_id=self.t['id'],key='pending-key',authorization_id='skip-current-user-message',user_authorization='Skip this unknown send; never retry',authorization_source='test/user-message',authorization_issued_at=self.issued,expected_generation=self.q.generation,review_version=self.q.review_version(self.t),accept_unknown=True,never_retry=True)
  r.update(kw);return r
 async def test_skip_preserves_unknown_counts_controls_and_blocks_replay(self):
  before=(self.t['steps'],len(self.t['deliveries']),self.q.owner,self.q.intake_open)
  req=self.skip();r=await self.c.agent_request(req)
  self.assertEqual(r['delivery']['outcome'],'uncertain');self.assertIsNone(self.t['pending_delivery'])
  self.assertEqual(before,(self.t['steps'],len(self.t['deliveries']),self.q.owner,self.q.intake_open))
  self.assertEqual(self.q.delivery_summary(self.t)['verified'],72)
  self.assertEqual(self.q.delivery_summary(self.t)['skipped_unknown'],1)
  self.assertEqual(self.q.delivery_summary(self.t)['pending'],0)
  self.assertTrue((await self.c.agent_request(req))['duplicate'])
  with self.assertRaises(PermissionError):self.q.begin_delivery(self.t,'pending-key')
  other=self.q.get(self.q.add('other','synthetic','b','B')['id'])
  with self.assertRaises(PermissionError):self.q.begin_delivery(other,'pending-key')
  self.q.begin_delivery(self.t,'different-key')
  self.assertEqual(self.t['pending_delivery'],'different-key')
  # Replaying old authorization must not clear a different pending send.
  self.assertTrue((await self.c.agent_request(req))['duplicate'])
  self.assertEqual(self.t['pending_delivery'],'different-key')
 async def test_stale_or_incomplete_requests_do_not_mutate(self):
  for changes in [dict(expected_generation=-1),dict(review_version='stale'),dict(key='wrong'),dict(accept_unknown=False),dict(never_retry=False),dict(authorization_source=''),dict(authorization_issued_at=0),dict(authorization_issued_at=float('nan')),dict(authorization_issued_at=time.time()-20)]:
   before=copy.deepcopy(self.t)
   with self.assertRaises((ValueError,PermissionError)):await self.c.agent_request(self.skip(**changes))
   self.assertEqual(self.t,before)
 async def test_takeover_fence_and_foreign_agent(self):
  self.q.data['last_human_stop_at']=time.time()
  with self.assertRaises(PermissionError):await self.c.agent_request(self.skip())
  self.c.agents['b']={'name':'B','token':'other','seen':time.monotonic()}
  with self.assertRaises(PermissionError):await self.c.agent_request(self.skip(agent='b',agent_token='other'))
 async def test_live_execution_rejected(self):
  self.q.current=self.t['id']
  with self.assertRaises(PermissionError):await self.c.agent_request(self.skip())
  self.assertEqual(self.t['pending_delivery'],'pending-key')
 async def test_reload_preserves_no_retry(self):
  await self.c.agent_request(self.skip())
  from mopu.tasks import Queue
  q=Queue(self.q.path);t=q.get(self.t['id'])
  self.assertEqual(q.delivery_summary(t)['skipped_unknown'],1)
  with self.assertRaises(PermissionError):q.begin_delivery(t,'pending-key')
