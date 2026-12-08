"""Offline XHS picker coverage. The header/grid IDs are from the device trace;
the dropdown row structure is synthetic until it is captured on hardware.
"""
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image, ImageDraw

from mopu.multiscreen_publish import PublishOps, PublishScreen
from mopu.publish_gallery import UNCONFIRMED_ACTION, XHS, XHS_ID
from mopu.publish_materials import MaterialImport, import_folder
from mopu.publish_session import ReviewSession
from mopu.publish_worker import _drive


def node(index, bounds, view=None, **fields):
    return dict(node=index, bounds=list(bounds), package=XHS, view=XHS_ID + view if view else None,
                visible=True, enabled=True, clickable=False, password=False,
                text='null', description='null') | fields


class XhsPickerTests(unittest.IsolatedAsyncioTestCase):
    names = ('01-cover.png', '02-seen.png')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        frame = Image.new('RGB', (720, 1280), 'red')
        materials = []
        for i, name in enumerate(self.names):
            image = Image.new('RGB', (236, 236), 'white')
            ImageDraw.Draw(image).rectangle((25 + i*100, 60, 105 + i*100, 190), fill='navy')
            path = root / name
            image.save(path)
            frame.paste(image, (241*i, 133))
            materials.append({'name': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        self.frame = root / 'grid.png'
        frame.save(self.frame)
        self.folder = import_folder('job', 'xhs')
        self.state, self.epoch = 'all', 0
        self.picked, self.actions, self.calls = [], [], []
        self.count_text, self.readback_title = '2 张照片', self.folder
        self.list_variant = None
        self.mark = 'good'
        self.unconfirmed = False
        self.fail_readback = False
        self.task = {'id': 'task'}
        self.job = {'id': 'job', 'kind': 'publish', 'task_id': 'task', 'agent': 'worker',
                    '_approved_review': {'intent': 'preview'}, '_profile_grant': 'grant'}
        self.grant = {'grant_key': 'grant', 'account': '本人', 'mode': 'draft', 'route': 'xhs',
                      'job_id': 'job', 'task_id': 'task', 'selected_materials': materials}
        self.screen = SimpleNamespace(display=5, spec={'package': XHS}, ensure_live=AsyncMock(),
                                      tree=AsyncMock(side_effect=self.tree),
                                      dispatch=AsyncMock(side_effect=self.dispatch))
        self.importer = MaterialImport(SimpleNamespace(c=None, job=self.job, folder=root))
        self.importer.record = lambda route, key: {
            'verified': True, 'remote': self.importer.directory(route) + '/' + key.split(':', 1)[1]}
        self.importer._local_path = lambda material: root / material['name']
        self.job['_backend'] = SimpleNamespace(screen_for=lambda route: self.screen, materials=self.importer)
        self.ops = PublishOps(SimpleNamespace(c=object(), guard=Mock(), jobs={'job': self.job},
                                             grants=SimpleNamespace(get=lambda key: self.grant)))
        for patcher in (patch('mopu.publish_gallery.asyncio.sleep', new_callable=AsyncMock),
                        patch('mopu.publish_gallery.fresh_frame', side_effect=self.fresh_frame)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def tree(self):
        if self.fail_readback and self.picked:
            raise RuntimeError('bridge readback failed')
        if self.state == 'feed':
            nodes = [node(1, (0, 900, 100, 1000), 'index_home', clickable=True),
                     node(2, (100, 900, 200, 1000), 'index_me', text='我', clickable=True),
                     node(3, (200, 900, 300, 1000), 'index_post', description='发布', clickable=True)]
        elif self.state == 'create':
            nodes = [node(4, (100, 50, 400, 150), text='从相册选择', clickable=True)]
        elif self.state == 'editor':
            nodes = [node(5, (0, 100, 700, 300), text='标题', editable=True),
                     node(6, (0, 350, 700, 500), text='正文', editable=True)]
        else:
            title = self.readback_title if self.state == 'scoped' else '全部'
            nodes = [node(13, (162, 0, 635, 107), 'albumPopLayout', clickable=True),
                     node(24, (162, 26, 570, 79), 'albumNameTv', text=title),
                     node(33, (0, 133, 720, 1244), 'mediaRv', scrollable=True)]
            if self.state == 'list':
                nodes.extend([node(40, (0, 217, 720, 1244), scrollable=True),
                              node(41, (0, 217, 720, 347), clickable=True),
                              node(42, (130, 224, 571, 270), text=self.folder)])
                if self.list_variant != 'missing_count':
                    count_box = (130, 360, 270, 393) if self.list_variant == 'other_row_count' else (130, 274, 270, 315)
                    nodes.append(node(43, count_box, text=self.count_text))
                if self.list_variant == 'duplicate':
                    nodes.append(node(44, (130, 360, 571, 395), text=self.folder))
                if self.list_variant == 'two_parents':
                    nodes.append(node(45, (0, 219, 718, 342), clickable=True))
                if self.list_variant == 'no_name':
                    nodes = [n for n in nodes if n['node'] != 42]
                # Password cells and hidden nodes are not included in diagnostics.
                nodes.extend([node(46, (0, 0, 2, 2), text='hidden', visible=False),
                              node(47, (0, 0, 2, 2), text='secret', password=True)])
            else:
                for i, name in enumerate(self.names):
                    x = i * 241
                    checked = i in self.picked
                    nodes += [node(94+i*5, (x, 133, x+236, 369), 'thumbnailIv', clickable=True,
                                   description=name if self.state == 'all' else 'null'),
                              node(98+i*5, (x+161, 133, x+236, 208), 'selectableLayout', clickable=True),
                              node(169+i, (x+192, 141, x+228, 177), 'imageView',
                                   text=str(self.picked.index(i)+1) if checked and self.mark == 'good' else
                                        '9' if checked and self.mark == 'wrong_number' else 'null',
                                   checked=checked and self.mark == 'tick')]
                if len(self.picked) == len(self.names):
                    nodes.append(node(80, (470, 1130, 680, 1210), text='下一步', clickable=True))
        return {'nodes': nodes, 'snapshot': f'{self.state}/{self.picked}/{self.epoch}',
                'control_epoch': self.epoch}

    async def dispatch(self, action, target, *, snapshot):
        self.assertEqual(action, 'click')
        self.assertEqual(snapshot, (await self.tree())['snapshot'])
        index = target['node']
        self.actions.append(index)
        if index == 13:
            self.state = 'list'
        elif index == 41:
            self.state = 'scoped'
        elif index in (98, 103):
            self.assertEqual(self.state, 'scoped')
            self.picked.append((index-98)//5)
            if self.unconfirmed:
                raise RuntimeError(UNCONFIRMED_ACTION)
        else:
            self.fail(f'unexpected dispatch: {index}')

    async def fresh_frame(self, screen, guard):
        self.assertEqual(self.state, 'scoped')
        return self.frame

    async def call(self, operation, **payload):
        self.calls.append((operation, payload))
        if operation == 'observe':
            return await self.tree()
        if operation in ('check_profile', 'import_materials'):
            return {'confirmed': True, 'verified': True}
        if operation == 'step':
            index = payload['node']
            if index == 3:
                self.state = 'create'
            elif index == 4:
                self.state = 'all'
            elif index == 80:
                self.assertEqual(self.picked, [0, 1])
                self.state = 'editor'
            else:
                self.assertIn(index, (2, 5, 6))
            return {'dispatched': True}
        if operation == 'compose':
            return {'body_visible': True, 'title_visible': True, 'preview_verified': True}
        self.assertEqual(operation, 'pick_material')
        return await self.ops.pick_material(
            {'job_id': 'job', 'platform': 'xhs', 'grant_key': 'grant'} | payload,
            self.task, 'worker', 'token')

    async def test_assistant_switches_once_then_picks_in_order(self):
        session = ReviewSession({'platform': 'xhs', 'images': self.grant['selected_materials']}, self.call)
        for ordinal, name in enumerate(self.names, 1):
            result = await session.command({'operation': 'pick_material', 'name': name})
            self.assertTrue(result['verified'], result)
            self.assertEqual((result['name'], result['count']), (name, ordinal))
        self.assertEqual(self.actions, [13, 41, 98, 103])

    async def test_ambiguous_or_unknown_list_returns_diagnostics_without_row_click(self):
        for variant in ('missing_count', 'other_row_count', 'duplicate', 'two_parents', 'no_name', 'wrong_count'):
            with self.subTest(variant=variant):
                self.state, self.actions, self.list_variant = 'all', [], variant
                self.count_text = '3' if variant == 'wrong_count' else '2'
                result = await self.call('pick_material', name=self.names[0])
                self.assertFalse(result['verified'])
                self.assertEqual(self.actions, [13])
                self.assertIn({'view': None, 'text': 'null', 'description': 'null',
                               'bounds': [0, 217, 720, 347], 'clickable': True}, result['visible_nodes'])
                self.assertNotIn('secret', [n['text'] for n in result['visible_nodes']])
                self.assertNotIn('hidden', [n['text'] for n in result['visible_nodes']])

    async def test_wrong_header_does_not_pick(self):
        self.readback_title = '其他稿件'
        result = await self.call('pick_material', name=self.names[0])
        self.assertFalse(result['verified'])
        self.assertIn('未读回', result['reason'])
        self.assertEqual(self.actions, [13, 41])

    async def test_legacy_record_does_not_authorize_any_click(self):
        self.importer.record = lambda *_: {'verified': True, 'remote': '/old/xhs/01-cover.png'}
        self.assertFalse((await self.call('pick_material', name=self.names[0]))['verified'])
        self.assertEqual(self.actions, [])

    async def test_epoch_change_stops_later_pick(self):
        self.assertTrue((await self.call('pick_material', name=self.names[0]))['verified'])
        self.epoch = 1
        self.assertFalse((await self.call('pick_material', name=self.names[1]))['verified'])
        self.assertEqual(self.actions, [13, 41, 98])

    async def test_unnumbered_check_and_negative_click_ack_can_be_read_back(self):
        self.mark, self.unconfirmed = 'tick', True
        result = await self.call('pick_material', name=self.names[0])
        self.assertTrue(result['verified'], result)
        self.assertEqual(self.actions, [13, 41, 98])

    async def test_uncertain_pick_is_not_replayed(self):
        self.mark, self.unconfirmed = 'wrong_number', True
        result = await self.call('pick_material', name=self.names[0])
        self.assertTrue(result['selection_uncertain'])
        self.assertFalse((await self.call('pick_material', name=self.names[0]))['verified'])
        self.assertEqual(self.actions, [13, 41, 98])

    async def test_readback_exception_does_not_allow_replay(self):
        self.fail_readback = True
        with self.assertRaisesRegex(RuntimeError, 'bridge readback failed'):
            await self.call('pick_material', name=self.names[0])
        self.fail_readback = False
        self.assertFalse((await self.call('pick_material', name=self.names[0]))['verified'])
        self.assertEqual(self.actions, [13, 41, 98])

    async def drive(self):
        self.state = 'feed'
        review = {'title': '定稿标题', 'body': '定稿正文', 'images': self.grant['selected_materials']}
        return await _drive(None, 'worker', 'job', 'xhs', self.grant, review, self.call, mode='draft')

    async def test_auto_uses_same_broker_picker_and_reaches_preview_without_send(self):
        result = await self.drive()
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(self.actions, [13, 41, 98, 103])
        self.assertEqual([p['name'] for op, p in self.calls if op == 'pick_material'], list(self.names))
        self.assertFalse(any(p.get('send_key') for _, p in self.calls))

    async def test_auto_propagates_unknown_list_diagnostics_and_does_not_advance(self):
        self.list_variant = 'missing_count'
        result = await self.drive()
        self.assertEqual((result['status'], result['step']), ('blocked', 'pick_images'))
        self.assertTrue(result['visible_nodes'])
        self.assertEqual(self.actions, [13])
        self.assertNotIn(80, [p.get('node') for _, p in self.calls])


class PublishScreenSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_uses_bridge_snapshot_and_node_index(self):
        check = AsyncMock()
        bridge = AsyncMock(return_value={'dispatched': True})
        screen = SimpleNamespace(display=5, spec={'package': XHS}, bridge=bridge, check_primary_unchanged=check,
                                 b=SimpleNamespace(guard=Mock()),
                                 c=SimpleNamespace(multiscreen_jobs=SimpleNamespace(
                                     displays=SimpleNamespace(check_primary=check))))
        target = node(41, (0, 217, 720, 347), clickable=True)
        await PublishScreen.dispatch(screen, 'click', target, snapshot='abc')
        bridge.assert_awaited_once_with('action', {'display': 5, 'node': 41, 'snapshot': 'abc',
                                                 'action': 'click', 'value': ''})
        check.assert_awaited_once_with()
        screen.b.guard.assert_called_once_with(1, display=5)
