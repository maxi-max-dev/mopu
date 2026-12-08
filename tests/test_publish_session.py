import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from mopu.publish_session import address, client, serve, ReviewSession
from mopu.multiscreen import MultiscreenJobs


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_can_start_from_album_and_finish_without_sending(self):
        review = dict(job_id='trial',version_id='v4',platform='xhs',account='editor',images=[])
        node = dict(node=4,visible=True,enabled=True,text='从相册选择')
        tree = dict(observation={'id':'fresh'},nodes=[node],display=45)
        call = AsyncMock(side_effect=[tree,{'dispatched':True}])
        with tempfile.TemporaryDirectory(dir='/tmp') as temp:
            state=Path(temp)
            running = asyncio.create_task(serve(state,review,call,timeout=5))
            for _ in range(200):
                if address(state,'trial').exists():break
                await asyncio.sleep(.005)
            self.assertEqual((await client(state,'list',{}))[0]['job_id'], 'trial')
            self.assertEqual((await client(state,'wait',{'job_id':'trial'}))['job_id'], 'trial')
            await client(state,'trial',{'operation':'observe'})
            response = await client(state,'trial',dict(operation='click',observation='old',node=4))
            self.assertIn('error',response)
            await client(state,'trial',dict(operation='click',observation='fresh',node=4))
            call.assert_awaited_with('step',action='click',node=4,observed_target=node)
            self.assertEqual(await client(state,'trial',dict(operation='checkpoint',note='已核私密栏，审核待查')), {'saved':True})
            await client(state,'trial',dict(operation='leave',reason='验收止于相册'))
            self.assertEqual((await running)['status'],'blocked')
            self.assertFalse(address(state,'trial').exists())
            for version,same_version in [(review['version_id'],True),('different',False)]:
                again = asyncio.create_task(serve(state,{**review,'version_id':version},call,timeout=5))
                info = await client(state,'wait',{'job_id':'trial'})
                self.assertEqual(info.get('editor_note',{}).get('text'), '已核私密栏，审核待查' if same_version else None)
                await client(state,'trial',dict(operation='leave',reason='done'))
                await again


    async def test_uncertain_send_cannot_be_repeated(self):
        n=dict(node=2,visible=True,enabled=True)
        call=AsyncMock(side_effect=[{'title_visible':True,'body_visible':True},TimeoutError()])
        review=dict(job_id='a',version_id='b',platform='douyin')
        session=ReviewSession(review,call)
        session.latest=dict(observation={'id':'o'},nodes=[n])
        msg=dict(operation='submit',observation='o',node=2)
        with self.assertRaises(TimeoutError):
            await session.command(msg)
        with self.assertRaisesRegex(ValueError,'已经发起'):
            await session.command(msg)
        self.assertEqual(call.await_count,2)

    def test_camera_once_requires_douyin_camera_and_android_button(self):
        from mopu.multiscreen_publish import camera_once_target
        pkg='com.android.permissioncontroller'
        dialog=[dict(package=pkg,visible=True,view=pkg+':id/permission_message',text='是否允许抖音打开摄像头？'),
                dict(package=pkg,visible=True,enabled=True,view=pkg+':id/permission_allow_one_time_button',text='仅限这一次')]
        self.assertIs(camera_once_target('douyin',dialog),dialog[1])
        self.assertIsNone(camera_once_target('xhs',dialog))
        dialog[0]['text']='是否允许抖音录音？'
        self.assertIsNone(camera_once_target('douyin',dialog))

    def test_retry_ticket_must_match_last_presend_stop(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from mopu.app import Console
        doc=dict(job_id='original',version_id='v4',platform='xhs',account='editor',images=[],expires_at=999)
        task=dict(id='first',status='blocked',guided_resume_at=123,steps=3,publish_review=doc.copy(),instruction='publish')
        q=Mock(data={'tasks':[task]})
        q.stage.return_value={'source':'review_publisher_proof','state':'active','expires_at':float('inf')}
        console=SimpleNamespace(state_dir=Path('/tmp'),agents={'worker':{'name':'worker'}})
        with patch('mopu.publish_session.approved_session',return_value={'resume_task':'first','resume_after':123}):
            task['stop_reason']='needs_review'
            with self.assertRaises(PermissionError):Console.publish_task(console,q,doc,'worker')
            task.pop('stop_reason')
            task['pending_delivery']='pending'
            with self.assertRaises(PermissionError):Console.publish_task(console,q,doc,'worker')
            task['pending_delivery']=None
            self.assertIs(Console.publish_task(console,q,doc,'worker'),task)
            with self.assertRaises(PermissionError):Console.publish_task(console,q,doc,'worker')

    def test_new_publish_task_starts_with_recorded_attempt_coverage(self):
        from mopu.tasks import Queue
        with tempfile.TemporaryDirectory() as d:
            q=Queue(Path(d)/'queue.json')
            task=q.add('手机渠道','已审版本','worker','手机执行器',authorized_new=True,display_only=True)
            self.assertEqual(task['deliveries'],[])
            self.assertEqual(q.delivery_summary(task)['coverage'],'recorded')

    def test_picker_requires_unique_thumbnail(self):
        from PIL import Image, ImageDraw
        from mopu.publish_gallery import identify_tile
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            card=Image.new('RGB',(96,96),'white')
            ImageDraw.Draw(card).rectangle((22,20,60,75),fill='navy')
            card.save(root/'card.png')
            grid=Image.new('RGB',(192,96),'red')
            grid.paste(card,(0,0))
            grid.save(root/'grid.png')
            tiles=[{'bounds':[0,0,96,96]},{'bounds':[96,0,192,96]}]
            self.assertEqual(identify_tile(root/'grid.png',root/'card.png',tiles),tiles[0])
            grid.paste(card,(96,0))
            grid.save(root/'grid.png')
            self.assertIsNone(identify_tile(root/'grid.png',root/'card.png',tiles))

    def test_routes_only_block_the_same_active_app(self):
        manager=MultiscreenJobs.__new__(MultiscreenJobs)
        manager.jobs={'recruit':{},'live':{'publish_routes':['xhs']},
                      'previous':{'publish_routes':['douyin'],'finished_at':'done'}}
        self.assertIsNone(manager.busy_publish_route(['douyin']))
        self.assertEqual(manager.busy_publish_route(['xhs']),'xhs')

    def test_distinct_apps_get_free_slots_and_conflicting_group_claims_nothing(self):
        from mopu.multiscreen_publish import DisplayCoordinator
        pool=DisplayCoordinator(None)
        a,b,c=({'id':v} for v in ('first','other','waiting'))
        self.assertTrue(pool.try_reserve(a,['example.reader','example.photos']))
        self.assertTrue(pool.try_reserve(b,['example.music']))
        self.assertFalse(pool.try_reserve(c,['example.reader','example.calendar']))
        self.assertNotIn('example.calendar',pool.reservations)
        pool.unreserve(a,['example.reader'])
        self.assertTrue(pool.try_reserve(c,['example.reader','example.calendar']))
        self.assertEqual(c['assignments']['example.reader'],1)
        self.assertEqual(pool.reservations['example.music'][0],'other')

    def test_preference_falls_back_to_another_free_slot(self):
        from mopu.multiscreen_publish import DisplayCoordinator
        pool=DisplayCoordinator(None)
        a={'id':'a','preferred_slots':[5]};b={'id':'b','preferred_slots':[5,4]}
        self.assertTrue(pool.try_reserve(a,['example.clock']))
        self.assertTrue(pool.try_reserve(b,['example.reader']))
        self.assertEqual((a['assignments']['example.clock'],b['assignments']['example.reader']),(5,4))
        self.assertEqual(pool.free_slots(),[1,2,3,6])

    async def test_primary_focus_gap_considers_only_display_zero(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from mopu.multiscreen_publish import DisplayCoordinator
        device=SimpleNamespace(config={'primary_display_bridge':'installed'},shell=AsyncMock(
            return_value='Display #9 (activities)\n  example.reader/.Main\nDisplay #0 (activities)\n  example.clock/.Clock'))
        pool=DisplayCoordinator(SimpleNamespace(device=device))
        with patch('mopu.primary_display.bridge',side_effect=RuntimeError('focus changed')):
            self.assertTrue(await pool.primary_uses(['example.clock']))
            self.assertFalse(await pool.primary_uses(['example.reader']))
            device.shell.return_value += '\n  mResumedActivity: ActivityRecord{abc u0 example.clock/.Clock}\n  Hist #1: example.mail/.Inbox'
            self.assertTrue(await pool.primary_uses(['example.clock']))
            self.assertFalse(await pool.primary_uses(['example.mail']))
