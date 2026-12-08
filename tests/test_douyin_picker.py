"""Offline device-a accessibility fixtures reconstructed from the 12/02 capture."""
import hashlib
import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image, ImageDraw

from mopu import publish_materials
from mopu.multiscreen_publish import PublishOps
from mopu.publish_gallery import DOUYIN, douyin_album_next, pick_visible_image
from mopu.publish_materials import MaterialImport, import_folder
from mopu.publish_recipes import locate_profile_tab
from mopu.publish_session import ReviewSession
from mopu.publish_worker import _drive


def node(index, bounds, *, view=None, **fields):
    return dict(node=index, bounds=list(bounds), package=DOUYIN, view=view,
                visible=True, enabled=True, clickable=False, password=False,
                text='null', description='null') | fields


def profile_nodes():
    return [
        node(12, (576, 1192, 720, 1280), clickable=True),
        node(13, (629, 1210, 668, 1248), view=DOUYIN + ':id/n6t',
             text='我', description='我，按钮'),
    ]


def cell(offset=0, index=0, ids=('root_view', 'irs', 'd+4', 'fs=')):
    full = (offset, 322, offset + 238, 560)
    fields = [(full, {'clickable': True}), (full, {}),
              ((offset + 119, 322, offset + 238, 441), {'clickable': True}),
              ((offset + 189, 330, offset + 229, 370), {'description': ', 未选中'})]
    return [node(index + i, box, view=DOUYIN + ':id/' + ids[i], **extra)
            for i, (box, extra) in enumerate(fields)]


class DouyinProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.nodes = profile_nodes()
        self.on_profile = False
        self.task = {'id': 'task'}
        self.job = {'id': 'job', 'kind': 'publish', 'task_id': 'task', 'agent': 'worker'}
        self.grant = {'grant_key': 'grant', 'account': '示例账号', 'mode': 'draft',
                      'job_id': 'job', 'task_id': 'task'}
        self.screen = SimpleNamespace(display=4, spec={'package': DOUYIN}, ensure_live=AsyncMock(),
                                      tree=AsyncMock(side_effect=self.tree), visible_text=AsyncMock(return_value=''),
                                      dispatch=AsyncMock(side_effect=self.dispatch))
        self.job['_backend'] = SimpleNamespace(screen_for=lambda route: self.screen)
        ops = PublishOps(SimpleNamespace(c=object(), guard=Mock(), jobs={'job': self.job},
                                         grants=SimpleNamespace(get=lambda key: self.grant)))
        ops._fresh_observation = Mock(return_value=({'id': 'seen'}, {}))
        self.ops = ops
        self.calls = []

    async def tree(self):
        nodes = self.nodes
        if self.on_profile:
            nodes = [node(1, (0, 0, 60, 60), text='示例账号'),
                     node(2, (60, 0, 120, 60), text='编辑资料')]
        return {'snapshot': 'profile' if self.on_profile else 'feed', 'nodes': nodes}

    async def dispatch(self, action, target, value):
        self.on_profile = target == self.nodes[1]
        return {'dispatched': self.on_profile}

    async def call(self, operation, **payload):
        self.calls.append(operation)
        if operation == 'import_materials':
            self.assertEqual(self.job['_profile_grant'], 'grant')
            return {}
        return await getattr(self.ops, operation)(
            dict(job_id='job', platform='douyin', grant_key='grant', mode='draft') | payload,
            self.task, 'worker', 'token')

    async def test_auto_clicks_labelled_child_before_check_profile(self):
        # The bridge also emits "null" in text when only content description is set.
        self.nodes[1]['text'] = 'null'
        with patch('mopu.multiscreen_publish.asyncio.sleep', new_callable=AsyncMock):
            result = await _drive(None, 'worker', 'job', 'douyin', self.grant, {'images': []},
                                  self.call, mode='draft')
        self.assertEqual(result['step'], 'create')
        self.assertEqual(self.calls[:4], ['observe', 'step', 'check_profile', 'import_materials'])
        self.screen.dispatch.assert_awaited_once_with('click', self.nodes[1], '')

    async def test_assistant_click_then_check_profile(self):
        session = ReviewSession(dict(platform='douyin', account='示例账号', images=[], job_id='signed',
                                     preview_only=True), self.call)
        with patch('mopu.multiscreen_publish.asyncio.sleep', new_callable=AsyncMock):
            observation = await session.command({'operation': 'observe'})
            await session.command({'operation': 'click', 'observation': observation['observation']['id'],
                                   'node': self.nodes[1]['node']})
            self.assertTrue((await session.command({'operation': 'check_profile'}))['confirmed'])

    async def test_review_click_requires_fresh_visible_owner_header(self):
        self.job['_approved_review'] = {'review_document_id': 'fixture', 'review_account_id': 'target'}
        name = node(1, (2, 2, 80, 24), view=DOUYIN + ':id/jdn', text='示例账号')
        handle = node(2, (2, 26, 90, 48), view=DOUYIN + ':id/p6_', text='抖音号：target')
        edit = node(3, (2, 50, 80, 70), text='编辑主页')
        self.screen.tree = AsyncMock()
        for nodes, expected in [([name, edit, handle], True), ([name, edit, handle | {'visible': False}], False),
                                ([name, edit, handle | {'package': 'foreign.app'}], False),
                                ([name, handle], False), ([name, edit, handle], True)]:
            self.screen.tree.return_value = {'nodes': nodes}
            self.assertEqual((await self.call('check_profile'))['confirmed'], expected)
            self.assertEqual(self.job.get('_profile_account_id'), 'target' if expected else None)
        self.screen.tree.side_effect = RuntimeError('read failed')
        with self.assertRaises(RuntimeError):
            await self.call('check_profile')
        self.assertNotIn('_profile_grant', self.job)
        self.assertNotIn('_profile_account_id', self.job)

    async def test_worker_stops_before_identity_read_if_navigation_was_held(self):
        async def held(op, **args):
            if op == 'step':
                return {'dispatched': False, 'blocked': 'captcha_or_risk'}
            self.assertEqual(op, 'observe')
            return await self.call(op, **args)
        result = await _drive(None, 'worker', 'job', 'douyin', self.grant, {'images': []}, held, mode='draft')
        self.assertEqual(result['reason'], 'profile_tab_not_dispatched')

    async def test_ambiguous_profile_stops_auto_and_broker_without_click(self):
        self.nodes.append(node(21, (500, 200, 600, 280), clickable=True, text='我'))
        result = await _drive(None, 'worker', 'job', 'douyin', self.grant, {'images': []},
                              self.call, mode='draft')
        self.assertEqual(result['reason'], 'profile_tab_ambiguous')
        with self.assertRaisesRegex(ValueError, 'profile_tab_ambiguous'):
            await self.call('step', action='click', node=13, observed_target=self.nodes[1])
        self.screen.dispatch.assert_not_awaited()

    def test_child_outside_button_is_not_a_profile_tab(self):
        self.nodes[1]['bounds'] = [200, 210, 250, 260]
        self.assertEqual(locate_profile_tab(self.nodes, 'douyin'), (None, 'profile_tab_missing'))


class DouyinGalleryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.frame, self.reference = root / 'grid.png', root / 'signed.png'
        self.photo = Image.new('RGB', (238, 238), 'white')
        ImageDraw.Draw(self.photo).rectangle((25, 60, 130, 190), fill='navy')
        self.photo.save(self.reference)
        self.grid = Image.new('RGB', (720, 1280), 'red')
        self.grid.paste(self.photo, (0, 322))
        self.grid.save(self.frame)

    async def pick(self, before, after, order=2, *, stable=True):
        trees = [{'snapshot': 'before', 'nodes': before},
                 {'snapshot': 'before' if stable else 'changed', 'nodes': before}]
        screen = SimpleNamespace(tree=AsyncMock(side_effect=trees + [{'nodes': after}] * 5),
                                 dispatch=AsyncMock())
        with (patch('mopu.publish_gallery.fresh_frame', return_value=self.frame),
              patch('asyncio.sleep', new_callable=AsyncMock)):
            result = await pick_visible_image(screen, DOUYIN, 'signed.png', self.reference, order, Mock())
        return result, screen.dispatch

    async def test_chooses_checkbox_with_renamed_resource_ids_and_reads_badge(self):
        for ids in [('root_view', 'irs', 'd+4', 'fs='), ('q', 'w', 'e', 'r')]:
            for change in [{'description': ', 已选中'}, {'text': '2', 'description': 'null'}]:
                with self.subTest(ids=ids, change=change):
                    cells = cell(ids=ids) + cell(240, 4, ids)
                    after = [n | change if n is cells[3] else n for n in cells]
                    result, dispatch = await self.pick(cells, after)
                    self.assertEqual(result, {'verified': True, 'name': 'signed.png', 'count': 2})
                    dispatch.assert_awaited_once_with('click', cells[2])

    async def test_wrong_number_or_other_cell_state_is_not_readback(self):
        cells = cell() + cell(240, 4)
        for index, state in [(3, {'text': '1', 'description': '已选中'}),
                             (7, {'description': '已选中'}),
                             (1, {'text': '2', 'selected': True})]:
            with self.subTest(index=index):
                after = [n | state if n is cells[index] else n for n in cells]
                result, dispatch = await self.pick(cells, after)
                self.assertFalse(result['verified'])
                self.assertTrue(result['selection_uncertain'])
                dispatch.assert_awaited_once()

    async def test_refuses_duplicate_even_if_second_checkbox_unusable_or_selected(self):
        self.grid.paste(self.photo, (240, 322))
        self.grid.save(self.frame)
        for other in [cell(240, 4), cell(240, 4)[:2] + cell(240, 4)[3:],
                      cell(240, 4)[:3] + [cell(240, 4)[3] | {'text': '1', 'description': 'null'}]]:
            with self.subTest(other=other):
                result, dispatch = await self.pick(cell() + other, [])
                self.assertIn('没有唯一匹配', result['reason'])
                dispatch.assert_not_awaited()

    async def test_does_not_click_an_already_selected_cell_or_changed_tree(self):
        cells = cell()
        selected = cells[:3] + [cells[3] | {'description': ', 已选中'}]
        for before, stable, reason in [(selected, True, '已有选中标记'), (cells, False, '图片列表已变化')]:
            result, dispatch = await self.pick(before, [], stable=stable)
            self.assertIn(reason, result['reason'])
            dispatch.assert_not_awaited()


