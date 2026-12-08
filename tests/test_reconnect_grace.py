import json
import time
import unittest
from unittest.mock import AsyncMock, patch
from mopu.app import RECONNECT_GRACE
import test_whole_task

Base = test_whole_task.WholeTaskTests


class ReconnectGraceTests(unittest.IsolatedAsyncioTestCase):
    """A USB drop during a whole-task grant resumes the same task; anything else keeps the old rule."""
    # Reuse the whole-task harness without re-running its tests here.
    asyncTearDown=Base.asyncTearDown;call=Base.call;args=Base.args;start=Base.start
    source=Base.source;checks=Base.checks;send=Base.send
    async def asyncSetUp(self):
        await test_whole_task.WholeTaskTests.asyncSetUp(self)
        async def connect():self.c.device.connected=True
        self.c.device.connect=AsyncMock(side_effect=connect);self.c.device.close=AsyncMock()
    def drop(self):
        self.c.device.connected=False;self.c.disconnected()
    async def wait(self):
        with patch('mopu.app.asyncio.sleep',new_callable=AsyncMock):return await self.call('wait')
    async def recover(self):
        async with self.c.op:
            await self.c.device.connect();return await self.c.resume_after_reconnect()

    async def test_drop_keeps_grant_and_tells_agent_to_keep_waiting(self):
        await self.start();self.drop()
        stage=self.q.stage(self.task)
        self.assertEqual(stage['state'],'active');self.assertFalse(self.q.needs_review(self.task))
        self.assertEqual(self.task['status'],'paused');self.assertIsNone(self.q.lease)
        result=await self.wait()
        self.assertTrue(result['waiting']);self.assertEqual(result['reason']['code'],'reconnecting')
        self.assertEqual(result['retry_after'],30);self.assertGreater(result['grace_seconds'],RECONNECT_GRACE-5)
        self.assertEqual(self.c.snapshot()['recovery']['grace_task'],self.task['id'])

    async def test_auto_recovery_hands_back_same_task_and_forces_fresh_observation(self):
        await self.start();self.c.device.observed_at=time.monotonic();self.drop()
        self.assertTrue(await self.recover())
        self.assertEqual(self.q.owner,'agent');self.assertEqual(self.c.device.observed_at,0);self.assertIsNone(self.c.grace)
        claim=await self.wait()
        self.assertEqual(claim['task']['id'],self.task['id']);self.lease=claim['lease']
        self.assertEqual(len(self.task['reviews']),1)
        await self.call('heartbeat')

    async def test_console_connect_within_grace_hands_back_to_agent(self):
        await self.start();self.drop()
        await self.c.control({'action':'connect'})
        self.assertEqual(self.q.owner,'agent');self.assertEqual(self.q.stage(self.task)['state'],'active')
        self.assertIn('交回原助手',self.q.data['events'][-1]['message'])

    async def test_pending_delivery_survives_and_must_be_confirmed_first(self):
        await self.start();obs=await self.send('synthetic-0');self.drop()
        self.assertTrue(await self.recover());self.lease=(await self.wait())['lease']
        self.assertEqual(self.task['pending_delivery']['key'] if isinstance(self.task['pending_delivery'],dict) else self.task['pending_delivery'],'synthetic-0')
        with self.assertRaises(Exception):await self.send('synthetic-1')
        with self.assertRaises(ValueError):  # A pre-drop observation no longer counts.
            await self.call('delivery_confirm',key='synthetic-0',outcome='delivered',checks=self.checks(obs))
        await self.call('call',name='mobile_list_elements_on_screen')
        await self.call('delivery_confirm',key='synthetic-0',outcome='delivered',checks=self.checks(self.source()))
        self.assertEqual(self.q.review_summary(self.task)['verified_deliveries'],1)

    async def test_grace_expiry_stops_grant(self):
        await self.start();self.drop()
        self.c.grace['until']=time.monotonic()-1
        self.assertIsNone(self.c.grace_task())
        self.assertTrue(self.q.needs_review(self.task));self.assertEqual(self.task['status'],'blocked')
        self.assertFalse(await self.recover())
        await self.c.control({'action':'connect'});self.assertEqual(self.q.owner,'human')

    async def test_human_takeover_during_grace_keeps_old_rule(self):
        await self.start();self.drop()
        await self.c.transition_to('human','user takeover')
        self.assertIsNone(self.c.grace);self.assertTrue(self.q.needs_review(self.task))
        await self.c.control({'action':'connect'});self.assertEqual(self.q.owner,'human')

    async def test_user_hold_during_grace_is_not_resumed(self):
        await self.start();self.drop()
        self.task['user_held']=True
        self.assertFalse(await self.recover());self.assertIsNone(self.c.grace)

    async def test_drop_while_human_controls_gets_no_grace(self):
        await self.start();await self.c.transition_to('human','user takeover');self.drop()
        self.assertIsNone(self.c.grace)
        await self.c.control({'action':'connect'});self.assertEqual(self.q.owner,'human')

    async def test_server_restart_still_revokes(self):
        from mopu.tasks import Queue
        await self.start();self.drop()
        restarted=Queue(self.q.path)
        self.assertTrue(restarted.needs_review(restarted.get(self.task['id'])))

    async def test_reconnect_has_three_attempt_cap_even_with_grace(self):
        await self.start();self.drop()
        self.c.retries=1;self.c.reconnect_failed()
        self.assertIsNotNone(self.c.retry_at)
        self.c.retries=3;self.c.reconnect_failed()
        self.assertIsNone(self.c.retry_at);self.assertFalse(self.c.wanted)
        self.assertIsNone(self.c.grace);self.assertTrue(self.q.needs_review(self.task))

    async def test_transport_latch_stops_reconnect_immediately(self):
        await self.start();self.drop()
        self.c.device.fault_transport('test_timeout',123)
        self.c.retries=1;self.c.reconnect_failed()
        self.assertIsNone(self.c.retry_at);self.assertFalse(self.c.wanted)
        self.assertIsNone(self.c.grace)

    async def test_new_task_during_grace_is_refused(self):
        await self.start();self.drop()
        with self.assertRaises(PermissionError):
            await self.call('start',**dict(self.args(),authorization_id='synthetic-grant-002',title='Another run'))
        with self.assertRaises(PermissionError):  # Same task already holds a live grant.
            await self.call('start',**dict(self.args(),authorization_id='synthetic-grant-003',task_id=self.task['id']))
        self.assertEqual(len(self.q.data['tasks']),1);self.assertEqual(self.c.grace['task'],self.task['id'])


del Base  # Keep the borrowed harness from being collected twice.
if __name__=='__main__':unittest.main()
