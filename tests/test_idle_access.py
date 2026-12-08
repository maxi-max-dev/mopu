import asyncio
import copy
import time
import unittest
from unittest.mock import AsyncMock, patch
import test_whole_task

class IdleAccessTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=test_whole_task.WholeTaskTests.asyncSetUp
    asyncTearDown=test_whole_task.WholeTaskTests.asyncTearDown
    call=test_whole_task.WholeTaskTests.call
    args=test_whole_task.WholeTaskTests.args
    start=test_whole_task.WholeTaskTests.start
    source=test_whole_task.WholeTaskTests.source
    checks=test_whole_task.WholeTaskTests.checks
    send=test_whole_task.WholeTaskTests.send
    async def other(self, suffix='two'):
        self.c.agents.setdefault('other',{'name':'Other','token':'other-secret','seen':time.monotonic()})
        return await self.c.agent_request(dict(self.args(),authorization_id='other-grant-'+suffix,action='start',agent='other',agent_token='other-secret'))
    async def test_one_release_allows_successive_agents_without_old_queue_running(self):
        old=self.q.get(self.q.add('Historic','Do not run','historic','Historic')['id'])
        before=copy.deepcopy(old)
        await self.start()
        await self.call('finish',result='Synthetic verified',checks=self.checks(self.source()))
        self.assertTrue(self.q.intake_open);self.assertEqual(self.q.owner,'agent')
        self.assertIsNone(self.q.claim('historic'))
        r=await self.other();self.assertEqual(self.q.claim('other')['task']['id'],r['task_id'])
        self.assertEqual(old,before)
    async def test_two_simultaneous_starts_have_one_winner_before_wait(self):
        results=await asyncio.gather(self.call('start',**self.args()),self.other(),return_exceptions=True)
        self.assertEqual(sum(isinstance(x,dict) for x in results),1)
        self.assertEqual(sum(isinstance(x,PermissionError) for x in results),1)
        self.assertEqual(len(self.q.data['tasks']),1)
    async def test_lease_even_with_offline_agent_cannot_be_preempted(self):
        await self.start();lease=copy.deepcopy(self.q.lease)
        self.c.agents['fresh-ai']['seen']=time.monotonic()-10_000;self.task['claim_until']=time.monotonic()-10_000
        with self.assertRaises(PermissionError):await self.other()
        self.assertEqual(self.q.lease,lease)
    async def test_expired_lease_offline_agent_allows_new_authorized_task(self):
        await self.start();self.q.lease['expires']=0
        self.c.agents['fresh-ai']['seen']=time.monotonic()-10_000;self.task['claim_until']=time.monotonic()-10_000
        await self.other()
        self.assertTrue(self.q.needs_review(self.task))
        self.assertEqual(self.q.claim('other')['task']['agent'],'other')
    async def test_stopped_and_trash_and_cancelled_tasks_do_not_block(self):
        for status,trash in [('blocked',False),('blocked',True),('cancelled',False),('unverified',False)]:
            old=self.q.get(self.q.add('Historic '+status,'Stopped','fresh-ai','Fresh AI',authorized_new=True)['id'])
            old.update(status=status,steps=2214,long_task=True,stop_reason='needs_review',deliveries=[{'key':status+str(trash),'outcome':'delivered'}])
            if trash:old['deleted_at']='synthetic date'
        before=copy.deepcopy(self.q.data['tasks'])
        await self.start()
        self.assertEqual([t for t in self.q.data['tasks'] if t['id']!=self.task['id']],before)
    async def test_cancel_old_review_keeps_evidence_and_cannot_resume(self):
        old=self.q.get(self.q.add('Old 招聘平台 A','Never resume','fresh-ai','Fresh AI')['id'])
        old.update(status='blocked',steps=2214,long_task=True,stop_reason='needs_review',deleted_at='synthetic',deliveries=[{'key':'old-recipient','outcome':'delivered'}])
        before=copy.deepcopy(old)
        await self.c.control({'action':'cancel','id':old['id']})
        for k in ['steps','deliveries','deleted_at']:self.assertEqual(old[k],before[k])
        self.assertFalse(self.q.needs_review(old))
        with self.assertRaises(PermissionError):await self.call('start',**self.args(task_id=old['id']))
        await self.start()
        with self.assertRaises(PermissionError):await self.send('old-recipient')
        self.c.device.backend.assert_not_called()
    async def test_trash_pending_still_blocks_without_creating_task(self):
        old=self.q.get(self.q.add('Uncertain','Keep','fresh-ai','Fresh AI')['id'])
        old.update(status='blocked',deleted_at='synthetic',pending_delivery='uncertain')
        with self.assertRaises(PermissionError):await self.call('start',**self.args())
        with self.assertRaises(PermissionError):await self.c.control({'action':'cancel','id':old['id']})
        self.assertEqual(len(self.q.data['tasks']),1)
    async def test_takeover_rejects_new_grant_and_lease_until_new_handoff(self):
        await self.start();await self.c.control({'action':'takeover'})
        with self.assertRaises(PermissionError):await self.other()
        with self.assertRaises(PermissionError):await self.call('heartbeat')
        self.assertFalse(self.q.intake_open)
        await self.c.control({'action':'release'});await self.other()
    async def test_takeover_during_inflight_read_discards_result(self):
        await self.start();entered=asyncio.Event();done=asyncio.Event()
        async def read(*a):entered.set();await done.wait();return {'content':[{'type':'text','text':'late'}]}
        self.c.device.backend=AsyncMock(side_effect=read)
        reading=asyncio.create_task(self.call('call',name='mobile_list_elements_on_screen'))
        await entered.wait();taking=asyncio.create_task(self.c.control({'action':'takeover'}))
        await asyncio.sleep(0);self.assertIsNone(self.q.lease)
        done.set();result=await asyncio.gather(reading,taking,return_exceptions=True)
        self.assertIsInstance(result[0],PermissionError);self.assertEqual(self.q.owner,'human')
    async def test_restart_closes_intake(self):
        from mopu.tasks import Queue
        await self.start();q=Queue(self.q.path)
        self.assertFalse(q.intake_open);self.assertIsNone(q.intake_task)
    async def test_grace_reserved_for_original_agent(self):
        await self.start();self.c.device.connected=False;self.c.disconnected()
        with self.assertRaises(PermissionError):await self.other()

if __name__=='__main__':unittest.main()