class DouyinAlbumScopeTests(unittest.IsolatedAsyncioTestCase):
    # Reduced from album-4-picked-observe.json and folder-list-observe.json.
    # The generated leaf and its count replace the recorded douyin / 6 row.
    plugin = 'm.l.plugin.tools_plugin:id/'
    names = ['01.png', '02.png']
    folder = 'mopu-job'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        frame = Image.new('RGB', (720, 1280), 'red')
        materials = []
        for index, name in enumerate(self.names):
            image = Image.new('RGB', (238, 238), 'white')
            x = 25 + index*100
            ImageDraw.Draw(image).rectangle((x, 60, x+80, 190), fill='navy')
            reference = self.root / name
            image.save(reference)
            frame.paste(image, (240*index, 322))
            materials.append({'name':name, 'sha256':hashlib.sha256(reference.read_bytes()).hexdigest()})
        self.frame = self.root / 'grid.png'
        frame.save(self.frame)
        self.state, self.picked = 'all', 0
        self.pages = [[('douyin', 2), (self.folder, 2)]]
        self.page = 0
        self.use_album_entry = False
        self.entry_title = '所有照片'
        self.ack_folder = True
        self.wrong_count = False
        self.epoch = 0
        self.actions, self.calls = [], []
        self.task = {'id':'task'}
        self.job = {'id':'job', 'kind':'publish', 'task_id':'task', 'agent':'worker',
                    '_approved_review':{'intent':'preview'}, '_profile_grant':'grant'}
        self.grant = {'grant_key':'grant', 'account':'示例账号', 'mode':'draft', 'route':'douyin',
                      'job_id':'job', 'task_id':'task', 'selected_materials':materials}
        self.screen = SimpleNamespace(display=4, spec={'package':DOUYIN}, ensure_live=AsyncMock(),
                                      tree=AsyncMock(side_effect=self.tree), visible_text=AsyncMock(return_value=''),
                                      dispatch=AsyncMock(side_effect=self.dispatch))
        self.job['_backend'] = SimpleNamespace(screen_for=lambda route: self.screen, materials=MaterialImport(
            SimpleNamespace(c=None, job=self.job, folder=self.root)))
        self.job['_backend'].materials.record = lambda route, material_id: {'verified':True}
        self.job['_backend'].materials._local_path = lambda material: self.root / material['name']
        self.ops = PublishOps(SimpleNamespace(c=object(), guard=Mock(), jobs={'job':self.job},
                                             grants=SimpleNamespace(get=lambda key: self.grant)))
        self.ops._fresh_observation = Mock(return_value=({'id':'seen'}, {}))
        for patcher in (patch('asyncio.sleep', new_callable=AsyncMock),
                        patch('mopu.publish_gallery.fresh_frame', side_effect=self.fresh_frame)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def gallery(self, title, count):
        return [
            node(26, (0, 115, 720, 196), view=DOUYIN+':id/oiv', clickable=True),
            node(29, (290, 119, 430, 191), view=self.plugin+'change_album_layout', clickable=True),
            node(33, (290, 119, 394, 191), view=DOUYIN+':id/tv_title', text=title),
            node(63, (360, 1161, 696, 1227), view=self.plugin+'sure_view_container',
                 clickable=bool(count), enabled=bool(count)),
            node(82, (474, 1161, 581, 1227), view=self.plugin+'sure_view', enabled=bool(count),
                 text=f'下一步 ({count})' if count else '下一步'),
        ]

    async def tree(self):
        if self.state == 'feed':
            nodes = profile_nodes()
        elif self.state == 'profile':
            nodes = [node(14, (0, 0, 60, 60), text='示例账号'),
                     node(15, (60, 0, 120, 60), text='编辑资料'),
                     node(16, (200, 0, 300, 100), text='+', clickable=True)]
        elif self.state == 'creator':
            nodes = [node(17, (435, 955, 699, 1113), description='相册', clickable=True),
                     node(18, (514, 1077, 619, 1106), text='相册'),
                     node(19, (260, 870, 460, 900), text='分段拍/照片/视频'),
                     node(20, (290, 925, 430, 1065), description='拍摄，按钮', clickable=True)]
        elif self.state == 'editor':
            nodes = []
        elif self.state == 'edit_3171':
            # Reduced from fixtures/douyin-edit-page-device-a-3171.json.
            nodes = [node(11, (0, 0, 1080, 2341), view=self.plugin+'edit_page_container'),
                     node(77, (20, 2207, 530, 2314), view=self.plugin+'infini_quick_publish', clickable=True),
                     node(78, (550, 2207, 1060, 2314), view=self.plugin+'fl_next_step', clickable=True),
                     node(119, (735, 2233, 876, 2289), view=DOUYIN+':id/jdg', text='下一步', description='下一步')]
        else:
            count = self.picked - int(self.wrong_count and self.picked > 0)
            title = self.folder if self.state == 'scoped' else self.entry_title
            nodes = self.gallery(title, count)
            if self.state == 'list':
                nodes += [node(120, (0, 208, 720, 1244), view=self.plugin+'image_album', scrollable=True),
                          node(121, (0, 322, 720, 1244), view=self.plugin+'viewpager_choose_media',
                               scrollable=True)]
                for i, (name, count) in enumerate(self.pages[self.page]):
                    top, idx = 208+i*132, 130+i*3
                    nodes += [node(idx, (0, top, 720, top+132), clickable=True),
                              node(idx+1, (156, top+36, 380, top+68),
                                   view=self.plugin+'image_name', text=name)]
                    if count is not None:
                        nodes += [node(idx+2, (156, top+74, 168, top+102),
                                       view=self.plugin+'image_count', text=str(count))]
            else:
                for index in range(len(self.names)):
                    cells = cell(240*index, 90+4*index)
                    if index < self.picked:
                        cells[-1]['description'] = f'{index+1} , 已选中'
                    nodes += cells
        return {'snapshot':f'{self.state}/{self.picked}/{self.page}', 'nodes':nodes, 'control_epoch':self.epoch}

    async def dispatch(self, action, target, value='', *, snapshot=None):
        index = target['node']
        self.actions.append(index)
        if index == 13:
            self.state = 'profile'
        elif index == 16:
            self.state = 'creator' if self.use_album_entry else 'all'
        elif index == 17:
            self.state = 'all'
        elif index == 29:
            self.state = 'list'
        elif index == 120:
            self.assertEqual(action, 'scroll_forward')
            self.assertEqual(self.state, 'list')
            self.page = min(self.page + 1, len(self.pages)-1)
        elif index in (130, 133):
            self.state = 'scoped' if self.ack_folder else 'all'
        elif index in (92, 96):
            self.assertEqual(self.state, 'scoped')
            self.picked += 1
        elif index == 82:
            self.state = 'editor'
        elif index == 78:
            self.assertEqual(self.state, 'edit_3171')
            self.state = 'editor'
        else:
            self.fail(f'unexpected dispatch: {action}, {target}')
        return {'dispatched':True}

    async def fresh_frame(self, screen, guard):
        self.assertEqual(self.state, 'scoped')
        return self.frame

    async def call(self, operation, **payload):
        self.calls.append((operation, payload))
        if operation == 'import_materials':
            self.assertEqual(self.job['_profile_grant'], 'grant')
            return {'verified':True}
        return await getattr(self.ops, operation)(
            dict(job_id='job', platform='douyin', grant_key='grant', mode='draft') | payload,
            self.task, 'worker', 'token')

    async def test_assistant_picks_unique_leaf_on_visible_scrollable_list_and_only_switches_once(self):
        session = ReviewSession(dict(platform='douyin', images=self.grant['selected_materials']), self.call)
        for order, name in enumerate(self.names, 1):
            result = await session.command({'operation':'pick_material', 'name':name})
            self.assertTrue(result['verified'])
            self.assertEqual((result['name'], result['count']), (name, order))
        self.assertEqual(self.actions, [29, 133, 92, 96])

    async def test_duplicate_or_unconfirmed_count_fails_closed(self):
        for counts, reason in [([2, 2], '名称重复'), ([None], '张数不匹配'), ([8], '张数不匹配')]:
            with self.subTest(counts=counts):
                self.state = 'all'
                self.pages = [[(self.folder, count) for count in counts]]
                self.actions.clear()
                result = await self.call('pick_material', name=self.names[0])
                self.assertFalse(result['verified'])
                self.assertIn(reason, result['reason'])
                self.assertEqual(self.actions, [29])

    async def test_wrong_folder_readback_does_not_pick(self):
        self.ack_folder = False
        result = await self.call('pick_material', name=self.names[0])
        self.assertFalse(result['verified'])
        self.assertIn('未读回', result['reason'])
        self.assertEqual(self.actions, [29, 133])

    async def test_scroll_targets_album_list_and_finds_job_leaf(self):
        self.pages.insert(0, [('所有照片', 45), ('douyin', 2)])
        result = await self.call('pick_material', name=self.names[0])
        self.assertTrue(result['verified'])
        self.assertEqual(self.actions, [29, 120, 133, 92])

    async def test_missing_leaf_stops_on_unchanged_page_without_picking(self):
        self.pages = [[('douyin', 2)], [('another-job', 2)]]
        result = await self.call('pick_material', name=self.names[0])
        self.assertFalse(result['verified'])
        self.assertIn('未读到本次导入', result['reason'])
        self.assertEqual(self.actions, [29, 120, 120])

    async def test_missing_leaf_stops_even_when_every_scroll_changes_the_page(self):
        self.pages = [[(f'another-job-{i}', 2)] for i in range(20)]
        result = await self.call('pick_material', name=self.names[0])
        self.assertFalse(result['verified'])
        self.assertEqual(self.actions, [29] + [120]*8)

    async def test_stale_scope_prevents_later_pick(self):
        self.assertTrue((await self.call('pick_material', name=self.names[0]))['verified'])
        for state, epoch in [('all', 0), ('scoped', 1)]:
            with self.subTest(state=state, epoch=epoch):
                self.state, self.epoch = state, epoch
                self.assertFalse((await self.call('pick_material', name=self.names[1]))['verified'])
                self.assertEqual(self.actions, [29, 133, 92])

    async def test_count_must_agree_with_badge_and_unverified_click_is_not_replayed(self):
        self.wrong_count = True
        first = await self.call('pick_material', name=self.names[0])
        self.assertTrue(first['selection_uncertain'])
        self.assertFalse((await self.call('pick_material', name=self.names[0]))['verified'])
        self.assertEqual(self.actions, [29, 133, 92])
        self.assertEqual(self.job['_picked_media'], [])

    async def test_auto_enters_album_if_needed_then_verifies_signed_order_before_next(self):
        for self.use_album_entry in (False, True):
            with self.subTest(uses_entry=self.use_album_entry):
                self.job.pop('_picked_media', None)
                self.job.pop('_douyin_album', None)
                self.job.pop('_profile_grant', None)
                self.state, self.picked = 'feed', 0
                self.actions.clear()
                self.calls.clear()
                result = await _drive(None, 'worker', 'job', 'douyin', self.grant,
                                      {'images':self.grant['selected_materials']}, self.call, mode='draft')
                self.assertEqual(result['step'], 'title')  # simulated editor ends here
                self.assertEqual(self.actions, [13, 16] + ([17] if self.use_album_entry else []) +
                                 [29, 133, 92, 96, 82])
                self.assertEqual([p['name'] for op, p in self.calls if op == 'pick_material'], self.names)

    async def test_auto_does_not_pick_when_entry_does_not_open_expected_album(self):
        self.entry_title = '另一个相册'
        for self.use_album_entry in (False, True):
            with self.subTest(uses_entry=self.use_album_entry):
                self.state = 'feed'
                self.actions.clear()
                self.calls.clear()
                result = await _drive(None, 'worker', 'job', 'douyin', self.grant,
                                      {'images':self.grant['selected_materials']}, self.call, mode='draft')
                self.assertEqual((result['status'], result['reason']), ('blocked', 'douyin_album_not_open'))
                self.assertEqual(self.actions, [13, 16] + ([17] if self.use_album_entry else []))
                self.assertNotIn('pick_material', [op for op, _ in self.calls])

    async def test_auto_blocks_on_wrong_selection_receipt(self):
        self.state = 'feed'

        async def wrong_receipt(operation, **payload):
            if operation == 'pick_material':
                return {'verified':True, 'name':self.names[0], 'count':2}
            return await self.call(operation, **payload)

        result = await _drive(None, 'worker', 'job', 'douyin', self.grant,
                              {'images':self.grant['selected_materials']}, wrong_receipt, mode='draft')
        self.assertEqual((result['status'], result['step']), ('blocked', 'pick_images'))
        self.assertEqual(self.actions, [13, 16])

    async def test_counted_next_requires_scoped_order_and_exact_live_count(self):
        nodes = self.gallery(self.folder, 4)
        self.assertEqual(douyin_album_next(nodes, self.folder, 4), nodes[-1])
        self.assertIsNone(douyin_album_next(nodes, self.folder, 5))
        self.assertIsNone(douyin_album_next(self.gallery('所有照片', 4), self.folder, 4))
        self.state, self.picked = 'scoped', 2
        target = (await self.tree())['nodes'][4]
        for album, order in [(None, self.names), (('grant', 4, 0, self.folder), self.names[::-1])]:
            self.job.update(_douyin_album=album, _picked_media=order)
            with self.assertRaisesRegex(PermissionError, '未识别的导航控件'):
                await self.call('step', action='click', node=82, observed_target=target)
        self.assertEqual(self.actions, [])

    async def test_edit_page_3171_dispatches_only_next_container_after_picks(self):
        self.state = 'edit_3171'
        nodes = (await self.tree())['nodes']
        quick, nxt = nodes[1], nodes[2]
        self.job['_picked_media'] = []
        with self.assertRaisesRegex(PermissionError, '未识别的导航控件'):
            await self.call('step', action='click', node=78, observed_target=nxt)
        self.job['_picked_media'] = list(self.names)
        with self.assertRaisesRegex(PermissionError, '未识别的导航控件'):
            await self.call('step', action='click', node=77, observed_target=quick)
        self.assertEqual(self.actions, [])
        await self.call('step', action='click', node=78, observed_target=nxt)
        self.assertEqual(self.actions, [78])


class DouyinOldImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.sd = base / 'sdcard'
        self.remote = self.sd / 'Pictures' / 'MopuPublish'
        # Use the real shell removal logic inside a temporary fake phone tree.
        root = patch.object(publish_materials, 'IMPORT_ROOT', str(self.remote))
        root.start()
        self.addCleanup(root.stop)
        self.old_id, self.current_id, self.active_id, self.pending_id = [c * 20 for c in 'abcd']
        self.folder = base / 'multiscreen' / self.current_id
        self.folder.mkdir(parents=True)
        self.calls = []
        self.indexed = True
        self.old_leaf = 'douyin'
        self.scan_works = True
        c = SimpleNamespace(device=SimpleNamespace(serial='test-phone'),
                            queue=SimpleNamespace(data={'tasks': [{'id': 'pending', 'pending_delivery': 'key'}]}),
                            multiscreen_jobs=SimpleNamespace(jobs={self.active_id: {'status': 'running'}}))
        self.importer = MaterialImport(SimpleNamespace(c=c, folder=self.folder, job={'id': self.current_id},
                                                       adb=self.adb))
        self.digest = hashlib.sha256(b'image').hexdigest()
        self.importer.import_material = AsyncMock(side_effect=self.import_current)

    async def adb(self, *args):
        self.calls.append(args)
        if args[:3] == ('shell', 'content', 'query'):
            where = shlex.split(args[-1])[0]
            self.assertIn(f'MopuPublish/{self.old_id}/{self.old_leaf}/', where)
            self.assertIn("_display_name IN ('photo''s.png')", where)
            return 'Row: 0 _id=42' if self.indexed else 'No result found.'
        if args[:3] == ('shell', 'am', 'broadcast'):
            self.assertIn(f'{self.old_id}/{self.old_leaf}/photo%27s.png', args[-1])
            if self.scan_works:
                self.indexed = False
            return 'Broadcast completed: result=0'
        self.assertEqual(args[0], 'shell')
        return subprocess.run(['/bin/sh', '-c', args[1]], check=True, capture_output=True,
                              text=True).stdout.strip()

    def stage(self, ident, name, *, ledger=True, task=None, body=b'image', leaf='douyin', route='douyin'):
        path = self.remote / ident / leaf / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        if ledger:
            ledger_file = self.folder.parent / ident / 'materials.json'
            ledger_file.parent.mkdir(exist_ok=True)
            data = json.loads(ledger_file.read_text()) if ledger_file.exists() else {
                'job_id': ident, 'imports': {}}
            data['imports'].setdefault(route, {})[name] = {
                'name': name, 'remote': str(path), 'route': route, 'sha256': self.digest,
                'verified': True,
            }
            ledger_file.write_text(json.dumps(data))
        if task:
            (self.folder.parent / f'{ident}.json').write_text(json.dumps({'task_id': task}))
        return path

    async def import_current(self, route, material, index):
        self.assertFalse(self.indexed)
        return material | {'order': index, 'verified': True}

    def grant(self):
        return {'selected_materials': [{'name': 'new.png', 'sha256': self.digest}],
                'material_ids': [self.digest + ':new.png'], 'material_set_sha256': 'grant-digest'}

    async def test_old_duplicate_removed_and_unindexed_before_current_import(self):
        old = self.stage(self.old_id, "photo's.png")
        safe = [self.stage(self.old_id, 'untracked.png', ledger=False),
                self.stage(self.old_id, 'changed.png', body=b'user replacement'),
                self.stage(self.current_id, 'new.png'), self.stage(self.active_id, 'active.png'),
                self.stage(self.pending_id, 'pending.png', task='pending'),
                self.stage('e' * 20, 'unowned.png', ledger=False)]
        external = self.sd / 'private.png'
        external.write_bytes(b'image')
        link = self.stage('f' * 20, 'link.png')
        link.unlink()
        link.symlink_to(external)
        with patch('mopu.publish_materials.asyncio.sleep', new_callable=AsyncMock):
            result = await self.importer.ensure_set('douyin', self.grant())
        self.assertTrue(result['verified'])
        self.assertFalse(old.exists())
        self.assertTrue(all(path.exists() for path in [*safe, link, external]))
        self.importer.import_material.assert_awaited_once()
        self.assertEqual(sum(args[:3] == ('shell', 'am', 'broadcast') for args in self.calls), 1)

    async def test_old_unique_leaf_removed_but_unrelated_leaf_is_not(self):
        self.old_leaf = import_folder(self.old_id, 'douyin')
        old = self.stage(self.old_id, "photo's.png", leaf=self.old_leaf)
        unrelated = self.stage(self.old_id, 'unrelated.png', leaf='mopu-other')
        with patch('mopu.publish_materials.asyncio.sleep', new_callable=AsyncMock):
            result = await self.importer.ensure_set('douyin', self.grant())
        self.assertTrue(result['verified'])
        self.assertFalse(old.exists())
        self.assertTrue(unrelated.exists())

    async def test_xhs_import_cleans_verified_old_leaves_on_both_routes(self):
        for route in ('douyin', 'xhs'):
            for leaf in (route, import_folder(self.old_id, route)):
                with self.subTest(route=route, leaf=leaf):
                    self.old_leaf, self.indexed = leaf, True
                    path = self.stage(self.old_id, "photo's.png", route=route, leaf=leaf)
                    safe = self.stage(self.old_id, 'changed.png', route=route, leaf=leaf, body=b'replaced')
                    with patch('mopu.publish_materials.asyncio.sleep', new_callable=AsyncMock):
                        result = await self.importer.ensure_set('xhs', self.grant())
                    self.assertTrue(result['verified'])
                    self.assertFalse(path.exists())
                    self.assertTrue(safe.exists())

    def test_import_paths_keep_entire_job_identifier_and_separate_routes(self):
        a, b = 'a' * 20, 'a' * 19 + 'b'
        self.assertNotEqual(import_folder(a, 'douyin'), import_folder(b, 'douyin'))
        self.assertEqual(self.importer.directory('douyin'),
                         str(self.remote / self.current_id / f'mopu-{self.current_id}'))
        self.assertNotEqual(import_folder(a, 'xhs'), import_folder(b, 'xhs'))
        self.assertEqual(self.importer.directory('xhs'),
                         str(self.remote / self.current_id / f'mopu-{self.current_id}-xhs'))

    async def test_stale_media_store_blocks_import_and_leaves_retryable_ledger(self):
        path = self.stage(self.old_id, "photo's.png")
        self.scan_works = False
        with (patch('mopu.publish_materials.asyncio.sleep', new_callable=AsyncMock),
              self.assertRaisesRegex(RuntimeError, '仍在媒体库')):
            await self.importer.ensure_set('douyin', self.grant())
        self.assertFalse(path.exists())
        self.importer.import_material.assert_not_awaited()
        self.assertNotIn('purged_on', (self.folder.parent / self.old_id / 'materials.json').read_text())


class DouyinZeroSelectionFooterTest(unittest.TestCase):
    def test_missing_footer_counts_ticked_badges(self):
        from mopu.publish_gallery import _selected_count, DOUYIN
        badge = {'visible': True, 'package': DOUYIN, 'bounds': [181, 322, 238, 379],
                 'description': ', 未选中', 'view': DOUYIN + ':id/fs='}
        self.assertEqual(_selected_count([badge]), 0)
        ticked = {**badge, 'description': ', 已选中', 'text': '1'}
        self.assertEqual(_selected_count([ticked]), 1)


class DouyinUnnumberedFooterTest(unittest.TestCase):
    def test_bare_next_footer_counts_ticked_badges(self):
        from mopu.publish_gallery import _selected_count, DOUYIN, PLUGIN
        badge = lambda d, x: {'visible': True, 'package': DOUYIN, 'enabled': True,
                              'bounds': [x, 322, x + 57, 379], 'description': d, 'view': DOUYIN + ':id/fs='}
        footer = lambda t: {'visible': True, 'package': DOUYIN, 'enabled': True,
                            'bounds': [474, 1161, 581, 1227], 'text': t, 'view': PLUGIN + 'sure_view'}
        self.assertEqual(_selected_count([badge(', 已选中', 181), badge(', 未选中', 421), footer('下一步')]), 1)
        self.assertEqual(_selected_count([badge(', 已选中', 181), footer('下一步 (4)')]), 4)
        self.assertEqual(_selected_count([badge(', 未选中', 181)]), 0)


class IdentifyTileMarginTest(unittest.TestCase):
    def test_looser_match_needs_wide_margin(self):
        from mopu import publish_gallery
        tiles = [{'bounds': [0, 0, 100, 100], 'node': 1}, {'bounds': [100, 0, 200, 100], 'node': 2}]
        frame = Image.new('RGB', (200, 100)); ref = Image.new('RGB', (100, 100))
        with tempfile.TemporaryDirectory() as d:
            fp, rp = Path(d, 'f.png'), Path(d, 'r.png'); frame.save(fp); ref.save(rp)
            for scores, expected in (((0.319, 1.292), 1), ((0.319, 0.7), None), ((0.45, 1.5), None), ((0.2, 0.39), 1)):
                with patch.object(publish_gallery, 'thumbnail_score', side_effect=list(scores)):
                    found = publish_gallery.identify_tile(fp, rp, tiles)
                self.assertEqual(found and found['node'], expected)


class XhsRealFolderListTest(unittest.TestCase):
    def test_finds_unique_import_row_in_captured_device_a_list(self):
        from mopu.publish_gallery import _xhs_folder_row, _xhs_nodes
        raw = json.loads((Path(__file__).parent / 'fixtures' / 'xhs-folder-list-device-a-1202.json').read_text())
        nodes = [{**n, 'node': i, 'package': 'com.xingin.xhs', 'visible': True, 'enabled': True}
                 for i, n in enumerate(raw)]
        toggle = {'bounds': [162, 0, 294, 107]}
        row = _xhs_folder_row(_xhs_nodes(nodes), toggle, 'example-album', 6)
        self.assertIsNotNone(row)
        self.assertEqual(row['bounds'][1] <= 1027 < row['bounds'][3], True)
        self.assertIsNone(_xhs_folder_row(_xhs_nodes(nodes), toggle, 'example-album', 5))
