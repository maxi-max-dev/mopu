import asyncio
import tempfile
import time
import unittest
from unittest.mock import AsyncMock
from mopu.app import Console
from test_control import CONFIG

class WholeTransferTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.c=Console(CONFIG,self.tmp.name);self.q=self.c.queue
        self.c.device.connected=True
        self.c.device.clear_actions=AsyncMock();self.c.device.release_touch=AsyncMock()
        self.c.agents['test']={'name':'Test','token':'token','seen':time.monotonic()}
        self.q.owner='agent';self.q.intake_open=True
        self.lease=None
        r=await self.call('start',title='File acceptance',instruction='Only synthetic scoped file test',user_authorization='Test files',authorization_id='file-budget-test',max_calls=8,max_deliveries=0)
        self.task=self.q.get(r['task_id']);self.lease=(await self.call('wait'))['lease']
        self.c.transfers.handle=AsyncMock(return_value={'available_bytes':100})
    async def asyncTearDown(self):
        await self.c.transfer_jobs.close();self.tmp.cleanup()
    async def call(self,action,**kw):
        return await self.c.agent_request({'agent':'test','agent_token':'token','lease':self.lease,'action':action,**kw})
    async def file(self,name,**kw):return await self.call('call',name='mobile_transfer_'+name,arguments=kw)
    async def test_original_budget_charged_and_exhaustion_prevents_dispatch(self):
        for _ in range(8):await self.file('space')
        self.assertEqual(self.task['steps'],8)
        with self.assertRaises(PermissionError):await self.file('space')
        self.assertEqual(self.c.transfers.handle.await_count,8)
    async def test_deadline_and_takeover_prevent_dispatch(self):
        self.q.stage(self.task)['expires_at']=time.time()-1
        with self.assertRaises(PermissionError):await self.file('space')
        self.c.transfers.handle.assert_not_awaited()
        self.q.invalidate('takeover')
        with self.assertRaises(PermissionError):await self.file('space')
    async def test_pending_send_prevents_file_mutation(self):
        self.task['pending_delivery']='uncertain'
        with self.assertRaises(PermissionError):await self.file('scope',source_root='/tmp/source',destination_root='/tmp/dest',user_authorization='test')
        self.c.transfers.handle.assert_not_awaited()
    async def test_background_chunks_stop_at_original_ceiling(self):
        async def chunk(*args,**kw):
            return {'id':'abc','uploaded':self.c.transfers.handle.await_count,'size':100,'status':'uploading'}
        self.c.transfers.handle.side_effect=chunk
        await self.file('start',operation='push',source='fixture',sha256='a'*64)
        await asyncio.gather(*list(self.c.transfer_jobs.workers))
        job=next(iter(self.c.transfer_jobs.jobs.values()))
        self.assertEqual(job['status'],'interrupted')
        self.assertEqual(self.task['steps'],8)
        self.assertEqual(self.task['file_chunks'],7)
        self.assertEqual(self.c.transfers.handle.await_count,7)
    async def test_poll_counts_and_checks_deadline_without_waiting_for_operation_lock(self):
        self.c.transfer_jobs.jobs['j']={'id':'j','task_id':self.task['id'],'status':'complete'}
        async with self.c.op:
            await asyncio.wait_for(self.file('job',job_id='j'),.2)
        self.assertEqual(self.task['steps'],1)
        self.q.stage(self.task)['expires_at']=time.time()-1
        with self.assertRaises(PermissionError):await self.file('job',job_id='j')
    async def test_background_deadline_during_chunk_stops_next_work(self):
        async def chunk(name,args,task,guard,**kw):
            self.q.stage(task)['expires_at']=time.time()-1
            guard()
            self.fail('expired task continued')
        self.c.transfers.handle.side_effect=chunk
        await self.file('start',operation='push',source='fixture',sha256='a'*64)
        await asyncio.gather(*list(self.c.transfer_jobs.workers))
        self.assertEqual(next(iter(self.c.transfer_jobs.jobs.values()))['status'],'interrupted')
        self.assertEqual(self.c.transfers.handle.await_count,1)
