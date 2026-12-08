"""device-a 9.52.0 observed resume sheet and first-Back image editor."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mopu.multiscreen_publish import PublishBackend, PublishOps, PublishScreen, text_digest
from mopu.publish_gallery import XHS, XHS_ID
from mopu.publish_recipes import popup
from mopu.publish_worker import _drive
from mopu.tasks import atomic
from mopu.xhs_editor import RESUME_POPUP


def frame(nodes, snapshot):
    return dict(nodes=nodes, snapshot=snapshot)


def fixture(name):
    rows = json.loads((Path(__file__).parent / 'fixtures' / f'xhs-{name}-device-a-952.json').read_text())
    return [dict(package=XHS, visible=True, enabled=True, password=False) | n
            for n in (rows['nodes'] if isinstance(rows, dict) else rows)]


PROFILE = dict(node=70, package=XHS, visible=True, enabled=True, clickable=True,
               text='我', view=XHS_ID + 'index_me')
HOME = frame([PROFILE, dict(PROFILE, node=71, text=None, description='发布', view=XHS_ID + 'index_post'),
              dict(PROFILE, node=72, text='首页', view=XHS_ID + 'index_home')], 'home')
DIALOG = frame(fixture('resume-dialog'), 'dialog')
EXIT_BTN = DIALOG['nodes'][6]
HEADING = DIALOG['nodes'][7]
DIALOG_NO_EXIT = frame([n for n in DIALOG['nodes'] if n.get('view') != XHS_ID + 'btn_unfinished_draft_dialog_exit'], 'dialog-no-exit')
IMAGE = frame(fixture('preview-back'), 'image')
EDITOR = frame(fixture('editor-single'), 'caption')
OTHER_MODAL = frame([PROFILE, dict(PROFILE, node=72, text='其他提示', view=XHS_ID + 'real_dialog_view')], 'other')
PERSISTED = 'xhs_resume_dialog_persisted'
NOT_HOME = 'xhs_resume_back_home_unconfirmed'


class XhsResumeDialog(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.job = dict(id='j', kind='publish', agent='worker', task_id='t',
                        _app_versions={'xhs': '9.52.0'})
        self.task = dict(id='t')
        grant = dict(job_id='j', task_id='t', mode='draft')
        manager = SimpleNamespace(jobs={'j': self.job}, grants=Mock(get=Mock(return_value=grant)), guard=Mock())
        manager.c = SimpleNamespace(state_dir=self.state, multiscreen_jobs=manager)
        self.backend = PublishBackend(manager.c, self.job, Mock())
        self.screen = PublishScreen(self.backend, 'xhs', 0)
        self.screen.display = 4
        for method in ('ensure_live', 'launch', 'tree', 'dispatch', 'check_primary_unchanged'):
            setattr(self.screen, method, AsyncMock())
        self.backend.routes['xhs'] = dict(screen=self.screen, component='fixture')
        self.backend.read_app_version = AsyncMock(return_value='9.52.0')
        self.ops = PublishOps(manager)
        for name in ('asyncio.sleep', 'mopu.multiscreen_touch.dispatch'):
            patcher = patch(name, AsyncMock())
            mocked = patcher.start()
            self.addCleanup(patcher.stop)
        self.back = mocked

    async def test_startup_clicks_verified_exit_button_on_both_modes_only_if_home(self):
        for mode in ('publish', 'draft'):
            covered_editor = frame(HOME['nodes'] + EDITOR['nodes'], 'mixed')
            for after, reason in ((HOME, None), (DIALOG, PERSISTED),
                                  (EDITOR, NOT_HOME), (IMAGE, NOT_HOME), (OTHER_MODAL, NOT_HOME),
                                  (covered_editor, NOT_HOME),
                                  (frame([], 'blank'), NOT_HOME)):
                with self.subTest(mode=mode, snapshot=after['snapshot']):
                    self.job.pop('_xhs_resume_back_attempted', None)
                    self.back.reset_mock()
                    self.screen.dispatch.reset_mock()
                    self.screen.tree.side_effect = [DIALOG, after]
                    opened = await self.backend.open_route('xhs', mode)
                    self.assertEqual(opened.get('blocked'), reason)
                    self.assertEqual(opened.get('opened', False), reason is None)
                    self.screen.dispatch.assert_awaited_once_with('click', EXIT_BTN, snapshot='dialog')
                    self.back.assert_not_awaited()

    async def test_startup_falls_back_to_back_when_exit_button_absent(self):
        self.screen.tree.side_effect = [DIALOG_NO_EXIT, HOME]
        opened = await self.backend.open_route('xhs', 'draft')
        self.assertTrue(opened.get('opened'))
        self.back.assert_awaited_once_with(self.ops.m, self.job, self.screen.transport, 'back')
        self.screen.dispatch.assert_not_awaited()

    async def test_broker_demands_exact_current_popup_and_rejects_generic_dialog_clicks(self):
        self.assertEqual(popup(DIALOG['nodes'], 'xhs'), (RESUME_POPUP, HEADING))
        self.assertEqual(popup(DIALOG['nodes'], 'xhs', post_send=True), ('unknown', None))
        base = dict(job_id='j', platform='xhs', grant_key='g', mode='draft',
                    action='xhs_resume_back', node=HEADING['node'],
                    observed_target=HEADING, snapshot='dialog')

        async def step(**changes):
            return await self.ops.step(base | changes, self.task, 'worker', 'token')

        self.screen.tree.return_value = DIALOG
        for node in DIALOG['nodes']:
            with self.assertRaises(PermissionError):
                await step(action='click', node=node['node'], observed_target=node)
        for changes in (dict(snapshot='old'), dict(observed_target=None), dict(send_key='no'),
                        dict(node=8, observed_target=DIALOG['nodes'][8])):
            with self.assertRaises(PermissionError):
                await step(**changes)
        self.screen.tree.return_value = HOME
        with self.assertRaises(PermissionError):
            await step()
        self.job['_profile_grant'] = 'g'
        self.screen.tree.return_value = DIALOG
        self.assertEqual((await step())['blocked'], 'xhs_resume_outside_startup')
        self.job.pop('_profile_grant')
        self.back.assert_not_awaited()
        self.screen.dispatch.assert_not_awaited()
        self.screen.tree.side_effect = [DIALOG, DIALOG, DIALOG]
        self.assertEqual((await step())['blocked'], PERSISTED)
        self.assertEqual((await step())['blocked'], PERSISTED)
        self.screen.dispatch.assert_awaited_once_with('click', EXIT_BTN, snapshot='dialog')
        self.back.assert_not_awaited()

    async def test_startup_incomplete_signature_does_not_back(self):
        self.screen.tree.return_value = frame(DIALOG['nodes'][:-2], 'partial')
        self.assertEqual((await self.backend.open_route('xhs', 'draft'))['blocked'],
                         'xhs_resume_back_unconfirmed')
        self.back.assert_not_awaited()
        self.screen.dispatch.assert_not_awaited()

    async def test_worker_late_dialog_uses_exact_back_and_does_not_resume_after_bad_read(self):
        for after, broker_reason, reason in ((HOME, None, 'profile_tab_not_dispatched'),
                                             (DIALOG, PERSISTED, PERSISTED),
                                             (OTHER_MODAL, None, NOT_HOME)):
            observed = iter((DIALOG, after))
            inputs = []

            async def call(op, **payload):
                if op == 'observe':
                    return next(observed)
                self.assertEqual(op, 'step')
                inputs.append(payload['action'])
                if payload['action'] == 'xhs_resume_back':
                    self.assertEqual(payload['observed_target'], HEADING)
                    self.assertEqual(payload['snapshot'], 'dialog')
                    self.assertNotIn('send_key', payload)
                    return {'dispatched': True, 'blocked': broker_reason}
                self.assertEqual(payload['observed_target'], PROFILE)
                return {'dispatched': False}

            result = await _drive(None, 'worker', 'j', 'xhs', {'grant_key': 'g'},
                                  {'images': []}, call, mode='draft')
            self.assertEqual(result['status'], 'blocked')
            self.assertEqual(result['reason'], reason)
            self.assertEqual(inputs, ['xhs_resume_back'] + (['click'] if after == HOME else []))

    def preview_receipt(self):
        self.job['_approved_review'] = {'intent':'preview'}
        self.job['_compose'] = self.task['preview_receipt'] = dict(
            preview_verified=True, route='xhs', display=4, grant_key='g', observation_id='o')
        marker = self.state / 'last-preview-xhs.json'
        fields = [n['text'] for n in EDITOR['nodes'] if n.get('editable')]
        atomic(marker, dict(app_version='9.52.0', title_sha256=text_digest(fields[0]),
                            body_sha256=text_digest(fields[1])))
        return marker

    async def cleanup(self):
        return await self.ops.cleanup_preview(dict(job_id='j', platform='xhs', grant_key='g'),
                                              self.task, 'worker', 'token')

    async def test_cleanup_backs_from_both_real_editor_surfaces_then_discards(self):
        marker = self.preview_receipt()
        # Unlike the preceding editor frames, the exit prompt and home are simulated.
        discard = dict(PROFILE, node=72, text='不保留', view=None)
        prompt = frame([dict(PROFILE, node=73, text='是否放弃编辑？', clickable=False),
                        dict(PROFILE, node=74, text='存草稿'), discard], 'discard')
        self.screen.tree.side_effect = [EDITOR, EDITOR, IMAGE, prompt, HOME]
        self.assertTrue((await self.cleanup())['cleaned'])
        self.assertTrue((await self.cleanup())['cleaned'])
        self.assertEqual(self.back.await_count, 2)
        self.screen.dispatch.assert_awaited_once_with('click', discard, snapshot='discard')
        self.assertEqual(json.loads(marker.read_text()), {})

    async def test_cleanup_stops_at_resume_dialog_without_dismiss_or_retry(self):
        marker = self.preview_receipt()
        self.screen.tree.side_effect = [EDITOR, IMAGE, DIALOG]
        self.assertFalse((await self.cleanup())['cleaned'])
        self.assertFalse((await self.cleanup())['cleaned'])
        self.assertEqual(self.back.await_count, 2)
        self.screen.dispatch.assert_not_awaited()
        self.assertTrue(json.loads(marker.read_text()))

    async def test_cleanup_rejects_other_display_or_control_epoch(self):
        self.preview_receipt()
        self.screen.display = 5
        with self.assertRaises(PermissionError):
            await self.cleanup()
        self.screen.display = 4
        self.screen.tree.return_value = dict(EDITOR, control_epoch=1)
        self.assertFalse((await self.cleanup())['cleaned'])
        self.back.assert_not_awaited()
        self.screen.dispatch.assert_not_awaited()
