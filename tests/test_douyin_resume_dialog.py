"""Offline broker and worker regressions using device-a probe 5 and 7 nodes."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mopu.multiscreen_publish import (
    PublishBackend, PublishOps, PublishScreen, ROUTES, UnconfirmedAction, text_digest,
)
from mopu.publish_recipes import control, popup
from mopu.publish_worker import _drive
from mopu.tasks import atomic

PACKAGE = ROUTES['douyin']['package']
PERSISTED = 'douyin_resume_dialog_persisted'
UNCONFIRMED = 'douyin_resume_close_unconfirmed'


def fixture(name):
    rows = json.loads((Path(__file__).parent / 'fixtures' / f'{name}-device-a-3171.json').read_text())
    # Probe diagnostics omit bridge fields. The nodes came from visible_nodes.
    return [dict(n, package=PACKAGE, visible=True, enabled=True, password=False) for n in rows]


def frame(nodes, snapshot='dialog'):
    return dict(nodes=nodes, snapshot=snapshot)


PROFILE = dict(node=40, package=PACKAGE, visible=True, enabled=True, clickable=True, text='我')
HOME = frame([PROFILE], 'home')


class DouyinResumeDialog(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.job = dict(id='j', kind='publish', agent='worker', task_id='t',
                        _app_versions={'douyin': '31.7.1'})
        self.task = dict(id='t')
        grant = dict(job_id='j', task_id='t', mode='draft')
        manager = SimpleNamespace(jobs={'j': self.job}, grants=Mock(get=Mock(return_value=grant)), guard=Mock())
        manager.c = SimpleNamespace(state_dir=self.state, multiscreen_jobs=manager)
        self.backend = PublishBackend(manager.c, self.job, Mock())
        self.screen = PublishScreen(self.backend, 'douyin', 0)
        self.screen.display = 4
        for method in ('ensure_live', 'launch', 'tree', 'dispatch', 'check_primary_unchanged'):
            setattr(self.screen, method, AsyncMock())
        self.backend.routes['douyin'] = dict(screen=self.screen, component='fixture')
        self.backend.read_app_version = AsyncMock(return_value='31.7.1')
        self.ops = PublishOps(manager)
        self.rows = fixture('douyin-resume-dialog')
        self.close = self.rows[10]
        sleeping = patch('asyncio.sleep', AsyncMock())
        sleeping.start()
        self.addCleanup(sleeping.stop)

    async def step(self, node, **kwargs):
        return await self.ops.step(dict(job_id='j', platform='douyin', grant_key='g',
                                        action='click', mode='draft', node=node['node'], **kwargs),
                                   self.task, 'worker', 'token')

    async def test_startup_closes_only_cancel_parent_in_publish_and_preview(self):
        for mode in ('publish', 'draft'):
            with self.subTest(mode=mode):
                self.job.pop('_douyin_resume_close_attempted', None)
                self.screen.dispatch.reset_mock()
                self.screen.tree.side_effect = [frame(self.rows), HOME]
                opened = await self.backend.open_route('douyin', mode)
                self.assertTrue(opened['opened'])
                self.assertEqual(opened['tree_digest'], 'home')
                self.screen.dispatch.assert_awaited_once_with('click', self.close, snapshot='dialog')
        self.assertIn('douyin', self.job['_clean_start'])

    async def test_startup_blocks_ambiguous_or_missing_cancel_parent_without_input(self):
        for rows in (
            self.rows + [dict(self.close, node=99, bounds=[740, 690, 875, 815])],
            [n for n in self.rows if n != self.close],
            [dict(n, bounds=self.rows[0]['bounds']) if n == self.close else n for n in self.rows],
            self.rows + [dict(self.rows[16], node=99)],
        ):
            for mode in ('publish', 'draft'):
                with self.subTest(mode=mode, nodes=len(rows)):
                    self.screen.tree.side_effect = [frame(rows)]
                    opened = await self.backend.open_route('douyin', mode)
                    self.assertEqual(opened['blocked'], UNCONFIRMED)
        self.screen.dispatch.assert_not_awaited()
        self.assertNotIn('douyin', self.job.get('_clean_start', ()))

    async def test_startup_unchanged_without_dialog(self):
        self.screen.tree.return_value = HOME
        for mode in ('publish', 'draft'):
            opened = await self.backend.open_route('douyin', mode)
            self.assertTrue(opened['opened'])
            self.assertEqual(opened['tree_digest'], 'home')
        self.screen.dispatch.assert_not_awaited()

    async def test_broker_requires_fresh_exact_cancel_and_refuses_both_old_draft_actions(self):
        self.screen.tree.return_value = frame(self.rows)
        for target in (self.rows[13], self.rows[15], self.rows[16], self.close):
            with self.assertRaises(PermissionError):
                await self.step(target, **({'observed_target': target} if target != self.close else {}))
        with self.assertRaises(ValueError):
            await self.step(self.close, observed_target=dict(self.close, bounds=[0, 0, 1, 1]))
        with self.assertRaises(PermissionError):
            await self.step(self.close, observed_target=self.close, send_key='no')
        self.screen.dispatch.assert_not_awaited()
        self.screen.tree.side_effect = [frame(self.rows), HOME]
        result = await self.step(self.close, observed_target=self.close)
        self.assertTrue(result['dispatched'])
        self.assertEqual(result['snapshot'], 'home')
        self.screen.dispatch.assert_awaited_once_with('click', self.close, snapshot='dialog')

    async def test_persistent_dialog_is_not_clicked_again_across_open_and_step(self):
        self.screen.tree.return_value = frame(self.rows)
        self.assertEqual((await self.backend.open_route('douyin', 'draft'))['blocked'], PERSISTED)
        self.assertEqual(self.screen.tree.await_count, 2)
        self.assertEqual((await self.step(self.close, observed_target=self.close))['blocked'], PERSISTED)
        self.screen.dispatch.assert_awaited_once_with('click', self.close, snapshot='dialog')

    async def test_unconfirmed_click_is_read_back_and_not_replayed(self):
        self.screen.tree.return_value = frame(self.rows)
        self.screen.dispatch.side_effect = UnconfirmedAction('fixture')
        self.assertEqual((await self.step(self.close, observed_target=self.close))['blocked'], UNCONFIRMED)
        self.assertEqual(self.screen.tree.await_count, 2)
        self.assertEqual((await self.step(self.close, observed_target=self.close))['blocked'], PERSISTED)
        self.screen.dispatch.assert_awaited_once()

    def test_clickable_cancel_targets_itself_and_foreign_modal_takes_priority(self):
        rows = self.rows[:-1] + [dict(self.rows[-1], clickable=True)]
        self.assertEqual(popup(rows, 'douyin')[1], rows[-1])
        permission = dict(visible=True, package='com.android.permissioncontroller')
        self.assertEqual(popup(rows + [permission], 'douyin'), ('unknown', None))
        self.assertEqual(popup(rows, 'douyin', post_send=True), ('unknown', None))

    async def test_worker_late_popup_closes_once_or_blocks(self):
        ambiguous = frame(self.rows + [dict(self.close, node=99)])
        for frames, clicks, reason in (
            ([frame(self.rows), HOME], [self.close, PROFILE], 'profile_tab_not_dispatched'),
            ([ambiguous], [], UNCONFIRMED),
            ([frame(self.rows), frame(self.rows)], [self.close], PERSISTED),
            ([HOME], [PROFILE], 'profile_tab_not_dispatched'),
        ):
            observed = iter(frames)
            actual = []

            async def call(op, **payload):
                if op == 'observe':
                    return next(observed)
                self.assertEqual(op, 'step')
                actual.append(payload['observed_target'])
                self.assertEqual(actual[-1]['node'], payload['node'])
                self.assertNotIn('send_key', payload)
                return {'dispatched': actual[-1] == self.close}

            result = await _drive(None, 'worker', 'j', 'douyin', {'grant_key': 'g'},
                                  {'images': []}, call, mode='draft')
            self.assertEqual(result['status'], 'blocked')
            self.assertEqual(result['reason'], reason)
            self.assertEqual(actual, clicks)

    def caption_editor(self):
        title = dict(PROFILE, text='fixture title', view=control('douyin', 'et_title_editor'), editable=True)
        body = dict(title, node=41, text='fixture body', view=control('douyin', 'edt_content_editor'))
        submit = dict(PROFILE, node=42, text='发作品', view=control('douyin', 'publish_container'))
        self.marker = self.state / 'last-preview-douyin.json'
        atomic(self.marker, dict(app_version='31.7.1', title_sha256=text_digest(title['text']),
                                 body_sha256=text_digest(body['text'])))
        return frame([title, body, submit], 'caption')

    def preview_receipt(self):
        self.job['_approved_review'] = {'intent': 'preview'}
        self.job['_compose'] = self.task['preview_receipt'] = dict(
            preview_verified=True, route='douyin', display=4, grant_key='g', observation_id='o')

    async def test_preview_cleanup_backs_out_of_observed_image_editor_and_discards(self):
        self.preview_receipt()
        image = frame(fixture('douyin-preview-back'), 'image')
        prompt = frame(fixture('douyin-preview-discard') + image['nodes'], 'discard')
        discard = next(n for n in prompt['nodes'] if n.get('description') == '不保存返回')
        self.screen.tree.side_effect = [self.caption_editor(), image, image, prompt, HOME]
        with patch('mopu.multiscreen_touch.dispatch', AsyncMock()) as back:
            result = await self.ops.cleanup_preview(dict(job_id='j', platform='douyin', grant_key='g'),
                                                    self.task, 'worker', 'token')
        self.assertTrue(result['cleaned'])
        self.assertEqual([c.args[-1] for c in back.await_args_list], ['back', 'back'])
        self.screen.dispatch.assert_awaited_once_with('click', discard, snapshot='discard')
        self.assertEqual(json.loads(self.marker.read_text()), {})

    async def test_preview_cleanup_never_backs_out_of_unproven_or_unchanged_state_again(self):
        image = frame(fixture('douyin-preview-back'), 'image')
        caption = self.caption_editor()
        with patch('mopu.multiscreen_touch.dispatch', AsyncMock()) as back:
            _, reason = await self.backend.clean_previous_preview(self.screen, image)
            self.assertEqual(reason, 'previous_editor_cleanup_unconfirmed')
            back.assert_not_awaited()
            self.screen.tree.return_value = image
            _, reason = await self.backend.clean_previous_preview(self.screen, caption)
            self.assertEqual(reason, 'previous_editor_cleanup_unconfirmed')
            self.assertEqual([c.args[-1] for c in back.await_args_list], ['back', 'back'])
        self.screen.dispatch.assert_not_awaited()
        self.assertTrue(json.loads(self.marker.read_text()))

    async def test_preview_cleanup_needs_home_even_if_editor_is_already_absent(self):
        self.preview_receipt()
        self.screen.tree.return_value = frame([])
        result = await self.ops.cleanup_preview(dict(job_id='j', platform='douyin', grant_key='g'),
                                                self.task, 'worker', 'token')
        self.assertEqual(result['reason'], 'previous_editor_cleanup_unconfirmed')
        self.assertFalse(result['cleaned'])
        self.screen.dispatch.assert_not_awaited()
