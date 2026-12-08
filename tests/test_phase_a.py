import asyncio
import json
import os
import plistlib
import tempfile
import time
import unittest

PUBLISH_CONFIG = {'publish_account_label': '示例账号'}
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mopu import __version__
from mopu.app import Console, publisher_health
from mopu.display_safety import check_ready, geometry
from mopu.douyin_preview import check_preview
from mopu.multiscreen_publish import PublishScreen, PublishOps, ROUTES
from mopu.primary_display import element_lines
from mopu.publish_gallery import douyin_album_next
from mopu.publish_proof import load_key, sign, verify_proof
from mopu.publish_recipes import douyin_submit, popup, recipe, recipe_scope, control, version_name
from mopu.publish_session import StepSession
from mopu.publish_worker import _drive
from mopu.runtime import launch_agent, switch
from mopu.tasks import atomic
from mopu.transport_guard import recovery_allowed
from mopu.watchdog import tick, recover_once

HERE = Path(__file__).parent / 'fixtures'


def fixture(name):
    return json.loads((HERE / name).read_text())['nodes']


class RecipePhaseA(unittest.TestCase):
    def test_version_is_single_source_and_exact_recipe_has_no_fuzzy_match(self):
        self.assertEqual(__version__, '0.20.1')
        self.assertEqual(version_name('  versionName=9.99.1\n'), '9.99.1')
        self.assertRaises(RuntimeError, version_name, 'versionName=1\nversionName=2')
        with tempfile.TemporaryDirectory() as root:
            p = Path(root)/'xhs'
            p.mkdir()
            versioned = recipe('xhs')
            versioned.update(app_version='9.99.1')
            versioned['controls']['index_me'] = 'com.xingin.xhs:id/example_me'
            atomic(p/'9.99.1.json', versioned)
            plan = recipe('xhs','9.99.1',Path(root))
            self.assertIsNone(recipe('xhs','9.99.2',Path(root))['app_version'])
            with recipe_scope(plan):
                self.assertTrue(control('xhs','index_me').endswith('/example_me'))
                self.assertTrue(control('douyin','sure_view').endswith('/sure_view'))
            self.assertTrue(control('xhs','index_me').endswith('/index_me'))
            versioned['readback']['frames'] = 50
            atomic(p/'9.99.1.json',versioned)
            self.assertRaises(ValueError, recipe,'xhs','9.99.1',Path(root))

    def test_historical_douyin_tree_has_duplicate_submit_labels_but_one_real_control(self):
        rows = fixture('douyin-publish-device-a-1202.json')
        self.assertEqual(douyin_submit(rows)['view'],control('douyin','publish_container'))
        result = check_preview([{'type':'text','text':element_lines(rows)}],
                               {'title':'合成标题','body':'合成正文','images':[{}]*6})
        self.assertEqual(result['status'], 'preview', result)
        self.assertEqual(result['visible_photos'],6)
        self.assertIsNone(douyin_submit([*rows,douyin_submit(rows)]))
        album = fixture('douyin-album-device-a-1202.json')
        self.assertIsNotNone(douyin_album_next(album,'所有照片',4))
        self.assertIsNone(douyin_album_next(album,'另一批',4))

    def test_popup_only_known_refusal_and_never_permission_grant(self):
        own = dict(package='com.xingin.xhs',visible=True,enabled=True,clickable=True)
        decline = dict(own,view='com.xingin.xhs:id/text_refuse',text='取消')
        self.assertEqual(popup([decline],'xhs'),('xhs_photo_location', decline))
        self.assertEqual(popup([decline,decline],'xhs'),('unknown',None))
        self.assertEqual(popup([dict(own,text='同意')],'xhs'),('unknown',None))
        android = dict(own,package='com.android.permissioncontroller',text='不允许')
        self.assertEqual(popup([android],'xhs'),('unknown',None))
        self.assertEqual(popup([dict(own,text='取消', **{'class':'android.app.Dialog'})],'xhs'),('unknown',None))

    def test_web_preview_signed_both_platforms_and_deadline_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            c = Console({'serial':'test'}, root)
            c.agents['worker'] = {'name':'worker'}
            load_key(root, True)
            for platform in ('xhs','douyin'):
                proof = dict(job_id='preview-'+platform, version_id='v1', platform=platform, account='示例账号',
                             title='标题',body='正文',images=[{'name':'01.png','sha256':'a'*64}],
                             intent='preview',review_document_id='draft-one',review_account_id='fixture',
                             expires_at=time.time()+100)
                verified,_ = verify_proof(root,sign(root,proof), config=PUBLISH_CONFIG)
                self.assertEqual(verified['intent'],'preview')
                task = c.publish_task(c.queue,verified,'worker')
                self.assertEqual(task['task_limits']['delivery_ceiling'],0)
                proof['expires_at'] = time.time()+901
                with self.assertRaisesRegex(ValueError,'15分钟'):
                    verify_proof(root,sign(root,proof), config=PUBLISH_CONFIG)


