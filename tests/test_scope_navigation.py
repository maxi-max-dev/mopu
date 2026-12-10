import asyncio
import base64
import copy
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from mopu.app import Console
from mopu.client import call_tool
from mopu.mcp import Client, stdio
from mopu.app_activity import read_foreground
from mopu.primary_display import bridge as display_bridge
from mopu.scope import TAP, TREE, SHOT, STUCK_FUSE, SECURE_LOCK
from mopu.tasks import Queue
from test_control import CONFIG

APP = 'com.vendor.reader'
OTHER = 'com.vendor.other'


def node(text, **options):
    return dict({'node':0, 'parent':-1, 'text':text, 'visible':True, 'enabled':True,
                 'class':'android.widget.Button', 'clickable':True, 'bounds':[10,10,100,100]}, **options)


def screenshot(pixel=None):
    with Image.new('RGB', (1080, 1920)) as image, io.BytesIO() as buffer:
        if pixel is not None:
            image.putpixel(pixel, (255, 255, 255))
        image.save(buffer, format='PNG')
        return {'type':'image', 'mimeType':'image/png', 'data':base64.b64encode(buffer.getvalue()).decode()}


class ScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.c = Console({**CONFIG, 'serial':'device-a'}, self.tmp.name)
        self.q = self.c.queue
        self.c.device.connected = True
        self.c.device.backend = AsyncMock(side_effect=AssertionError('no legacy backend or planner'))
        for name in ('prepare_mode', 'ensure_awake', 'connect', 'key', 'text', 'touch'):
            setattr(self.c.device, name, AsyncMock(side_effect=AssertionError('no device action: '+name)))
        self.c.device.clear_actions = AsyncMock()
        self.c.device.release_touch = AsyncMock()
        self.q.owner, self.q.intake_open = 'agent', True
        self.c.agents['alpha'] = {'token':'code','name':'Alpha','seen':time.monotonic()}
        self.c.agents['beta'] = {'token':'other','name':'Beta','seen':time.monotonic()}
        self.lease = ''
        self.dispatches = []
        self.version = 10
        self.c.device.shell = AsyncMock(side_effect=self.shell)
        self.c.device.adb = AsyncMock(side_effect=AssertionError('unexpected device input'))
        self.tree = {'display':0,'package':APP,'snapshot':'screen-1','safe_window':True,'complete':True,
                     'width':1080,'height':1920,
                     'window_seq':1,'visits':[APP],'journal':'native-1', 'nodes':[node('搜索', view=APP+':id/search_button')] +
                     [node('内容 '+str(i),node=i,clickable=False) for i in range(1,5)]}
        self.shot = {'type':'image', 'mimeType':'image/png', 'data':'fresh-test-pixels'}
        self.pictures = self.enterContext(patch('mopu.scope.primary_screenshot',new_callable=AsyncMock,return_value=self.shot))
        self.bridge = self.enterContext(patch('mopu.scope.bridge',new_callable=AsyncMock,side_effect=self.phone))
        self.foreground_mock = self.enterContext(patch(
            'mopu.scope.read_foreground',new_callable=AsyncMock,side_effect=self.foreground))

    async def shell(self, *args):
        if args[0].startswith('dumpsys window visible'):
            return ('Window #0 Window{123abc u0 '+self.tree['package']+'/.Main}:\n'
                    '  mDisplayId=0 taskId=2 mSession=...\n'
                    '  mOwnerUid=10020 showForAllUsers=false package='+self.tree['package']+' appop=NONE\n'
                    '  mAttrs={(0,0)(fillxfill) ty=BASE_APPLICATION fmt=TRANSLUCENT')
        self.assertEqual(args, ('dumpsys','package','dev.mopu.multiscreen'))
        return f'versionCode={self.version} minSdk=30 targetSdk=35'

    async def foreground(self, device, *, scope=False):
        self.assertTrue(scope)
        return {'status':'known','package':self.tree['package'],'window':'123abc'}

    async def phone(self, device, method, data=None, **kw):
        if method == 'scope_action':
            kw['before_dispatch']()
            self.dispatches.append(data)
            return {'display':0, 'dispatched':True}
        self.assertIn(method, ('primary_tree','scope_tree'))
        return copy.deepcopy(self.tree)

    def use_phone_state(self, *, wake='Awake', showing=False, secure=False, dismiss=True, panel='ON'):
        state = dict(wake=wake, showing=showing, secure=secure, panel=panel)
        commands = []
        async def shell(*args):
            if args[0].startswith('dumpsys power'):
                return 'mWakefulness='+state['wake']
            if args[0].startswith('dumpsys window policy'):
                fields = ['showing='+str(state['showing']).lower(), 'screenState=SCREEN_STATE_'+state['panel']]
                if state['secure'] is not None:
                    fields.append('secure='+str(state['secure']).lower())
                return '\n'.join(fields)
            if args[0].startswith('dumpsys window |'):
                return f'mCurrentFocus=Window{{123abc u0 {self.tree["package"]}/.Main}}'
            return await self.shell(*args)
        async def adb(*args, before_dispatch):
            before_dispatch()
            self.assertEqual(args[:3], ('-s',self.c.device.serial,'shell'))
            cmd = args[3:]
            commands.append(cmd)
            if cmd == ('input','keyevent','KEYCODE_WAKEUP'):
                state.update(wake='Awake', panel='ON')
            if cmd == ('wm','dismiss-keyguard') and dismiss:
                state.update(showing=False)
            return ''
        self.foreground_mock.side_effect = read_foreground
        self.c.device.shell.side_effect = shell
        self.c.device.adb.side_effect = adb
        return state, commands

    def use_v8(self):
        self.version = 8
        self.tree = {'display':0, 'package':APP, 'width':1080, 'height':1920, 'rotation':0,
                     'nodes':[{k:v for k,v in n.items() if k != 'parent'} | {'package':APP,'password':False}
                               for n in self.tree['nodes']]}
        self.c.device.adb.side_effect = lambda *args, before_dispatch: before_dispatch() or ''

    def card_args(self, **kw):
        return dict({'allowed_apps':[APP], 'allowed_actions':['look','tap','swipe','back','home','search_input'],
                     'endpoint':'停在搜索结果', 'user_authorization':'在阅读器里搜索，停在结果页',
                     'authorization_source':'chat/alpha/message/1', 'authorization_id':'unique-card-alpha-1',
                     'authorization_issued_at':time.time(), 'expected_generation':self.q.generation}, **kw)

    async def call(self, action, *, identity='alpha', **kw):
        return await self.c.agent_request({'agent':identity,'agent_token':self.c.agents[identity]['token'],
                                           'lease':self.lease,'action':action,**kw})

    async def start(self, *, look=True, **kw):
        started = await self.call('scope_start', **self.card_args(**kw))
        self.task = self.q.get(started['task_id'])
        r = await self.call('wait')
        self.lease = r['lease']
        self.assertNotIn('steps',r['task'])
        if look:
            self.assertFalse((await self.call('call',name=TREE)).get('stopped'))
        return started

    async def tap(self, **kw):
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            return await self.call('step',name=TAP,target={'text':'搜索'},**kw)

    def rejected(self, result, reason):
        self.assertTrue(result['isError'])
        self.assertIn(reason,result['reason'])
        self.assertIs(result['action_dispatched'], False)
        self.assertFalse(self.dispatches)
        if result.get('stopped') is False:  # per-action refusal keeps the card open
            self.assertIs(result['card_open'], True)
        else:
            self.assertEqual(result['content'][-1],self.shot)
        self.assertFalse(any(t.get('deliveries') for t in self.q.data['tasks']))

    async def test_repeated_out_of_scope_requests_close_card(self):
        await self.start(allowed_actions=['look'])
        for _ in range(4):
            self.rejected(await self.tap(),'没有开 tap 动作')
        result = await self.tap()
        self.assertTrue(result['isError'])
        self.assertIn('次请求被拒',result['reason'])
        self.assertIn('照原样重试不会成功', result['feedback'])
        self.assertEqual(result['refusals_left'], 0)
        self.assertFalse(result['card_open'])
        self.assertFalse(self.dispatches)
        self.assertEqual(self.task['scope_card']['state'],'closed')

    async def test_look_formats_live_controls_without_a_model_or_input(self):
        result = await self.call('look')
        self.assertEqual(result['foreground_app']['package'],APP)
        self.assertEqual(result['readable_nodes'],5)
        self.assertIn('[1] Button text="搜索"',result['screen_text'])
        self.assertNotIn(result['observation_id'],self.c.observations.records)
        self.assertEqual(len(result['content']),1)
        self.assertIn('Alpha（alpha）查看了主屏',self.q.data['events'][-1]['message'])
        self.assertIsNone(self.c.scope.read_lease)
        self.assertIsNone(self.q.lease)
        self.c.device.backend.assert_not_called()
        self.c.device.ensure_awake.assert_not_called()
        self.c.device.prepare_mode.assert_not_called()
        self.assertFalse(self.dispatches)

    async def test_look_shots_for_sparse_screen_and_explicit_request(self):
        self.assertEqual((await self.call('look', screenshot=True))['content'][-1],self.shot)
        self.tree['nodes'] = [node('只有一行')]
        self.assertEqual((await self.call('look'))['content'][-1],self.shot)
        self.assertEqual(self.pictures.await_count,2)

    async def test_sleep_wakes_once_and_reads_live_tree(self):
        _, commands = self.use_phone_state(wake='Asleep', panel='OFF')
        self.assertEqual((await self.call('look'))['foreground_app']['package'], APP)
        self.assertEqual(commands, [('input','keyevent','KEYCODE_WAKEUP')])
        self.assertEqual(sum('请求唤醒' in e['message'] for e in self.q.data['events']),1)

    async def test_nonsecure_keyguard_dismisses_before_read(self):
        state, commands = self.use_phone_state(showing=True)
        async def bridge(*args, **kw):
            self.assertFalse(state['showing'])
            return await self.phone(*args, **kw)
        self.bridge.side_effect = bridge
        self.assertEqual((await self.call('look'))['readable_nodes'],5)
        self.assertEqual(commands, [('wm','dismiss-keyguard')])
        self.assertEqual(sum('请求解除' in e['message'] for e in self.q.data['events']),1)

    async def test_secure_or_unverified_keyguard_stops_without_any_input(self):
        for secure in (True,None):
            with self.subTest(secure=secure):
                _, commands = self.use_phone_state(wake='Asleep', showing=True, secure=secure)
                with self.assertRaisesRegex(PermissionError,SECURE_LOCK):
                    await self.call('look')
                self.assertEqual(commands,[])
                self.bridge.assert_not_called()
                self.pictures.assert_not_called()

    async def test_keyguard_still_showing_stops_without_fallback_gesture(self):
        _, commands = self.use_phone_state(showing=True,dismiss=False)
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            with self.assertRaisesRegex(PermissionError,SECURE_LOCK):
                await self.call('look')
        self.assertEqual(commands,[('wm','dismiss-keyguard')])
        self.bridge.assert_not_called()

    async def test_scope_prepares_at_issuance_and_at_a_step(self):
        state, commands = self.use_phone_state(wake='Asleep', panel='OFF',showing=True)
        await self.start()
        state['panel'] = 'OFF'  # Policy can report off while power is logically awake.
        self.assertTrue((await self.tap())['action_dispatched'])
        self.assertEqual(commands,[('input','keyevent','KEYCODE_WAKEUP'),('wm','dismiss-keyguard'),
                                   ('input','keyevent','KEYCODE_WAKEUP')])

    async def test_scope_secure_keyguard_stops_without_diagnostic_input(self):
        state, commands = self.use_phone_state()
        await self.start()
        state.update(showing=True, secure=True)
        result = await self.tap()
        self.assertIn(SECURE_LOCK,result['reason'])
        self.assertIs(result['action_dispatched'],False)
        self.assertTrue(result['observation_unavailable'])
        self.assertFalse(commands or self.dispatches)

    async def test_no_wake_for_human_fault_maintenance_or_secondary_job(self):
        _, commands = self.use_phone_state(wake='Asleep', panel='OFF')
        self.q.owner = 'human'
        for call in (self.call('look'), self.call('scope_start',**self.card_args())):
            with self.assertRaisesRegex(PermissionError,'用户'):
                await call
        self.q.owner = 'agent'
        self.c.device.transport_fault = 'adb_timeout'
        with self.assertRaisesRegex(RuntimeError,'超时停止'):
            await self.call('look')
        self.c.device.transport_fault = None
        (Path(self.tmp.name)/'maintenance-paused.json').touch()
        with self.assertRaisesRegex(RuntimeError,'暂停维护'):
            await self.call('look')
        (Path(self.tmp.name)/'maintenance-paused.json').unlink()
        self.c.multiscreen_jobs.jobs['in-flight'] = {}
        with self.assertRaisesRegex(PermissionError,'副屏任务'):
            await self.call('look')
        self.assertEqual(commands,[])
        self.bridge.assert_not_called()

    async def test_wake_guard_runs_after_waiting_for_adb(self):
        self.use_phone_state(wake='Asleep')
        async def pending(*args,before_dispatch):
            self.q.invalidate('takeover')
            self.q.owner = 'human'
            before_dispatch()
            self.fail('wake must not reach dispatch')
        self.c.device.adb.side_effect = pending
        with self.assertRaisesRegex(PermissionError,'控制权'):
            await self.call('look')
        self.assertFalse(any('请求唤醒' in e['message'] for e in self.q.data['events']))

    async def test_look_short_wait_retries_transient_busy_then_succeeds(self):
        async with self.c.op:
            request = asyncio.create_task(self.call('look'))
            await asyncio.sleep(0)
            self.assertFalse(request.done())
            self.bridge.assert_not_called()
        self.assertEqual((await request)['readable_nodes'],5)

    async def test_look_short_wait_returns_busy_at_deadline(self):
        async with self.c.op:
            with patch('mopu.scope.LOOK_BUSY_SECONDS',.025):
                with self.assertRaisesRegex(PermissionError,'正在执行设备操作'):
                    await self.call('look')
        self.bridge.assert_not_called()

    async def test_look_busy_retry_surfaces_new_lease_without_waiting_out_deadline(self):
        await self.start(look=False)
        async with self.c.op:
            with patch('mopu.scope.asyncio.sleep',side_effect=AssertionError('lease must not wait')):
                with self.assertRaisesRegex(PermissionError,'Alpha.*秒后再查'):
                    await self.call('look',identity='beta')

    async def test_v8_tap_reads_twice_under_lock_and_uses_verified_center(self):
        self.use_v8()
        await self.start()
        self.bridge.reset_mock()
        timeline = []
        async def tree(device, method, data=None, **kw):
            self.assertTrue(self.c.op.locked())
            self.assertEqual(method,'primary_tree')
            timeline.append('tree')
            return await self.phone(device,method,data,**kw)
        async def adb(*args,before_dispatch):
            self.assertTrue(self.c.op.locked())
            before_dispatch()
            self.assertEqual(args[3:],('input','-d','0','tap','55','55'))
            timeline.append('tap')
            return ''
        self.bridge.side_effect = tree
        self.c.device.adb.side_effect = adb
        result = await self.tap()
        self.assertIs(result['action_dispatched'],True)
        self.assertEqual(timeline,['tree','tree','tap','tree'])
        self.assertEqual(self.task['scope_card']['max_deliveries'],0)

    async def test_v8_text_inside_clickable_parent_taps_parent_and_checks_its_contents(self):
        self.use_v8()
        parent = {'package':APP,'password':False,'visible':True,'enabled':True,'clickable':True,
                  'class':'android.widget.FrameLayout','bounds':[0,200,400,400],'view':APP+':id/q1'}
        label = {'package':APP,'password':False,'visible':True,'enabled':True,'clickable':False,
                 'class':'android.widget.TextView','bounds':[100,250,300,350],'text':'扫一扫'}
        self.tree['nodes'] += [parent, label]
        await self.start()
        taps = []
        async def adb(*args,before_dispatch):
            before_dispatch(); taps.append(args[3:]); return ''
        self.c.device.adb.side_effect = adb
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            r = await self.call('step',name=TAP,target={'text':'扫一扫'})
        self.assertTrue(r['action_dispatched'])
        self.assertEqual(taps,[('input','-d','0','tap','200','300')])
        # A payment word anywhere inside the receiving button blocks the tap.
        label['text'] = '扫码付款'
        await self.call('call',name=TREE)
        taps.clear()
        r = await self.call('step',name=TAP,target={'text':'扫码付款'})
        self.assertTrue(r['isError']); self.assertIn('付款',r['reason']); self.assertFalse(taps)

    async def test_v8_coordinate_tap_needs_this_cards_screenshot_and_blocks_payment(self):
        self.use_v8()
        fresh = self.pictures.return_value = screenshot()
        await self.start()
        taps = []
        async def adb(*args,before_dispatch):
            before_dispatch(); taps.append(args[3:]); return ''
        self.c.device.adb.side_effect = adb
        r = await self.call('step',name=TAP,arguments={'x':900,'y':600})
        self.assertTrue(r['isError']); self.assertIn('mobile_take_screenshot',r['reason']); self.assertFalse(taps)
        await self.call('call',name=SHOT)
        # The accessibility tree can stay identical when pixels are redrawn.
        self.pictures.return_value = screenshot(pixel=(900, 600))
        r = await self.call('step',name=TAP,arguments={'x':900,'y':600})
        self.assertIn('目标位置已变化', r['reason'])
        self.assertTrue(r['card_open'])
        self.assertFalse(taps)
        await self.call('call',name=SHOT)
        self.pictures.return_value = screenshot(pixel=(500, 500))  # Change outside the tap.
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            r = await self.call('step',name=TAP,arguments={'x':500,'y':600})
        self.assertTrue(r['action_dispatched'])
        self.assertEqual(taps,[('input','-d','0','tap','500','600')])
        # Payment text under the point is refused even by coordinates.
        self.tree['nodes'].append({'package':APP,'password':False,'visible':True,'enabled':True,'clickable':True,
                                   'class':'android.widget.Button','bounds':[800,500,1000,700],'text':'立即支付'})
        self.pictures.return_value = fresh
        await self.call('call',name=SHOT)
        taps.clear()
        r = await self.call('step',name=TAP,arguments={'x':900,'y':600})
        self.assertTrue(r['isError']); self.assertIn('付款',r['reason']); self.assertFalse(taps)

    async def test_start_leaves_idle_secondary_mode_like_a_main_task(self):
        self.c.device.background_mode = True
        async def to_main(mode):
            self.assertEqual(mode,'main'); self.c.device.background_mode = False
        self.c.device.prepare_mode = AsyncMock(side_effect=to_main)
        await self.start()
        self.c.device.prepare_mode.assert_awaited_once_with('main')

    async def test_start_opens_the_allowed_app_when_elsewhere(self):
        self.tree['package'] = 'com.vendor.launcher3'
        launched = []
        async def adb(*args, before_dispatch):
            before_dispatch(); launched.append(args[3:]); self.tree['package'] = APP; return ''
        self.c.device.adb.side_effect = adb
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            await self.start(allowed_apps=[APP, OTHER])
        self.assertEqual(launched,[('monkey','-p',APP,'-c','android.intent.category.LAUNCHER','1')])

    async def test_scope_uses_configured_bridge_package_and_authority(self):
        device = self.c.device
        device.config.update(multiscreen_bridge_package='com.vendor.bridge',
                             multiscreen_bridge_authority='content://com.vendor.bridge')
        device.shell.side_effect = None
        device.shell.return_value = 'versionCode=10'
        self.assertEqual(await self.c.scope.bridge_mode(lambda: None), 'native')
        device.shell.assert_awaited_once_with('dumpsys', 'package', 'com.vendor.bridge')

        result = 'Result: Bundle[{result={"display":0,"dispatched":true}}]'
        guard = AsyncMock()
        device.shell.return_value = result
        self.assertTrue((await display_bridge(device, 'scope_tree'))['dispatched'])
        device.shell.assert_awaited_with('content', 'call', '--uri', 'content://com.vendor.bridge',
                                         '--method', 'scope_tree')
        device.adb.side_effect = None
        device.adb.return_value = result
        self.assertTrue((await display_bridge(device, 'scope_action', before_dispatch=guard))['dispatched'])
        device.adb.assert_awaited_once_with('-s', 'device-a', 'shell', 'content', 'call',
                                           '--uri', 'content://com.vendor.bridge', '--method', 'scope_action',
                                           before_dispatch=guard)

    async def test_marker_already_on_screen_is_refused_with_advice(self):
        with self.assertRaisesRegex(PermissionError,'只在终点页面出现'):
            await self.call('scope_start', **self.card_args(arrival_text='搜索'))

    async def test_v8_tree_change_before_dispatch_is_zero_input(self):
        baseline = copy.deepcopy(self.tree)
        for i, change in enumerate(({'bounds':[20,10,100,100]}, {'description':'Changed'},
                                     {'view':APP+':id/search'}, {'class':'android.widget.TextView'},
                                     {'text':'changed'})):
            with self.subTest(change=change):
                self.tree = copy.deepcopy(baseline)
                self.use_v8()
                self.bridge.side_effect = self.phone
                await self.start(authorization_source='v8/test/'+str(i),authorization_id='v8-'+str(i))
                reads = 0
                async def tree(device, method, data=None, **kw):
                    nonlocal reads
                    reads += 1
                    if reads == 2:
                        self.tree['nodes'][0].update(change)
                    return await self.phone(device,method,data,**kw)
                self.bridge.side_effect = tree
                result = await self.tap()
                self.rejected(result,'变了')
                self.assertTrue(result['card_open'])
                await self.call('scope_end')
        self.c.device.adb.assert_not_called()

    async def test_v8_cannot_type_or_enter_without_a_focused_field(self):
        self.use_v8()
        self.tree['nodes'][0].update(editable=True,view=APP+':id/search_input')
        await self.start()
        self.rejected(await self.call('step',name='mobile_type_keys',arguments={'text':'词'}),'先点一下')
        self.rejected(await self.call('step',name='mobile_press_button',arguments={'button':'ENTER'}),'先点一下')
        self.c.device.adb.assert_not_called()

    async def test_v8_blocks_same_package_second_window_even_with_unchanged_primary_tree(self):
        self.use_v8()
        await self.start()
        async def popup(*args):
            raw = await self.shell(*args)
            if args[0].startswith('dumpsys window visible'):
                raw += ('\nWindow #1 Window{456abc u0 '+APP+'/.Popup}:\n'
                        '  mDisplayId=0 taskId=2 mSession=...\n'
                        '  mOwnerUid=10020 package='+APP+' appop=NONE\n'
                        '  mAttrs={(0,0)(fillxfill) ty=APPLICATION')
            return raw
        self.c.device.shell.side_effect = popup
        self.rejected(await self.tap(),'未知窗口')
        self.c.device.adb.assert_not_called()

    async def test_v10_keeps_scope_tree_and_native_action(self):
        await self.start()
        self.bridge.reset_mock()
        self.assertIs((await self.tap())['action_dispatched'],True)
        self.assertEqual([call.args[1] for call in self.bridge.await_args_list],
                         ['scope_tree','scope_action','scope_tree'])
        self.c.device.adb.assert_not_called()

    async def test_v10_missing_native_snapshot_does_not_fall_back(self):
        self.tree.pop('snapshot')
        with self.assertRaisesRegex(PermissionError,'不会降级'):
            await self.start()
        self.assertEqual([call.args[1] for call in self.bridge.await_args_list],['scope_tree'])
        self.c.device.adb.assert_not_called()

    async def test_look_rejects_busy_with_actor_delay_and_no_read(self):
        await self.start(look=False)
        self.bridge.reset_mock()
        with self.assertRaisesRegex(PermissionError,'Alpha.*秒后再查'):
            await self.call('look',identity='beta')
        self.bridge.assert_not_called()

    async def test_look_rejects_pause_disconnect_fault_and_takeover(self):
        self.q.owner = 'paused'
        with self.assertRaisesRegex(PermissionError,'暂停'): await self.call('look')
        self.q.owner = 'human'
        with self.assertRaisesRegex(PermissionError,'用户'): await self.call('look')
        self.c.device.connected = False
        with self.assertRaisesRegex(PermissionError,'未连接'): await self.call('look')
        self.c.device.transport_fault = 'adb_timeout'
        with self.assertRaisesRegex(RuntimeError,'超时停止'): await self.call('look')
        self.bridge.assert_not_called()

    async def test_look_discards_late_screen_on_takeover_and_releases(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow(*args, **kw):
            entered.set()
            await release.wait()
            return copy.deepcopy(self.tree)
        self.bridge.side_effect = slow
        look = asyncio.create_task(self.call('look'))
        await entered.wait()
        takeover = asyncio.create_task(self.c.control({'action':'takeover'}))
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(PermissionError): await look
        await takeover
        self.assertIsNone(self.c.scope.read_lease)
        self.assertFalse(any('查看了主屏' in e['message'] for e in self.q.data['events']))

    async def test_navigation_does_not_use_legacy_budget_even_past_200(self):
        start = await self.start()
        self.assertAlmostEqual(start['scope_card']['expires_at']-time.time(),1200,delta=2)
        result = await self.tap()
        self.assertTrue(result['action_dispatched'])
        self.assertEqual(self.dispatches[0]['verb'],'tap')
        for i in range(205):
            self.tree['snapshot'] = str(i)
            self.assertFalse((await self.call('call',name=TREE)).get('stopped'))
        for visible in (start, await self.call('session'), self.c.snapshot()):
            self.assertNotIn('remaining_calls',json.dumps(visible))
        self.assertEqual(self.task['steps'],0)
        self.assertEqual(start['scope_card']['max_deliveries'],0)
        self.assertFalse(self.task.get('deliveries'))

    async def test_fresh_scope_observation_required_before_first_step(self):
        await self.call('look')
        await self.start(look=False)
        self.rejected(await self.tap(),'首次输入')

    async def test_outside_app_and_switching_out_then_back_revoke_scope(self):
        await self.start()
        self.tree.update(package=APP,window_seq=3,visits=[APP,OTHER,APP])
        self.rejected(await self.tap(),'期间曾切到范围外')
        self.assertIsNone(self.q.lease)
        self.tree.update(package=APP,window_seq=4,visits=[APP,OTHER,APP])
        await self.start(authorization_source='chat/alpha/message/2',authorization_id='unique-card-alpha-2')
        self.tree.update(package=OTHER,window_seq=5,visits=[APP,OTHER,APP,OTHER])
        self.rejected(await self.tap(),'前台 App 超出范围')

    async def test_send_publish_and_unlabeled_buttons_are_allowed(self):
        # Within scope, only payment and password targets are blocked by content policy.
        await self.start()
        self.tree['nodes'][0]['text'] = '发送'
        r = await self.call('step',name=TAP,target={'text':'发送'})
        self.assertTrue(r['action_dispatched'])
        await self.call('call',name=TREE)
        self.tree['nodes'][0].update(text=None, view=APP+':id/x9q')
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            r = await self.call('step',name=TAP,target={'id':APP+':id/x9q'})
        self.assertTrue(r['action_dispatched'])

    async def test_payment_controls_are_refused_with_reason(self):
        await self.start()
        for text in ('立即支付','去结算','充值'):
            self.tree['nodes'][0]['text'] = text
            self.dispatches.clear()
            r = await self.call('step',name=TAP,target={'text':text})
            self.rejected(r,'付款')
            self.assertIn('phone_scope_end', r['next_action'])
        self.tree['nodes'][0].update(text='打开支付宝看看')  # 支付宝 alone is not a payment control
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            self.assertTrue((await self.call('step',name=TAP,target={'text':'打开支付宝看看'}))['action_dispatched'])

    async def test_repeated_identical_refusal_says_retry_is_useless(self):
        await self.start()
        self.tree['nodes'][0]['text'] = '立即支付'
        self.rejected(await self.call('step',name=TAP,target={'text':'立即支付'}),'付款')
        r = await self.call('step',name=TAP,target={'text':'立即支付'})
        self.rejected(r,'付款')
        self.assertIn('已被拒 2 次',r['feedback'])
        self.assertEqual(r['refusals_left'],3)

    async def test_password_typing_and_comment_enter_fail_closed(self):
        await self.start()
        self.tree['nodes'][0] = node('搜索', view=APP+':id/search_input',editable=True,focused=True,input_type=0x81)
        self.rejected(await self.call('step',name='mobile_type_keys',arguments={'text':'test'}),'密码')
        self.tree['nodes'][0] = node('',view=APP+':id/code_input',hint='请输入验证码',editable=True,focused=True,input_type=1)
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            self.assertTrue((await self.call('step',name='mobile_type_keys',arguments={'text':'123456'}))['action_dispatched'])
        await self.call('call',name=TREE)
        self.tree['nodes'][0] = node('评论',view=APP+':id/comment_input',editable=True,focused=True,input_type=1)
        await self.call('call',name=TREE)
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            self.assertTrue((await self.call('step',name='mobile_type_keys',arguments={'text':'写得好'}))['action_dispatched'])

    async def test_search_input_and_enter_require_focus(self):
        await self.start()
        self.tree['nodes'][0] = node('搜索',view=APP+':id/search_src_text',editable=True,focused=True,input_type=1)
        with patch('mopu.scope.asyncio.sleep',new_callable=AsyncMock):
            self.assertTrue((await self.call('step',name='mobile_type_keys',arguments={'text':'要查的词'}))['action_dispatched'])
            self.assertTrue((await self.call('step',name='mobile_press_button',arguments={'button':'ENTER'}))['action_dispatched'])
        self.assertEqual([x['verb'] for x in self.dispatches],['text','enter'])

    async def test_system_permission_window_blocks_before_even_back(self):
        await self.start()
        self.tree['safe_window'] = False
        self.rejected(await self.call('step',name='mobile_press_button',arguments={'button':'BACK'}),'权限页')

    async def test_disallowed_category_cannot_dispatch_and_returns_new_screen(self):
        await self.start(allowed_actions=['look'])
        self.rejected(await self.tap(),'没有开 tap 动作')
        self.assertIn(self.bridge.await_args_list[-1].args[1],('primary_tree','scope_tree'))  # reads only

    async def test_card_cannot_create_delivery_record_via_any_legacy_tool(self):
        await self.start()
        for action, args in [('call',{'name':TAP}),('multiscreen',{'operation':'step'}),
                             ('delivery_confirm',{'key':'send-it'}),('script',{'operation':'run'}),
                             ('set_mode',{'execution_mode':'background'})]:
            with self.assertRaisesRegex(PermissionError,'范围卡'):
                await self.call(action,**args)
        self.rejected(await self.tap(input_kind='send',delivery_key='outgoing'),'不记发送账')
        self.assertFalse(self.task.get('deliveries'))

    async def test_expiry_takeover_and_duplicate_receipt_cannot_reopen(self):
        await self.start()
        self.task['scope_card']['expires_at'] = time.time()-1
        with self.assertRaises(PermissionError): await self.tap()
        self.assertIsNone(self.q.lease)
        self.assertIn('有效期已到',self.task['scope_card']['reason'])
        args = self.card_args(authorization_source='chat/alpha/message/2',authorization_id='unique-card-alpha-2')
        await self.start(authorization_source=args['authorization_source'],authorization_id=args['authorization_id'])
        await self.c.control({'action':'takeover'})
        with self.assertRaises(PermissionError): await self.tap()
        self.assertFalse(self.dispatches)
        duplicate = await self.call('scope_start',**args)
        self.assertTrue(duplicate['duplicate'])
        self.assertEqual(duplicate['scope_card']['state'],'closed')
        self.assertEqual(self.q.owner,'human')

    async def test_finish_conversation_and_restart_revoke(self):
        await self.start()
        await self.call('scope_end',identity='beta')
        self.assertIsNotNone(self.q.lease)
        self.assertEqual(Queue(self.q.path).get(self.task['id'])['scope_card']['state'],'closed')
        await self.call('scope_end')
        self.assertIsNone(self.q.lease)
        self.assertEqual(self.task['scope_card']['state'],'closed')

    async def test_arrival_marker_and_same_screen_fuse_stop_without_input(self):
        await self.start(arrival_text='搜索结果页')
        self.tree['nodes'][1]['text'] = '搜索结果页'
        final = await self.tap()
        self.assertTrue(final['reached'])
        self.assertFalse(final['action_dispatched'])
        self.assertFalse(final.get('isError'))
        self.assertEqual(self.task['status'],'done')
        await self.start(authorization_source='chat/alpha/message/2',authorization_id='unique-card-alpha-2')
        for _ in range(STUCK_FUSE-1):
            final = await self.call('call',name=TREE)
        self.rejected(final,'未见进展')

    async def test_legacy_start_still_accepts_same_parameters(self):
        self.c.device.prepare_mode = AsyncMock()
        r = await self.call('start', title='旧任务',instruction='旧任务说明',user_authorization='授权旧任务',
                            authorization_id='legacy-grant-1',max_calls=20,max_deliveries=0,duration_seconds=60)
        self.assertEqual(r['continuation']['remaining_calls'],20)
        self.assertNotIn('scope_card',r)
        await self.call('wait')
        self.c.device.prepare_mode.assert_awaited_once_with('main')

    async def test_device_fuse_stops_before_new_dispatch(self):
        await self.start()
        with patch('mopu.scope.DEVICE_FUSE', self.c.scope.runtime['calls']):
            self.rejected(await self.tap(),'安全上限')
        self.assertIsNone(self.q.lease)

    async def test_after_dispatch_app_switch_is_reported_and_not_replayed(self):
        await self.start()
        async def moved(device, method, data=None, **kw):
            result = await self.phone(device,method,data,**kw)
            if method == 'scope_action':
                self.tree.update(package=OTHER,window_seq=2,visits=[APP,OTHER])
            return result
        self.bridge.side_effect = moved
        result = await self.tap()
        self.assertTrue(result['isError'])
        self.assertTrue(result['action_dispatched'])
        self.assertEqual(len(self.dispatches),1)
        self.assertEqual(result['foreground_app']['package'],OTHER)
        self.assertEqual(result['content'][-1],self.shot)
        self.assertIsNone(self.q.lease)

    async def test_takeover_while_device_dispatch_waits_never_sends(self):
        await self.start()
        entered, resume = asyncio.Event(), asyncio.Event()
        async def racing(device, method, data=None, **kw):
            if method=='scope_action':
                entered.set()
                await resume.wait()
            return await self.phone(device,method,data,**kw)
        self.bridge.side_effect = racing
        nav = asyncio.create_task(self.call('step',name=TAP,target={'text':'搜索'}))
        await entered.wait()
        takeover = asyncio.create_task(self.c.control({'action':'takeover'}))
        await asyncio.sleep(0)
        resume.set()
        result = await nav
        await takeover
        self.assertTrue(result['observation_unavailable'])
        self.assertFalse(self.dispatches)
        self.pictures.assert_not_called()

    async def test_native_refusal_is_not_confused_with_missing_dispatch_status(self):
        await self.start()
        async def native(device, method, data=None, **kw):
            if method == 'scope_action':
                kw['before_dispatch']()
                return result
            return await self.phone(device, method, data, **kw)
        self.bridge.side_effect = native
        result = {'display':0, 'dispatched':False, 'reason':'目标变了'}
        refused = await self.tap()
        self.rejected(refused, '目标变了')
        self.assertTrue(refused['card_open'])
        result = {'display':0}
        uncertain = await self.tap()
        self.assertIsNone(uncertain['action_dispatched'])
        self.assertTrue(uncertain['stopped'])

    async def test_cli_and_mcp_adapter_fill_fields_and_mcp_eof_revokes(self):
        state = Path(self.tmp.name)
        (state/'endpoint.json').write_text('{"url":"unused","token":"unused"}')
        raw = {k:v for k,v in self.card_args().items()
               if k not in ('authorization_id','authorization_issued_at','expected_generation')}
        requests = []
        async def post(client, body):
            requests.append(body)
            if body['action']=='register':
                identity = body['agent']
                self.c.agents[identity] = {'token':identity,'name':identity,'seen':time.monotonic()}
                return {'agent':identity,'agent_token':identity}
            return await self.c.agent_request(body)
        with patch.object(Client,'post',post):
            cli = await call_tool(state,'cli-ai','CLI','phone_scope_start',raw)
            self.assertEqual(cli['scope_card']['conversation'],'cli-ai')
            await call_tool(state,'cli-ai','CLI','phone_scope_end',{})
            msgs = [{'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'phone_look','arguments':{}}},
                    {'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'phone_scope_start','arguments':raw}}]
            stdin = io.StringIO(''.join(json.dumps(m)+'\n' for m in msgs)); stdout = io.StringIO()
            with patch('mopu.mcp.sys.stdin',stdin),patch('mopu.mcp.sys.stdout',stdout):
                await stdio(state,'mcp-ai','MCP')
            responses = [json.loads(line)['result'] for line in stdout.getvalue().splitlines()]
            self.assertIn('observation_id',responses[0])
            self.assertFalse(responses[1].get('isError'))
        generated = [r for r in requests if r['action']=='scope_start']
        self.assertEqual(len(generated),2)
        for r in generated:
            self.assertTrue(r['authorization_id'].startswith('scope-'))
            self.assertIsInstance(r['authorization_issued_at'],float)
            self.assertIsInstance(r['expected_generation'],int)
        self.assertEqual(requests[-1]['action'],'scope_end')
        self.assertTrue(all(t['scope_card']['state']=='closed' for t in self.q.data['tasks']))


class LegacyTreeOrderTests(unittest.TestCase):
    def test_status_bar_parents_listed_before_bar_are_ignored(self):
        # A legacy v8 ordering: parent containers share the bar bounds and precede status_bar.
        from mopu.scope import legacy_tree
        bar = [0, 0, 1080, 115]
        sysui = [{'package':'com.android.systemui','view':v,'bounds':bar,'visible':True}
                 for v in (None,'com.android.systemui:id/status_bar_launch_animation_container',
                           'com.android.systemui:id/container','com.android.systemui:id/status_bar_container',
                           'com.android.systemui:id/status_bar')]
        app = [{'package':'com.vendor.reader','bounds':[0,115,1080,2400],'visible':True,'password':False,
                'text':'首页','clickable':True,'enabled':True}]
        raw = {'package':'com.vendor.reader','width':1080,'height':2400,'nodes':sysui+app}
        tree = legacy_tree(raw, {'window':'123abc','package':'com.vendor.reader'}, True)
        self.assertTrue(tree['safe_window'])
        self.assertTrue(tree['complete'])

    def test_systemui_outside_bars_still_unsafe(self):
        from mopu.scope import legacy_tree
        raw = {'package':'com.vendor.reader','width':1080,'height':2400,'nodes':[
            {'package':'com.android.systemui','view':'com.android.systemui:id/status_bar','bounds':[0,0,1080,115],'visible':True},
            {'package':'com.android.systemui','view':'com.android.systemui:id/dialog','bounds':[100,800,980,1600],'visible':True},
            {'package':'com.vendor.reader','bounds':[0,115,1080,2400],'visible':True,'password':False}]}
        tree = legacy_tree(raw, {'window':'w','package':'com.vendor.reader'}, True)
        self.assertFalse(tree['safe_window'])

    def test_camera_page_with_no_app_nodes_is_complete(self):
        # The app's scan page is a camera surface: no app nodes, one verified app window.
        from mopu.scope import legacy_tree
        raw = {'package':'com.vendor.reader','width':1080,'height':2400,'nodes':[
            {'package':'com.android.systemui','view':'com.android.systemui:id/status_bar','bounds':[0,0,1080,115],'visible':True}]}
        tree = legacy_tree(raw, {'window':'w','package':'com.vendor.reader'}, True)
        self.assertTrue(tree['complete'])
        self.assertTrue(tree['safe_window'])

    def test_systemui_screen_decor_overlay_is_passive(self):
        import asyncio
        from mopu.scope import legacy_window
        raw = ('Window #0 Window{100abc u0 ScreenDecorOverlay}:\n'
               '  mDisplayId=0 rootTaskId=1\n  mOwnerUid=10001 showForAllUsers=true package=com.android.systemui appop=NONE\n'
               '  mAttrs={(0,0)(fillxfill) ty=NAVIGATION_BAR_PANEL fmt=TRANSLUCENT}\n'
               'Window #1 Window{200abc u0 com.vendor.reader/.ScanActivity}:\n'
               '  mDisplayId=0 rootTaskId=2\n  mOwnerUid=10002 showForAllUsers=false package=com.vendor.reader appop=NONE\n'
               '  mAttrs={(0,0)(fillxfill) ty=BASE_APPLICATION fmt=TRANSLUCENT}\n')
        class D:
            async def shell(self, *a): return raw
        fg = {'window':'200abc','package':'com.vendor.reader'}
        self.assertTrue(asyncio.run(legacy_window(D(), fg)))
        self.assertFalse(asyncio.run(legacy_window(D(), {**fg, 'package':'com.other.app'})))
        raw = raw.replace('ScreenDecorOverlay', 'UnknownSystemPanel')
        self.assertFalse(asyncio.run(legacy_window(D(), fg)))

    def test_same_action_ignores_other_animated_nodes(self):
        from mopu.scope import legacy_tree, checked_action, same_action
        btn = {'package':'a.b','password':False,'visible':True,'enabled':True,'clickable':True,'class':'Button',
               'bounds':[0,200,400,400],'text':'扫一扫'}
        anim = {'package':'a.b','password':False,'visible':True,'enabled':True,'class':'View','bounds':[0,600,1080,700]}
        card = {'allowed_actions':['look','tap']}
        def tree(y):
            raw = {'package':'a.b','width':1080,'height':2400,'nodes':[{**anim,'bounds':[0,y,1080,y+100]}, btn]}
            return legacy_tree(raw, {'window':'w','package':'a.b'}, True)
        data = {'name':'mobile_click_on_screen_at_coordinates','arguments':{},'target':{'text':'扫一扫'}}
        a, b = checked_action(tree(600), card, data), checked_action(tree(900), card, data)
        self.assertTrue(same_action(a, b))
        moved = {'package':'a.b','width':1080,'height':2400,'nodes':[{**btn,'bounds':[0,210,400,410]}]}
        c = checked_action(legacy_tree(moved, {'window':'w','package':'a.b'}, True), card, data)
        self.assertFalse(same_action(a, c))
