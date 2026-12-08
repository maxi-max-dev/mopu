"""Primary-display safety checks without a handset."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from display_activity_fixture import HOME, MAIL, activities, task, window_focus
from mopu.display_safety import _parse_primary_activities, foreground
from mopu.multiscreen_publish import PrimaryFence, PublishScreen, ROUTES

XHS = ROUTES['xhs']['package']
DOUYIN = ROUTES['douyin']['package']
PICKER = 'com.android.photopicker'
FIXTURES = Path(__file__).with_name('fixtures')
device_a_VIRTUAL_DUMPS = tuple(f'real-device-a-activities-xhs-on-vd-{step}.txt' for step in (9, 25, 50))


class PrimaryActivityFenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.device = SimpleNamespace(shell=AsyncMock())
        self.backend = SimpleNamespace(c=SimpleNamespace(device=self.device), job={'publish_routes': ['xhs', 'douyin']},
                                       guard=Mock(), adb=AsyncMock(), folder=Path(tmp.name))
        self.screen = PublishScreen(self.backend, 'xhs', 0)
        self.screen.display = 60497

    def test_device_a_idle_primary_activities(self):
        stack = _parse_primary_activities((FIXTURES / 'real-device-a-activities-idle.txt').read_text())
        self.assertEqual(stack.focused_package, HOME)
        self.assertIn(HOME, stack.packages)
        self.assertNotIn(XHS, stack.packages)

    def test_next_display_ends_primary_section(self):
        dump = activities()
        header, _, displays = dump.partition('\n')
        secondary, _, primary = displays.partition('Display #0')
        primary, _, supervisor = primary.partition('ActivityTaskSupervisor state:')
        # The display order can put display zero before the virtual display.
        reordered = f'{header}\nDisplay #0{primary}{secondary}ActivityTaskSupervisor state:{supervisor}'
        stack = _parse_primary_activities(reordered)
        self.assertEqual(stack.focused_package, HOME)
        self.assertNotIn(XHS, stack.packages)

    async def test_device_a_virtual_display_does_not_trip_primary_fence(self):
        self.screen.display = 60559
        windows = window_focus(fallback=True).replace('60497', '60559').replace(
            'com.vendor.launcher3/.SecondaryDisplayLauncher', f'{XHS}/.index.v2.IndexActivityV2')
        for name in device_a_VIRTUAL_DUMPS:
            with self.subTest(fixture=name):
                dump = (FIXTURES / name).read_text()
                self.assertIn('Display #60559', dump)
                self.assertIn(f'{XHS}/', dump)
                stack = _parse_primary_activities(dump)
                self.assertEqual(stack.focused_package, HOME)
                self.assertNotIn(XHS, stack.packages)
                self.device.shell.side_effect = [windows, dump, dump, windows]
                self.assertEqual(await foreground(self.device), HOME)
                self.assertEqual(await self.screen.check_primary_unchanged(), HOME)
                self.assertNotIn('_primary_fence_failed', self.backend.job)

    async def test_device_a_xhs_history_on_primary_holds_input_despite_launcher_focus(self):
        dump = (FIXTURES / device_a_VIRTUAL_DUMPS[0]).read_text()
        before, display, primary = dump.partition('Display #0 (activities from top to bottom):\n')
        xhs_hist = next(line for line in before.splitlines() if '* Hist' in line and f'{XHS}/' in line)
        # Put it after the global summary and OEM lines to catch premature termination.
        primary = primary.replace('ActivityTaskSupervisor state:\n', xhs_hist + '\nActivityTaskSupervisor state:\n', 1)
        self.assertEqual(_parse_primary_activities(before + display + primary).focused_package, HOME)
        self.device.shell.return_value = before + display + primary
        with self.assertRaisesRegex(PrimaryFence, '活动栈存在'):
            await self.screen.check_primary_unchanged()
        self.assertTrue(self.backend.job['_primary_fence_failed'])
        self.assertEqual(self.backend.job['_held'], {self.screen.display})
        self.device.shell.assert_awaited_once_with('dumpsys', 'activity', 'activities')

    async def test_stale_launcher_focus_cannot_hide_background_target_activity(self):
        dump = activities(extra=task(XHS, 1130, 'bac', visible=False)
                          .replace(f'A=10223:{XHS}', 'A=10223:example.custom.affinity'))
        self.device.shell.side_effect = [window_focus(fallback=True), dump, dump]
        self.assertEqual(await foreground(self.device), HOME)
        with self.assertRaisesRegex(PrimaryFence, '活动栈存在'):
            await self.screen.check_primary_unchanged()
        self.assertTrue(self.backend.job['_primary_fence_failed'])
        self.assertEqual(self.backend.job['_held'], {self.screen.display})

    async def test_unrelated_app_switch_and_secondary_targets_are_allowed(self):
        self.device.shell.side_effect = [activities(secondary=XHS), window_focus(fallback=True),
                                         activities(MAIL, secondary=PICKER), window_focus(MAIL, fallback=True)]
        self.assertEqual(await self.screen.check_primary_unchanged(), HOME)
        self.assertEqual(await self.screen.check_primary_unchanged(), MAIL)
        self.assertNotIn('_primary_fence_failed', self.backend.job)
        self.assertEqual(self.device.shell.await_count, 4)

    async def test_picker_in_other_apps_task_stops_input_without_altering_send(self):
        # Picker can be a child activity in an unrelated task with no picker affinity.
        record = f'        Hist  #1: ActivityRecord{{eda u0 {PICKER}/.PhotoPickerActivity t1040}}\n'
        dump = activities().replace('sz=1}\n    isSleeping=false\n        Hist  #0: ActivityRecord{ef7',
                                    'sz=2}\n    isSleeping=false\n' + record + '        Hist  #0: ActivityRecord{ef7')
        self.device.shell.return_value = dump
        pending = {'key': 'existing'}
        self.backend.job['_pending_send'] = pending
        with self.assertRaisesRegex(PrimaryFence, '活动栈存在'):
            await self.screen.check_primary_unchanged()
        self.assertTrue(self.backend.job['_post_send_primary_fence'])
        self.assertNotIn('_primary_fence_failed', self.backend.job)
        self.assertIs(self.backend.job['_pending_send'], pending)

    async def test_other_route_task_without_activity_stops_entire_job(self):
        base = task(DOUYIN, 1130, visible=False, history=False)
        for identity in (base, base.replace(f'A=10223:{DOUYIN}', f'I={DOUYIN}/.Main')):
            with self.subTest(identity=identity):
                self.device.shell.return_value = activities(extra=identity)
                with self.assertRaisesRegex(PrimaryFence, '活动栈存在'):
                    await self.screen.check_primary_unchanged()
                self.assertTrue(self.backend.job['_primary_fence_failed'])

    async def test_unknown_or_truncated_activity_output_stops_entire_job(self):
        dump = activities()
        primary = 'Display #0 (activities from top to bottom):'
        hist = f'        Hist  #0: ActivityRecord{{ef7 u0 {HOME}/.Main t1040}}\n'
        for case, bad in {
            'permission denial': 'Permission Denial: activities',
            'missing display zero': dump.replace('Display #0', 'Display #1'),
            'duplicate display zero': dump.replace(primary, primary + '\n' + primary),
            'malformed display header': dump.replace('Display #0', 'Display #bad'),
            'missing supervisor boundary': dump.split('ActivityTaskSupervisor state:')[0],
            'malformed task header': dump.replace('* Task{46410', '* Task 46410'),
            'malformed history': dump.replace('Hist  #0: ActivityRecord{ef7', '* Hist  #0: UnknownRecord{ef7'),
            'malformed resumed': dump.replace('Resumed: ActivityRecord', 'Resumed: UnknownRecord'),
            'malformed top resumed': dump.replace(hist, '    topResumedActivity=broken\n' + hist),
            'no primary history': dump.replace(hist, ''),
            'resumed not in history': dump.replace('Resumed: ActivityRecord{ef7', 'Resumed: ActivityRecord{bad'),
        }.items():
            with self.subTest(case=case):
                self.device.shell.return_value = bad
                with self.assertRaisesRegex(PrimaryFence, '无法核对主屏活动栈'):
                    await self.screen.check_primary_unchanged()
                self.assertTrue(self.backend.job.pop('_primary_fence_failed'))

    async def test_fallback_must_match_focused_activity_not_just_history(self):
        dump = activities(MAIL, extra=task(HOME, 1130, 'bac', visible=False))
        self.device.shell.side_effect = [window_focus(fallback=True), dump]
        with patch('mopu.primary_display.bridge', AsyncMock(return_value={'package': HOME})) as bridge:
            with self.assertRaisesRegex(RuntimeError, '无法核对主屏前台'):
                await foreground(self.device)
            bridge.assert_not_awaited()

    async def test_launch_rechecks_activity_stack_after_am_start(self):
        clean = activities(secondary='com.vendor.launcher3')
        escaped = activities(extra=task(XHS, 1130, 'bac', visible=False),
                             secondary='com.vendor.launcher3')
        self.device.shell.side_effect = [clean, window_focus(), clean, window_focus(), escaped]
        self.backend.adb.side_effect = [clean, 'Starting: Intent']
        component = f'{XHS}/.Main'
        with patch('mopu.multiscreen_publish.asyncio.sleep', AsyncMock()):
            with self.assertRaisesRegex(PrimaryFence, '活动栈存在'):
                await self.screen.launch(component)
        self.backend.adb.assert_awaited_with('shell', 'am', 'start', '--display', str(self.screen.display),
                                             '-f', '0x18000000', '-n', component)
        self.device.shell.assert_awaited_with('dumpsys', 'activity', 'activities')
        self.assertEqual(self.device.shell.await_count, 5)
        self.assertTrue(self.backend.job['_primary_fence_failed'])
