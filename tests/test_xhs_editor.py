"""Replay device-a's collapsed editor. Revealed title/strip and transition are synthetic."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mopu import xhs_editor
from mopu.multiscreen_publish import PublishOps, text_digest
from mopu.publish_gallery import UNCONFIRMED_ACTION, XHS, XHS_ID
from mopu.publish_materials import import_folder
from mopu.publish_recipes import locate, recipe
from mopu.publish_session import ReviewSession
from mopu.publish_worker import _drive


FIXTURE = Path(__file__).parent / 'fixtures/xhs-editor-collapsed-device-a-1202.json'
TITLE = '定稿标题'
TITLE_ID = 'syntheticTitle'
BODY = '先做验证，再报告。' * 40
MEDIA = [{'name': f'{i}.png'} for i in range(6)]


def node(index, view=None, bounds=(0, 75, 720, 1100), **fields):
    return dict(node=index, view=XHS_ID + view if view else None, bounds=list(bounds), package=XHS,
                enabled=True, visible=True, password=False, clickable=False) | fields


def collapsed():
    captured = json.loads(FIXTURE.read_text())['nodes']
    return [{'visible': True, 'password': False, 'package': XHS, **n} for n in captured]


def revealed(count=6, *, title=TITLE, body=BODY, virtual=True):
    nodes = collapsed()
    nodes[-1].update(text=body, bounds=[0, 245, 720, 1125])
    nodes += [node(30, TITLE_ID, (0, 195, 720, 245), text=title, editable=True),
              node(31, 'syntheticRow', (0, 75, 720, 195), scrollable=virtual,
                   **{'class': 'androidx.recyclerview.widget.RecyclerView'})]
    nodes += [node(40+i, 'syntheticPhoto', (i*90, 83, i*90+80, 183),
                   description=f'图片 {i+1}' + (f'/{count}' if virtual else ''),
                   **{'class': 'android.widget.ImageView'}) for i in range(count)]
    return nodes


def view(nodes, index):
    return next(n for n in nodes if n['node'] == index)


class XhsRecognition(unittest.TestCase):
    def test_captured_frame_identifies_editor_body_outer_scroll_and_note_button(self):
        nodes = collapsed()
        self.assertTrue(xhs_editor.capa_layout(nodes))
        self.assertEqual(xhs_editor.outer_scroll(nodes)['node'], 12)
        title, body = xhs_editor.editor_fields(nodes)
        self.assertIsNone(title)
        self.assertEqual(body['node'], 27)
        self.assertIsNone(xhs_editor.photo_count(nodes, body))
        submit = next(s for s in recipe('xhs')['steps'] if s['kind'] == 'submit')
        self.assertEqual(locate(nodes, submit)['node'], 19)
        self.assertEqual(xhs_editor.submit_target(nodes)['node'], 19)
        view(nodes, 19)['text'] = '发布笔记'
        self.assertEqual(xhs_editor.submit_target(nodes)['node'], 19)
        self.assertIsNone(xhs_editor.submit_target([view(nodes, 18), view(nodes, 21)]))

    def test_strip_requires_distinct_ordered_thumbnails_and_proof_of_total(self):
        for virtual in (True, False):
            nodes = revealed(virtual=virtual)
            self.assertEqual(xhs_editor.photo_count(nodes, view(nodes, 30)), 6)
        for change in ('clipped', 'duplicate', 'wrong_order', 'virtual_without_totals', 'wrong_class',
                       'different_package', 'two_rows'):
            with self.subTest(change=change):
                nodes = revealed()
                if change == 'clipped':
                    view(nodes, 45)['visible'] = False
                if change == 'duplicate':
                    nodes.append({**view(nodes, 45), 'node': 90})
                if change == 'wrong_order':
                    view(nodes, 44)['description'] = '照片 6/6'
                if change == 'virtual_without_totals':
                    for n in nodes:
                        if n.get('description', '').startswith('图片'):
                            n['description'] = n['description'].split('/')[0]
                if change == 'wrong_class':
                    view(nodes, 45)['class'] = 'android.widget.TextView'
                if change == 'different_package':
                    view(nodes, 45)['package'] = 'another.app'
                if change == 'two_rows':
                    nodes.append({**view(nodes, 31), 'node': 99})
                self.assertIsNone(xhs_editor.photo_count(nodes, view(nodes, 30)))


class XhsBroker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.nodes, self.epoch = collapsed(), 0
        self.screen = SimpleNamespace(display=5, spec={'package': XHS}, tree=AsyncMock(side_effect=self.tree),
                                      visible_text=AsyncMock(return_value=''), ensure_live=AsyncMock(),
                                      dispatch=AsyncMock(return_value={'dispatched': True}))
        self.task = {'id': 'task'}
        self.job = {'id': 'job', 'kind': 'publish', 'agent': 'worker', 'task_id': 'task',
                    '_profile_grant': 'grant', '_picked_media': [i['name'] for i in MEDIA],
                    '_approved_review': {'job_id': 'review-job', 'version_id': 'v3'}}
        self.importer = SimpleNamespace(data={}, verify_set=Mock())
        self.job['_backend'] = SimpleNamespace(screen_for=lambda route: self.screen, materials=self.importer)
        self.grant = {'grant_key': 'grant', 'job_id': 'job', 'task_id': 'task', 'route': 'xhs',
                      'display': 5, 'title': TITLE, 'body': BODY, 'title_sha256': text_digest(TITLE),
                      'body_sha256': text_digest(BODY), 'selected_materials': MEDIA, 'mode': 'publish'}
        self.console = SimpleNamespace(state_dir=self.state, queue=Mock(generation=1),
                                       observations=SimpleNamespace(record=Mock(return_value={'id': 'fresh'}),
                                                                    records={'fresh': {}}))
        self.ops = PublishOps(SimpleNamespace(c=self.console, guard=Mock(), jobs={'job': self.job},
                                             grants=SimpleNamespace(get=lambda key: self.grant)))
        patcher = patch('mopu.multiscreen_publish.asyncio.sleep', new_callable=AsyncMock)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def tree(self):
        return {'nodes': self.nodes, 'snapshot': 'snap', 'display': 5, 'control_epoch': self.epoch}

    async def call(self, op, **payload):
        return await getattr(self.ops, op)({'job_id': 'job', 'platform': 'xhs', 'grant_key': 'grant'} | payload,
                                           self.task, 'worker', 'token')

    async def step(self, action, index, **payload):
        return await self.call('step', action=action, node=index, observed_target=view(self.nodes, index), **payload)

    def filled(self, count=6):
        self.nodes = revealed(count)
        self.job['_xhs_title_control'] = ('grant', 5, 0, XHS_ID + TITLE_ID)

    async def test_unconfirmed_inner_is_not_dispatched_outer_is_snapshot_bound_and_checks_readback(self):
        result = await self.step('scroll_backward', 25)
        self.assertEqual(result['reason'], 'xhs_editor_outer_scroll_required')
        self.screen.dispatch.assert_not_awaited()
        old_outer = view(self.nodes, 12)

        async def negative_ack(*args, **kwargs):
            self.nodes = revealed(title='添加标题', body=BODY)
            raise RuntimeError(UNCONFIRMED_ACTION)

        self.screen.dispatch.side_effect = negative_ack
        result = await self.step('scroll_backward', 12)
        self.assertTrue(result['verified'])
        self.assertTrue(result['title_control_visible'])
        self.assertTrue(result['photo_strip_visible'])
        self.screen.dispatch.assert_awaited_once_with('scroll_backward', old_outer, snapshot='snap')

    async def test_scroll_with_ack_but_no_new_controls_is_failure_and_never_retried(self):
        result = await self.step('scroll_backward', 12)
        self.assertFalse(result['verified'])
        self.assertTrue(result['dispatched'])
        self.assertEqual(result['reason'], 'xhs_editor_scroll_did_not_reveal_controls')
        self.assertTrue(result['visible_nodes'])
        self.screen.dispatch.assert_awaited_once()

    async def test_new_editor_learns_title_control_from_hint_before_writing(self):
        self.nodes = revealed(title='添加标题')
        await self.step('text', 30, field='title', value=TITLE)
        self.screen.dispatch.assert_awaited_once_with('text', view(self.nodes, 30), TITLE, snapshot='snap')
        view(self.nodes, 30)['text'] = TITLE
        result = await self.call('compose')
        self.assertTrue(result['preview_verified'], result)
        self.assertEqual(result['visible_photos'], 6)
        self.assertEqual(result['body_sha256'], text_digest(BODY))
        self.epoch += 1
        self.assertFalse((await self.call('compose'))['title_visible'])

    async def test_topic_links_are_required_on_the_final_compose_readback(self):
        self.filled()
        approved = BODY + '\n\n#AI #工作节奏'
        self.grant.update(body=approved, body_sha256=text_digest(approved))
        body = next(n for n in self.nodes if n.get('view') == XHS_ID+'postNoteEditContentView')
        body['text'] = approved
        for ranges, ok in [([], False),
                           ([[approved.index('#AI'),approved.index('#AI')+3],
                             [approved.index('#工作节奏'),len(approved)]], True),
                           ([], False)]:
            body['clickable_ranges'] = ranges
            result = await self.call('compose')
            self.assertEqual(result['preview_verified'],ok)
            self.assertEqual('_compose' in self.job,ok)
        self.screen.dispatch.assert_not_awaited()

    async def test_unidentified_title_resource_fails_before_writing_with_nodes(self):
        self.nodes = revealed(title='添加标题')
        view(self.nodes, 30)['view'] = None
        result = await self.step('text', 30, field='title', value=TITLE)
        self.assertEqual(result['reason'], 'xhs_editor_title_resource_unconfirmed')
        self.assertTrue(result['visible_nodes'])
        self.screen.dispatch.assert_not_awaited()

    async def test_body_must_match_full_raw_value_and_not_a_duplicate_label(self):
        self.filled()
        view(self.nodes, 27)['text'] = BODY[:240]
        self.nodes.append(node(99, 'unrelated', text=BODY))
        result = await self.call('compose')
        self.assertFalse(result['body_visible'])
        self.assertTrue(result['title_visible'])
        self.assertEqual(result['visible_photos'], 6)
        self.assertNotIn('_compose', self.job)

    async def test_count_not_guessed_from_picks_and_wrong_count_blocks(self):
        self.nodes = collapsed()
        missing = await self.call('compose')
        self.assertIsNone(missing['visible_photos'])
        self.assertIn('xhs_editor_photo_strip_unrecognized', missing['reasons'])
        self.assertTrue(missing['visible_nodes'])
        self.filled(5)
        wrong = await self.call('compose')
        self.assertEqual(wrong['visible_photos'], 5)
        self.assertEqual(wrong['reason'], 'xhs_editor_photo_count_mismatch')
        with self.assertRaisesRegex(PermissionError, '图片条数量'):
            await self.step('click', 19, send_key='xhs-v3-review-job')
        self.screen.dispatch.assert_not_awaited()
        self.console.queue.begin_delivery.assert_not_called()

    async def test_new_button_cannot_submit_in_draft_or_signed_preview_even_via_click(self):
        for flavor in ('draft_grant', 'draft_mode', 'preview_intent'):
            with self.subTest(flavor=flavor):
                self.grant['mode'] = 'draft' if flavor == 'draft_grant' else 'publish'
                self.job['_approved_review']['intent'] = 'preview' if flavor == 'preview_intent' else 'publish'
                with self.assertRaisesRegex(PermissionError, '预览任务'):
                    await self.step('click', 19, mode='draft' if flavor == 'draft_mode' else 'publish')
        self.screen.dispatch.assert_not_awaited()
        self.console.queue.begin_delivery.assert_not_called()

    async def test_daily_parent_and_children_cannot_be_clicked_even_with_send_key(self):
        view(self.nodes, 18)['text'] = '发笔记'  # ID disallows even a misleading label.
        for index in (18, 21, 22):
            with self.assertRaisesRegex(PermissionError, '发日常'):
                await self.step('click', index, send_key='xhs-v3-review-job')
        self.screen.dispatch.assert_not_awaited()

    async def test_authorized_jobs_and_ledger_still_gate_one_snapshot_bound_note_click(self):
        self.filled()
        scope = self.state / 'review-publisher.enabled'
        scope.write_text(json.dumps({'authorized_jobs': {'xhs': 'some-other-job'}}))
        with self.assertRaisesRegex(PermissionError, '允许发送'):
            await self.step('click', 19, send_key='xhs-v3-review-job')
        self.console.queue.begin_delivery.assert_not_called()
        self.screen.dispatch.assert_not_awaited()
        scope.write_text(json.dumps({'authorized_jobs': {'xhs': 'review-job'}}))
        from mopu.publish_recipes import recipe, record_pairing
        self.job['_app_versions'] = {'xhs':'9.8.7'}
        self.job['_recipes'] = {'xhs':record_pairing(self.state/'recipes','xhs','9.8.7',recipe('xhs'))}
        self.job['_backend'].read_app_version = AsyncMock(return_value='9.8.7')
        def begin(task, key, display):
            task['deliveries'] = [{'key':key, 'outcome':'uncertain', 'display':display}]
        self.console.queue.begin_delivery.side_effect = begin
        async def dispatch(*args, before_dispatch, **kw):
            before_dispatch()
            return {'dispatched': True}
        self.screen.dispatch.side_effect = dispatch
        result = await self.step('click', 19, send_key='xhs-v3-review-job')
        self.assertEqual(result['pending_delivery'], 'xhs-v3-review-job')
        args, kw = self.screen.dispatch.await_args
        self.assertEqual(args, ('click', view(self.nodes, 19), ''))
        self.assertEqual(kw['snapshot'], 'snap')
        self.assertTrue(callable(kw['before_dispatch']))
        self.console.queue.begin_delivery.assert_called_once()
        with self.assertRaisesRegex(PermissionError, '已递交'):
            await self.step('click', 19, send_key='xhs-v3-review-job')

    async def test_assistant_sees_scroll_and_submit_failure_nodes_without_marking_attempt(self):
        session = ReviewSession({'platform': 'xhs', 'job_id': 'review-job', 'version_id': 'v3',
                                 'title': TITLE, 'body': BODY, 'account': '本人', 'images': MEDIA}, self.call)
        obs = await session.command({'operation': 'observe'})
        scroll = await session.command({'operation': 'scroll_backward', 'node': 12,
                                        'observation': obs['observation']['id']})
        self.assertFalse(scroll['verified'])
        self.assertTrue(scroll['visible_nodes'])
        obs = await session.command({'operation': 'observe'})
        result = await session.command({'operation': 'submit', 'node': 19,
                                        'observation': obs['observation']['id']})
        self.assertFalse(result['preview_verified'])
        self.assertTrue(result['visible_nodes'])
        self.assertFalse(session.attempted)

    def album(self, label='下一步（6）'):
        folder = import_folder('job', 'xhs')
        self.job['_xhs_album'] = ('grant', 5, 0, folder)
        return [node(10, 'albumPopLayout', (0, 0, 700, 100), clickable=True),
                node(11, 'albumNameTv', (0, 0, 600, 100), text=folder),
                node(15, 'mediaRv', scrollable=True),
                node(13, 'syntheticNext', text=label, clickable=True)]

    async def test_counted_album_next_checks_current_scope_and_verified_picks(self):
        for label in ('下一步（5）', '下一步（6）'):
            self.nodes = self.album(label)
            self.job['_uncertain_photo_selection'] = '5.png' if label.endswith('6）') else None
            with self.assertRaisesRegex(PermissionError, '相册和选图'):
                await self.step('click', 13)
        self.screen.dispatch.assert_not_awaited()
        self.job.pop('_uncertain_photo_selection')
        result = await self.step('click', 13)
        self.assertTrue(result['dispatched'])
        self.screen.dispatch.assert_awaited_once_with('click', view(self.nodes, 13), '', snapshot='snap')

    async def drive(self, *, editor_count=6, scroll_works=True):
        self.nodes = [node(1, 'index_home', (0, 900, 100, 1000), clickable=True),
                      node(2, 'index_me', (100, 900, 200, 1000), text='我', clickable=True),
                      node(3, 'index_post', (200, 900, 300, 1000), description='发布', clickable=True)]
        expanded = False
        wrote_title = False
        wrote_body = False
        self.actions = []

        async def dispatch(action, target, value='', **kwargs):
            nonlocal expanded, wrote_title, wrote_body
            index = target['node']
            self.actions.append((action, index))
            if (action, index) == ('click', 3):
                self.nodes = self.album()
            elif (action, index) == ('click', 13):
                self.nodes = [node(32, text='滤镜'), node(33, text='下一步', clickable=True)]
            elif (action, index) == ('click', 33):
                self.nodes = collapsed() + [node(34, 'text_refuse', text='取消', clickable=True)]
            elif (action, index) == ('click', 34):
                self.nodes = collapsed()
            elif action == 'scroll_backward':
                self.assertEqual(index, 12)
                if scroll_works:
                    expanded = True
                    self.nodes = revealed(editor_count, title=TITLE if wrote_title else '添加标题',
                                          body=BODY if wrote_body else '添加正文')
            elif (action, index) == ('text', 30):
                self.assertTrue(expanded)
                wrote_title = True
                view(self.nodes, 30)['text'] = value
            elif (action, index) == ('text', 27):
                self.assertTrue(wrote_title)
                wrote_body = True
                self.nodes = collapsed()  # simulate focus pushing the title/strip out of view
                view(self.nodes, 27)['text'] = value
            else:
                self.assertEqual((action, index), ('click', 2))
            return {'dispatched': True}

        async def call(op, **payload):
            if op in ('check_profile', 'import_materials'):
                return {'confirmed': True, 'imported': MEDIA}
            if op == 'pick_material':
                self.assertEqual(payload['name'], MEDIA[self.picks]['name'])
                self.picks += 1
                return {'verified': True, 'count': self.picks, 'name': payload['name']}
            return await self.call(op, **payload)

        self.picks = 0
        self.screen.dispatch.side_effect = dispatch
        return await _drive(None, 'worker', 'job', 'xhs', self.grant,
                            {'title': TITLE, 'body': BODY, 'images': MEDIA}, call, mode='draft')

    async def test_drive_reuses_broker_from_album_through_reveal_and_six_photo_readback(self):
        result = await self.drive()
        self.assertEqual((result['status'], result['evidence']['visible_photos']), ('preview', 6), result)
        self.assertEqual(self.picks, 6)
        self.assertEqual(self.actions, [('click', 2), ('click', 3), ('click', 13), ('click', 33), ('click', 34),
                                        ('scroll_backward', 12), ('text', 30), ('text', 27), ('scroll_backward', 12)])
        self.console.queue.begin_delivery.assert_not_called()

    async def test_drive_stops_with_nodes_when_scroll_cannot_reveal_title(self):
        result = await self.drive(scroll_works=False)
        self.assertEqual((result['status'], result['step'], result['reason']),
                         ('failed', 'title', 'xhs_editor_scroll_did_not_reveal_controls'))
        self.assertTrue(result['visible_nodes'])
        self.assertEqual(self.actions[-1], ('scroll_backward', 12))
        self.assertFalse(any(action == 'text' for action, _ in self.actions))