class ExecutorPhaseA(unittest.IsolatedAsyncioTestCase):
    async def test_failed_readbacks_resample_only_before_any_send(self):
        plan = {'steps':[{'key':'preview_check','kind':'check'},{'key':'publish','kind':'submit'}],
                'readback':{'frames':3,'settle_ms':100,'outer_scrolls':0,'end_scrolls':0}}
        for mode in ('publish','draft'):
            rpc = AsyncMock(return_value={'preview_verified':False})
            with patch('mopu.publish_recipes.recipe',return_value=plan):
                result = await _drive(None,'agent','job','douyin',{'grant_key':'g'},{'images':[{}]},rpc,mode=mode)
            self.assertEqual((result['status'],result['step']),('blocked','preview_check'))
            self.assertEqual([x.args for x in rpc.await_args_list],[('compose',)]*3)

    async def test_assistant_only_selects_fresh_step_not_other_actions(self):
        node = dict(node=5,package=ROUTES['xhs']['package'],view='com.xingin.xhs:id/title',
                    visible=True,enabled=True,clickable=True,editable=True)
        call = AsyncMock(return_value={'nodes':[node],'observation':{'id':'obs'},'display':5})
        session = StepSession({'platform':'xhs','job_id':'draft','account':'示例账号','images':[]},call,'title')
        self.assertEqual((await session.command({'operation':'observe'}))['failed_step'],'title')
        for message in ({'operation':'submit'}, {'operation':'select','observation':'old','node':5}):
            with self.assertRaises((ValueError,PermissionError)):
                await session.command(message)
        self.assertEqual((await session.command({'operation':'select','observation':'obs','node':5}))['status'],'step_selected')
        self.assertEqual(session.result['target'],node)
        call.assert_awaited_once_with('observe')

    async def test_leave_revokes_stage_before_worker_finishes(self):
        stage = {'state':'active'}
        task = {'id':'task'}
        revoke = Mock()
        worker = asyncio.create_task(asyncio.sleep(50))
        job = {'id':'job','status':'running','_worker':worker}
        queue = SimpleNamespace(stage=lambda _:stage,
                                stop_for_review=lambda _,__:stage.update(state='closed'),save=Mock())
        manager = SimpleNamespace(c=SimpleNamespace(queue=queue), public=lambda j:j,
                                  guard=Mock(),grants=SimpleNamespace(revoke_for_job=revoke))
        ops = PublishOps(manager)
        ops.job = Mock(return_value=job)
        await ops.close({'job_id':'job'},task,'agent','token')
        self.assertTrue(worker.cancelled())
        self.assertEqual(stage['state'],'closed')
        revoke.assert_called_once()

    async def test_display_geometry_and_keyguard_fail_closed(self):
        shell = AsyncMock(side_effect=['Physical size: 1080x2400\nOverride size: 900x2000',
                                       'Physical density: 400\nOverride density: 360'])
        self.assertEqual(await geometry(shell),('900x2000','360'))
        self.assertEqual(check_ready('mWakefulness=Awake','mKeyguardShowing=true'),(True,True))
        self.assertEqual(check_ready('mWakefulness=Awake','  showing=false'),(True,False))
        self.assertEqual(check_ready('', ''),(None,None))

    async def test_primary_foreground_change_holds_entire_job(self):
        from display_activity_fixture import activities, window_focus
        device = SimpleNamespace(shell=AsyncMock(side_effect=[activities('other'), window_focus('other')]*2))
        backend = SimpleNamespace(c=SimpleNamespace(device=device),job={})
        screen = PublishScreen(backend,'xhs',0)
        screen.display = 5
        self.assertEqual(await screen.check_primary_unchanged(), 'other')
        with self.assertRaisesRegex(PermissionError,'主屏前台'):
            await screen.check_primary_unchanged('launcher')
        self.assertEqual(backend.job['_held'],{5})
        self.assertTrue(backend.job['_primary_fence_failed'])

    async def test_health_admits_unpaired_versions_for_zero_send_pairing(self):
        with tempfile.TemporaryDirectory() as root:
            console = Console({'serial':'test','review_publisher':{'account_ids':{'xhs':'ok'}}},root)
            console.device.connected = True
            console.device.shell = AsyncMock(side_effect=['mWakefulness=Awake','mKeyguardShowing=false',
                'Display: mDisplayId=0\n mCurrentFocus=Window{0 u0 launcher/.Home}', '  versionName=9.99.1']*2)
            for preview,ready in [('0',True),('1',True)]:
                request = SimpleNamespace(app={'console':console},query={'platform':'xhs','preview':preview})
                self.assertEqual(json.loads((await publisher_health(request)).text)['ready'],ready)


