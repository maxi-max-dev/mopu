"""Phase A.1 paths use fake device and server I/O. No real handset or send."""
import asyncio
import json
import plistlib
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mopu.app import Console
from mopu.device import Device
from mopu.display_safety import current_user_trusted, wake_for_publish
from mopu.doctor import report
from mopu.multiscreen_publish import PublishBackend, PublishOps, PublishScreen, PrimaryFence, ROUTES, UnconfirmedAction, text_digest
from mopu.publish_policy import authorized_to_send
from mopu.publish_recipes import popup, recipe
from mopu.publish_worker import _drive, run_review
from mopu.runner_client import ping, request
from mopu.runtime import idle, probe_launch_agent
from mopu.tasks import atomic
from mopu.transport_guard import pending_send, recovery_allowed
from mopu.watchdog import connect_once, tick

XHS = ROUTES['xhs']['package']


def node(index, label='', **kw):
    return {'node':index, 'package':XHS, 'visible':True, 'enabled':True, 'clickable':True, 'text':label, **kw}


def frame(*nodes, snap='snap'):
    return {'nodes':list(nodes), 'snapshot':snap}


class BrokerPaths(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.c = Console({'serial':'fixture'}, self.state)
        self.c.device.connected = True
        self.task = {'id':'task'}
        self.grant = {'grant_key':'grant','display':4,'job_id':'job','task_id':'task','account':'示例账号',
                      'title':'测试标题','body':'测试正文','selected_materials':[{'name':'01.png'}], 'mode':'publish'}
        for field in ('title','body'):
            self.grant[field+'_sha256'] = text_digest(self.grant[field])
        self.job = {'id':'job','kind':'publish','task_id':'task','agent':'worker', 'publish_routes':['xhs'],
                    '_picked_media':['01.png'], '_profile_grant':'grant','_profile_account_id':'handle'}
        self.c.multiscreen_jobs.jobs['job'] = self.job
        self.c.multiscreen_jobs.grants = Mock(get=Mock(return_value=self.grant))
        self.c.multiscreen_jobs.guard = Mock()
        self.screen = SimpleNamespace(display=4, route='xhs', spec=ROUTES['xhs'], transport=Mock(),
                    ensure_live=AsyncMock(), check_primary_unchanged=AsyncMock(), dispatch=AsyncMock(), tree=AsyncMock(),
                    visible_text=AsyncMock(return_value=''))
        self.backend = self.job['_backend'] = PublishBackend(self.c,self.job,Mock())
        self.backend.routes['xhs'] = {'screen':self.screen}
        self.ops = PublishOps(self.c.multiscreen_jobs)

    async def call(self, op, **kwargs):
        return await getattr(self.ops, op)({'job_id':'job','platform':'xhs','grant_key':'grant',**kwargs},
                                           self.task,'worker','token')

    async def test_foreground_allow_switch_outside_launch_and_fence_picker_and_after_send(self):
        from display_activity_fixture import activities
        screen = PublishScreen(self.backend,'xhs',0)
        screen.display = 4
        self.c.device.shell = AsyncMock(return_value=activities())
        with patch('mopu.display_safety.foreground', AsyncMock(side_effect=['wechat','mail','com.android.photopicker'])):
            self.assertEqual(await screen.check_primary_unchanged(), 'wechat')
            self.assertEqual(await screen.check_primary_unchanged(), 'mail')
            self.job['_pending_send'] = {'key':'existing'}
            with self.assertRaises(PrimaryFence):
                await screen.check_primary_unchanged()
        self.assertTrue(self.job['_post_send_primary_fence'])
        self.assertNotIn('_primary_fence_failed', self.job)
        self.assertEqual(self.job['_pending_send']['key'], 'existing')

    def pending(self):
        self.job['_pending_send'] = {'key':'k','display':4,'grant_key':'grant'}
        self.task['pending_delivery'] = 'k'
        self.task['deliveries'] = [{'key':'k','outcome':'uncertain'}]
        self.c.queue.data['tasks'].append(self.task)

    async def test_verify_retries_navigation_from_page_and_returns_real_detail(self):
        self.pending()
        own = [node(2,'示例账号',view=XHS+':id/profile_new_page_avatar_card_nickname'),
               node(3,'小红书号：handle',view=XHS+':id/profile_new_page_avatar_card_redid'),node(4,'编辑资料')]
        url = 'https://www.xiaohongshu.com/explore/1234567890abcdef12345678'
        self.screen.tree.side_effect = [frame(node(1,'我'),snap='home')]*2 + [
            frame(*own,node(5,'作品管理'),snap='me'), frame(node(6,'作品管理'),node(7,'测试标题'),snap='list'),
            frame(node(8,'测试标题'),node(9,'示例账号'),node(10,'已公开'),node(11,url),snap='detail')]
        self.screen.dispatch.side_effect = [UnconfirmedAction('swallowed'), {}, {}, {}]
        self.screen.tree.side_effect = [*self.screen.tree.side_effect, frame(node(8,'测试标题'),node(9,'示例账号'),
                                                                               node(10,'已公开'),node(11,url))]
        async def visible(tree): return ' '.join(n['text'] for n in tree['nodes'])
        self.screen.visible_text = visible
        for _ in range(4):
            await self.call('verify_work')
        # The detail on the sending display is read twice and commits the real ledger,
        # even if a later primary fence prevents any further input.
        self.job['_post_send_primary_fence'] = True
        observed = await self.call('verify_work')
        self.assertEqual(observed['url'],url)
        self.assertEqual(self.task['deliveries'][0]['outcome'],'delivered')
        self.assertIsNone(self.task['pending_delivery'])
        self.assertEqual([c.kwargs['snapshot'] for c in self.screen.dispatch.await_args_list], ['home','home','me','list'])

    async def test_verify_popup_is_snapshot_bound_once_and_unknown_holds(self):
        self.pending()
        icon = node(9,'null',description='关闭',view=XHS+':id/icon')
        share = frame(node(2,'分享笔记',**{'class':'Dialog'}),node(5,'复制链接'),icon,snap='share')
        self.screen.tree.side_effect = [share, share, frame({'node':7,'visible':True,'package':'com.android.permissioncontroller'})]
        self.assertEqual((await self.call('verify_work'))['status'],'post_send_popup_dismissed')
        for _ in range(2):
            self.assertEqual((await self.call('verify_work'))['status'],'post_send_blocked_by_popup')
        self.screen.dispatch.assert_awaited_once_with('click',icon,snapshot='share')
        self.assertEqual(self.task['pending_delivery'],'k')

    def legacy_editor(self):
        return frame(node(1,'测试标题',editable=True,bounds=[0,100,300,130]),node(2,'测试正文',editable=True,bounds=[0,130,300,160]),
                     node(3,'发布笔记'),node(4,bounds=[0,0,300,90],**{'class':'androidx.RecyclerView'}),
                     node(5,description='图片1/1',bounds=[0,10,50,60],**{'class':'android.widget.ImageView'}))

    async def test_preview_pairs_exact_version_only_after_control_checks_and_zero_send(self):
        self.job['_app_versions'] = {'xhs':'9.8.7'}
        self.job['_recipes'] = {'xhs':recipe('xhs')}
        self.backend.read_app_version = AsyncMock(return_value='9.8.7')
        editor = self.legacy_editor()
        # A real (non-preview) publish on an unpaired version must never pair itself.
        self.job['_approved_review'] = {'intent':'publish'}
        self.screen.tree.side_effect = [editor]
        self.assertNotIn('version_paired', await self.call('compose'))
        self.assertIsNone(recipe('xhs','9.8.7',self.state/'recipes')['app_version'])
        self.job['_approved_review'] = {'intent':'preview'}
        self.screen.tree.side_effect = [frame(*editor['nodes'][:-1]), editor]
        self.assertFalse((await self.call('compose'))['preview_verified'])
        self.assertIsNone(recipe('xhs','9.8.7',self.state/'recipes')['app_version'])
        self.assertEqual((await self.call('compose'))['version_paired'],'9.8.7')
        self.assertEqual(recipe('xhs','9.8.7',self.state/'recipes')['app_version'],'9.8.7')
        self.assertIsNone(recipe('xhs','9.8.8',self.state/'recipes')['app_version'])
        self.assertEqual(self.task['version_preview_receipt']['visible_photos'],1)
        self.screen.dispatch.assert_not_awaited()
        self.assertFalse(self.task.get('deliveries'))

    async def test_cleanup_only_own_unsaved_preview_and_requires_clean_home(self):
        self.job['_app_versions'] = {'xhs':'9.8.7'}
        editor = self.legacy_editor()
        marker = self.state/'last-preview-xhs.json'
        self.assertEqual((await self.backend.clean_previous_preview(self.screen,editor))[1], 'previous_editor_cleanup_unconfirmed')
        atomic(marker,{'app_version':'9.8.7','title_sha256':text_digest('测试标题'),'body_sha256':text_digest('测试正文')})
        discard = node(8,'不保存')
        self.screen.tree.side_effect = [frame(node(7,'是否保存草稿'),discard,snap='leave'),frame(node(9,'我',view=XHS+':id/index_me'),snap='home')]
        with patch('mopu.multiscreen_touch.dispatch',AsyncMock()) as back:
            _, error = await self.backend.clean_previous_preview(self.screen,editor)
            self.assertIsNone(error)
            back.assert_awaited_once_with(self.c.multiscreen_jobs,self.job,self.screen.transport,'back')
        self.screen.dispatch.assert_awaited_once_with('click',discard,snapshot='leave')
        self.assertEqual(json.loads(marker.read_text()),{})

    async def test_locked_publish_notifies_without_wake_or_bridge_start(self):
        self.c.device.config['primary_display_bridge'] = True
        self.c.device.shell = AsyncMock(side_effect=['mWakefulness=Asleep','mKeyguardShowing=true'])
        self.c.activity.send = AsyncMock(return_value={'status':'sent'})
        with patch('mopu.primary_display.ensure_bridge',AsyncMock()) as bridge:
            with self.assertRaisesRegex(PermissionError,'phone_locked'):
                await self.backend.enter()
            bridge.assert_not_awaited()
        self.c.activity.send.assert_awaited_once()
        self.assertNotIn(('input','keyevent','KEYCODE_WAKEUP'),[c.args for c in self.c.device.shell.await_args_list])


class WorkerPaths(unittest.IsolatedAsyncioTestCase):
    async def test_popup_chain_closes_different_known_kinds_once(self):
        location = node(1,'null',description='取消',view=XHS+':id/text_refuse')
        no = node(3,'暂不')
        self.assertEqual(popup([location],'xhs'),('xhs_photo_location',location))
        observe = iter([frame(location),frame(node(2,'开启消息通知',**{'class':'Dialog'}),no),frame()])
        clicked = []
        async def call(op,**payload):
            if op == 'observe': return next(observe)
            if op == 'step': clicked.append(payload['node']);return {'dispatched':True}
            self.fail(op)
        result = await _drive(None,'worker','job','xhs',{'grant_key':'g'},{'images':[]},call)
        self.assertEqual(clicked,[1,3])
        self.assertEqual(result['reason'],'profile_tab_missing')

    def test_douyin_update_sheet_taps_only_later(self):
        dy = 'com.ss.android.ugc.aweme'
        later = node(3,'以后再说',package=dy)
        sheet = [node(1,'检测到更新',package=dy,clickable=False), node(2,'立即升级',package=dy), later]
        self.assertEqual(popup(sheet,'douyin'),('app_update',later))
        # Without a unique decline the sheet is held, never upgraded.
        self.assertEqual(popup(sheet[:2],'douyin'),('unknown',None))
        self.assertEqual(popup(sheet+[node(4,'以后再说',package=dy)],'douyin'),('unknown',None))

    async def test_send_attempted_comes_from_ledger_without_guessing_lost_rpc(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            async def lost(*args,progress,**kwargs):
                progress.update(task_id='task',submit_rpc=True)
                raise TimeoutError('lost reply')
            with patch('mopu.publish_worker._run_review',side_effect=lost):
                atomic(state/'queue.json',{'tasks':[{'id':'task','deliveries':[]}]})
                self.assertIsNone((await run_review(state,{}))['send_attempted'])
                atomic(state/'queue.json',{'tasks':[{'id':'task','deliveries':[{'outcome':'uncertain'}]}]})
                self.assertIs((await run_review(state,{}))['send_attempted'],True)
            async def rejected(*args,progress,**kwargs):
                progress.update(task_id='task',submit_rpc=True,submit_rejected=True)
                return {'status':'failed','reason':'blocked pre-dispatch'}
            atomic(state/'queue.json',{'tasks':[{'id':'task','deliveries':[]}]})
            with patch('mopu.publish_worker._run_review',side_effect=rejected):
                self.assertIs((await run_review(state,{}))['send_attempted'],False)

    async def test_failed_probe_sends_version_and_selector_without_edit_text(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            output = {'status':'failed', 'app_version':'9.8.7', 'reason':'control_not_found',
                      'visible_nodes':[{'view':'fixture:id/replaced','text':'PRIVATE'}]}
            with patch('mopu.publish_worker._run_review',AsyncMock(return_value=output)), \
                    patch('mopu.activity.send_notification',AsyncMock(return_value={'status':'sent'})) as alert:
                self.assertEqual((await run_review(state,{'platform':'xhs'},probe=True))['notification'],'sent')
                body = alert.await_args.args[-1]
                self.assertIn('9.8.7',body)
                self.assertIn('fixture:id/replaced',body)
                self.assertNotIn('PRIVATE',body)


    async def test_worker_reports_cleanup_before_close_without_overwriting_preview(self):
        import hashlib
        from mopu.publish_worker import run_review

        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            image = state / 'test.png'
            image.write_bytes(b'fixture')
            digest = hashlib.sha256(image.read_bytes()).hexdigest()
            for platform in ('xhs', 'douyin'):
                for cleanup_result in ({'cleaned':True, 'reason':None},
                                       {'cleaned':False, 'reason':'previous_editor_cleanup_unconfirmed',
                                        'visible_nodes':[{'view':'fixture:id/dialog', 'text':'PRIVATE'}]},
                                       TimeoutError('lost reply')):
                    with self.subTest(platform=platform, cleanup=cleanup_result):
                        document = dict(proof={}, job_id='paper', version_id='v1', platform=platform,
                                        account='account', title='title', body='body',
                                        images=[{'path':str(image), 'sha256':digest}])
                        proof = {**document, 'images':[{'name':image.name, 'sha256':digest}],
                                 'intent':'preview', 'expires_at':time.time()+60}
                        ops = []
                        async def call_tool(state, agent, name, tool, payload):
                            op = payload['operation']
                            ops.append(op)
                            if op == 'cleanup_preview':
                                self.assertEqual((payload['job_id'], payload['platform'], payload['grant_key']),
                                                 ('j', platform, 'g'))
                                if isinstance(cleanup_result, Exception):
                                    raise cleanup_result
                                return cleanup_result
                            return {'start':{'job':{'id':'j'}}, 'status':{'job':{'phase':'ready'}},
                                    'grant':{'grant_key':'g'}, 'open':{'app_version':'9.8.7'},
                                    'close':{'status':'finished'}}[op]

                        with patch('mopu.publish_worker._payload_document', return_value=proof), \
                                patch('mopu.publish_worker._drive', AsyncMock(return_value={'status':'preview'})), \
                                patch('mopu.publish_worker.call_tool', side_effect=call_tool), \
                                patch('mopu.activity.send_notification', AsyncMock(return_value={'status':'sent'})) as alert:
                            result = await run_review(state, document, probe=platform == 'douyin')
                            self.assertEqual(ops, ['start','status','grant','open','cleanup_preview','close'])
                            self.assertEqual(result['status'], 'preview')
                            self.assertIs(result['send_attempted'], False)
                            if isinstance(cleanup_result, Exception):
                                self.assertEqual(result['preview_cleanup']['reason'], 'preview_cleanup_readback_failed')
                            else:
                                self.assertEqual(result['preview_cleanup'], cleanup_result)
                            if result['preview_cleanup']['cleaned']:
                                alert.assert_not_awaited()
                            else:
                                alert.assert_awaited_once()
                                self.assertIn('预览已通过', alert.await_args.args[2])
                                self.assertNotIn('PRIVATE', alert.await_args.args[3])
                                self.assertEqual(result['notification'], 'sent')


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_usb_requires_two_failures_and_never_cuts_active_or_pending_work(self):
        with tempfile.TemporaryDirectory() as root:
            c = Console({'serial':'fixture'},root)
            c.wanted = c.device.connected = c.device.background_mode = True
            c.device.adb = AsyncMock(side_effect=[RuntimeError('timeout'), 'offline'])
            c.device.close = AsyncMock()
            c.disconnected = Mock(wraps=c.disconnected)
            active = asyncio.create_task(asyncio.Event().wait())
            c.multiscreen_jobs.workers.add(active)
            try:
                await tick(c)
                c.device.adb.assert_not_awaited()
            finally:
                active.cancel()
                await asyncio.gather(active,return_exceptions=True)
            task = {'deliveries':[{'outcome':'uncertain'}]}
            c.queue.data['tasks'].append(task)
            self.assertTrue(pending_send([task]))
            self.assertFalse(pending_send([{'deliveries':[{'outcome':'uncertain','skip_receipt':{'verified_by_human':True}}]}]))
            self.assertFalse(pending_send([{'deliveries':[{'outcome':'uncertain','deferred_at':1763000000}]}]))
            self.assertTrue(pending_send([{'deliveries':[{'outcome':'uncertain'}]}]))
            c.next_usb_check = 0
            await tick(c)
            c.device.adb.assert_not_awaited()
            c.queue.data['tasks'].clear()
            c.next_usb_check = 0
            await tick(c)
            c.device.close.assert_not_awaited()
            c.next_usb_check = 0
            await tick(c)
            c.disconnected.assert_called_once_with(allow_resume=False)
            c.device.close.assert_awaited_once()
            self.assertIsNone(c.grace)

    async def test_default_background_and_no_auto_handback_during_work(self):
        with tempfile.TemporaryDirectory() as root, patch.dict('os.environ',{'MOPU_BACKGROUND_ONLY':'0'}):
            c = Console({'serial':'fixture'},root)
            self.assertTrue(c.device.prefer_background)
            c.device.prefer_background = False
            c.wanted = True
            c.device.close = AsyncMock()
            c.device.connect = AsyncMock()
            c.resume_after_reconnect = AsyncMock()
            active = asyncio.create_task(asyncio.Event().wait())
            c.multiscreen_jobs.workers.add(active)
            try: self.assertFalse(await connect_once(c))
            finally:
                active.cancel()
                await asyncio.gather(active,return_exceptions=True)
            c.resume_after_reconnect.assert_not_awaited()
            self.assertTrue(await connect_once(c))
            self.assertTrue(c.device.prefer_background)

    async def test_transport_preflight_does_not_enter_dispatch_callback(self):
        with tempfile.TemporaryDirectory() as root:
            dev = Device({'serial':'fixture','adb':'fixture'},Path(root))
            action = Mock()
            dev.check_transport = Mock(side_effect=[None,RuntimeError('latch after waiting')])
            with patch('mopu.device.asyncio.create_subprocess_exec',AsyncMock()) as process:
                with self.assertRaisesRegex(RuntimeError,'latch'):
                    await dev.adb('shell','fixture',before_dispatch=action)
            process.assert_not_awaited()
            action.assert_not_called()

    async def test_wake_trusted_current_user_once_and_read_back(self):
        trust = 'User "Owner" (id=0, flags=0x1) (current):\n trusted=true, trustManaged=true'
        self.assertTrue(current_user_trusted(trust))
        self.assertFalse(current_user_trusted(trust.replace('(current)','')))
        d = SimpleNamespace(shell=AsyncMock(side_effect=['mWakefulness=Asleep','mKeyguardShowing=false',trust,
            'mWakefulness=Asleep','mKeyguardShowing=false','','mWakefulness=Awake','mKeyguardShowing=false']))
        self.assertIsNone(await wake_for_publish(d,Mock()))
        self.assertEqual([c.args for c in d.shell.await_args_list].count(('input','keyevent','KEYCODE_WAKEUP')),1)

    async def test_refused_and_empty_sockets_have_recovery_hint_and_doctor_sends_ping(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            class Conn:
                def __enter__(self): return self
                def __exit__(self,*_): pass
                def settimeout(self,t): pass
                def connect(self,p): self.path=p
                def sendall(self,b): self.data=b
                def makefile(self,*_):
                    import io
                    return io.BytesIO(b'{"status":"pong"}\n')
            conn = Conn()
            with patch('mopu.runner_client.socket_path',return_value=state/'runner.sock'), \
                    patch('mopu.runner_client.socket.socket',return_value=conn):
                self.assertEqual(report(state,broker=lambda _: {})['rows']['审稿执行器'],'已响应 ping')
                self.assertEqual(conn.data,b'{"operation":"ping"}\n')
                self.assertTrue(ping(state))
            with patch('mopu.runner_client.socket_path',return_value=state/'runner.sock'), \
                    patch('mopu.runner_client.asyncio.open_unix_connection',AsyncMock(side_effect=ConnectionRefusedError)):
                with self.assertRaisesRegex(RuntimeError,'mopu doctor'):
                    await request(state,{})
            writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
            reader = Mock(readline=AsyncMock(return_value=b''))
            with patch('mopu.runner_client.socket_path',return_value=state/'runner.sock'), \
                    patch('mopu.runner_client.asyncio.open_unix_connection',AsyncMock(return_value=(reader,writer))):
                with self.assertRaisesRegex(RuntimeError,'未返回结果.*mopu doctor'):
                    await request(state,{})

    def test_recovery_window_cap_configless_idle_runner_lock_and_probe_plist(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            now = time.time()
            atomic(state/'transport-fault.json',{'at':'new','reason':'adb_timeout'})
            atomic(state/'transport-recovery.json',{'fault_at':'old','attempted_at':now-90,
                                                     'attempts':[now-170,now-120,now-90]})
            self.assertFalse(recovery_allowed(state,[]))
            with idle(state): pass
            p = plistlib.loads(probe_launch_agent(state))
            self.assertEqual(p['StartCalendarInterval'],{'Hour':9,'Minute':0})
            self.assertEqual(p['ProgramArguments'][-2:], ['run','probe'])
            db = sqlite3.connect(state/'mobile-runner.runtime.sqlite',timeout=0)
            try:
                db.execute('BEGIN EXCLUSIVE')
                with self.assertRaisesRegex(RuntimeError,'mobile-runner'):
                    with idle(state): self.fail('switched under runner')
            finally: db.close()

    def test_preview_policy_refuses_even_pinned_legacy_and_logs_legacy(self):
        with tempfile.TemporaryDirectory() as root:
            state=Path(root)
            atomic(state/'review-publisher.enabled',{'authorized_jobs':{'xhs':'fixture'}})
            self.assertFalse(authorized_to_send(state,{},'xhs',{'job_id':'fixture','intent':'preview'},None))
            with self.assertLogs('mopu.publish_policy',level='WARNING') as logs:
                self.assertTrue(authorized_to_send(state,{},'xhs',{'job_id':'fixture'},None))
            self.assertIn('DEPRECATED',logs.output[0])


class ForegroundFocusFallback(unittest.IsolatedAsyncioTestCase):
    async def test_display_zero_focus_null_uses_its_focused_app(self):
        from display_activity_fixture import activities, window_focus
        from mopu.display_safety import foreground
        app = 'com.ss.android.ugc.aweme'
        device = SimpleNamespace(shell=AsyncMock(side_effect=[window_focus(app, fallback=True), activities(app)]))
        self.assertEqual(await foreground(device), app)