class LifecyclePhaseA(unittest.IsolatedAsyncioTestCase):
    async def test_idle_start_uses_backoff_not_takeover(self):
        with tempfile.TemporaryDirectory() as root:
            console = Console({'serial':'test'},root)
            console.wanted = True
            console.retry_at = time.monotonic()-1
            console.device.close = AsyncMock()
            console.device.connect = AsyncMock(side_effect=RuntimeError('USB missing'))
            owner = console.queue.owner
            await tick(console)
            self.assertEqual(console.retries,1)
            self.assertGreater(console.retry_at,time.monotonic())
            await tick(console)
            console.device.connect.assert_awaited_once()
            self.assertEqual(console.queue.owner,owner)

    async def test_recovery_once_and_never_while_send_pending(self):
        with tempfile.TemporaryDirectory() as root:
            console = Console({'serial':'test'},root)
            console.wanted = True
            console.device.close = AsyncMock()
            console.device.connect = AsyncMock()
            marker = Path(root)/'transport-fault.json'
            fault={'at':'2026-12-03T00:00:00Z','reason':'adb_cleanup_stuck','pid':None}
            atomic(marker, fault)
            self.assertFalse(recovery_allowed(root,[{'pending_delivery':'key'}]))
            self.assertTrue(await recover_once(console))
            self.assertFalse(marker.exists())
            self.assertFalse(console.queue.intake_open)
            atomic(marker,fault)
            self.assertFalse(await recover_once(console))
            console.device.connect.assert_awaited_once()

    def test_launchd_is_generated_and_version_switch_requires_idle(self):
        with tempfile.TemporaryDirectory() as root:
            state=Path(root)
            atomic(state/'config.json',{})
            plist=plistlib.loads(launch_agent(state))
            self.assertIn(str(state/'current/bin/python'),plist['ProgramArguments'])
            self.assertEqual(plist['EnvironmentVariables']['MOPU_BACKGROUND_ONLY'],'1')
            atomic(state/'queue.json',{'tasks':[{'pending_delivery':'hold'}]})
            with self.assertRaisesRegex(RuntimeError,'待核发送'):
                switch(state,'0.20.0')
            atomic(state/'queue.json',{'tasks':[]})
            with patch('mopu.runtime.release_check'):
                switch(state,'0.20.0')
                switch(state,'0.20.1')
                self.assertEqual(os.readlink(state/'current'),'releases/0.20.1')
                self.assertEqual(switch(state,rollback=True)['active'],'0.20.0')
                self.assertEqual(os.readlink(state/'current'),'releases/0.20.0')
