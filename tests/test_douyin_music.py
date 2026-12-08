"""Replay device-a's captured editor with simulated post-removal variants."""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mopu import douyin_music as music
from mopu.multiscreen_publish import PublishOps, UnconfirmedAction, text_digest
from mopu.publish_worker import _drive_plan


def fixture(name):
    rows = json.loads((Path(__file__).parent / 'fixtures' / f'douyin-{name}.json').read_text())['nodes']
    return [dict({'package': music.PACKAGE, 'visible': True, 'enabled': True}, **n) for n in rows]


class DouyinMusicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.selected = fixture('edit-page-device-a-3171')
        self.caption = fixture('publish-device-a-1202')
        self.delete = self.by_view(music.DELETE)
        self.title = self.by_view(music.CHOOSE)
        self.next_page = self.by_view(music.NEXT)
        self.empty = [dict(n, text='选择音乐') if n == self.title else n
                      for n in self.selected if n != self.delete]
        self.current = self.selected
        self.after_delete = self.empty
        self.dispatch_error = None
        self.read_failure = False
        self.frames = 0
        self.epoch = 0
        self.actions = []
        self.materials = [{'name': f'{i}.png'} for i in range(6)]
        self.grant = dict(job_id='j', task_id='t', grant_key='g', mode='draft',
                          selected_materials=self.materials, title='合成标题', body='合成正文',
                          title_sha256=text_digest('合成标题'), body_sha256=text_digest('合成正文'))
        self.task = dict(id='t')
        self.job = dict(id='j', kind='publish', task_id='t', agent='worker', _profile_grant='g',
                        _app_versions={'douyin': '31.7.1'},
                        _recipes={'douyin': {'app_version': '31.7.1'}},
                        _picked_media=[m['name'] for m in self.materials])
        self.screen = SimpleNamespace(display=4, spec={'package': music.PACKAGE}, ensure_live=AsyncMock(),
                                      tree=self.tree, visible_text=AsyncMock(return_value=''),
                                      dispatch=AsyncMock(side_effect=self.dispatch))
        self.job['_backend'] = SimpleNamespace(screen_for=lambda _: self.screen)
        self.ops = PublishOps(SimpleNamespace(c=object(), guard=Mock(), jobs={'j': self.job},
                                             grants=SimpleNamespace(get=lambda _: self.grant)))
        self.ops._fresh_observation = Mock(return_value=({'id': 'seen'}, {}))
        self.sleep = patch('asyncio.sleep', new_callable=AsyncMock)
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def by_view(self, view):
        return next(n for n in self.selected if n.get('view') == view)

    async def tree(self):
        self.frames += 1
        if getattr(self, 'loading', None) and not self.actions:
            self.current = self.loading.pop(0)
        if getattr(self, 'settling', None) and self.actions == [music.DELETE]:
            self.current = self.settling.pop(0)
        if self.read_failure and self.actions == [music.DELETE]:
            raise RuntimeError('readback lost')
        return {'snapshot': f'frame-{self.frames}', 'nodes': self.current, 'control_epoch': self.epoch}

    async def dispatch(self, action, target, value='', *, snapshot=None):
        self.actions.append(target['view'])
        if target == self.delete:
            self.assertIsNotNone(snapshot)
            if self.dispatch_error:
                raise self.dispatch_error
            self.current = self.after_delete
        elif target == self.next_page:
            self.assertIsNotNone(snapshot)
            self.current = self.caption
        else:
            self.assertTrue(action == 'text' and target.get('editable'), target)
        return {'dispatched': True}

    async def call(self, operation, **payload):
        return await getattr(self.ops, operation)(
            dict(job_id='j', platform='douyin', grant_key='g', mode='draft') | payload,
            self.task, 'worker', 'token')

    async def click(self, node, **kwargs):
        return await self.call('step', action='click', node=node['node'], observed_target=node, **kwargs)

    async def drive(self):
        plan = {'steps': [{'key': field, 'kind': 'text', 'field': field, 'label': control}
                          for field, control in [('title', 'et_title_editor'), ('body', 'edt_content_editor')]]
                + [{'key': 'preview_check', 'kind': 'check'}, {'key': 'publish', 'kind': 'submit'}]}
        return await _drive_plan(None, 'worker', 'j', 'douyin', self.grant,
                                 {**self.grant, 'images': self.materials}, self.call, plan, mode='draft')

    async def test_clicks_only_remove_before_next_and_carries_editor_evidence_to_preview(self):
        result = await self.drive()
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(self.actions, [music.DELETE, music.NEXT,
                                        music.PLUGIN + 'et_title_editor', music.PLUGIN + 'edt_content_editor'])
        self.assertEqual(result['evidence']['music_check'], {'editor': 'absent', 'publish_page': 'unverified'})

    async def test_slow_device_a_swap_is_read_back_without_second_delete(self):
        # Real device-a: right after the tap the delete control is gone but the old
        # track title is still shown for a moment ('unverified'), then 选择音乐.
        transitional = [n for n in self.selected if n != self.delete]
        self.assertEqual(music.edit_music(transitional)[0], 'unverified')
        self.after_delete = transitional
        self.settling = [transitional, transitional, self.empty]
        result = await self.drive()
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(self.actions.count(music.DELETE), 1)

    async def test_slow_6_image_device_a_swap_waits_up_to_6s_without_second_delete(self):
        transitional = [n for n in self.selected if n != self.delete]
        self.after_delete = transitional
        self.settling = [transitional] * 8 + [self.empty]
        result = await self.drive()
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(self.actions.count(music.DELETE), 1)

    async def test_page_that_never_settles_blocks_without_second_delete(self):
        transitional = [n for n in self.selected if n != self.delete]
        self.after_delete = transitional
        self.settling = [transitional] * 14
        result = await self.drive()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(self.actions, [music.DELETE])

    async def test_editor_still_loading_is_read_again_before_single_delete(self):
        # Probe c2 (2026-12-03): the first editor frame showed the track title
        # without its delete control yet; the worker stopped instead of re-reading.
        loading = [n for n in self.selected if n != self.delete]
        self.assertEqual(music.edit_music(loading)[0], 'unverified')
        self.current = loading
        self.loading = [loading, loading, self.selected]
        result = await self.drive()
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(self.actions.count(music.DELETE), 1)

    async def test_editor_that_never_finishes_loading_blocks_without_input(self):
        loading = [n for n in self.selected if n != self.delete]
        self.current = loading
        self.loading = [loading] * 20
        result = await self.drive()
        self.assertEqual((result['status'], result['reason']), ('blocked', music.UNCONFIRMED))
        self.assertEqual(self.actions, [])

    async def test_placeholder_or_disappeared_button_without_selected_title(self):
        for variant in (
            [dict(n, text='选择音乐') if n == self.title else n for n in self.selected],
            [n for n in self.selected if n not in (self.delete, self.title)],
        ):
            with self.subTest(variant=len(variant)):
                self.assertEqual(music.edit_music(variant), ('absent', None))

    async def test_no_music_skips_delete(self):
        self.current = self.empty
        result = await self.drive()
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(self.actions[0], music.NEXT)
        self.assertNotIn(music.DELETE, self.actions)

    async def test_late_arriving_soundtrack_on_next_is_removed_once_before_advancing(self):
        # Real device-a 6-image editor: initial frames show "选择音乐", then Douyin
        # attaches an automatic soundtrack right as the worker clicks Next.
        self.current = self.empty
        self.loading = [self.empty, self.empty, self.selected]
        result = await self.drive()
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(self.actions, [music.DELETE, music.NEXT,
                                        music.PLUGIN + 'et_title_editor', music.PLUGIN + 'edt_content_editor'])
        self.assertEqual(self.actions.count(music.DELETE), 1)
        self.assertEqual(result['evidence']['music_check'], {'editor': 'absent', 'publish_page': 'unverified'})

    async def test_two_delete_nodes_block_worker_and_broker_even_if_one_disabled(self):
        self.current = self.selected + [dict(self.delete, node=999, enabled=False)]
        result = await self.drive()
        self.assertEqual((result['status'], result['reason']), ('blocked', music.AMBIGUOUS))
        for node in (self.delete, self.next_page):
            self.assertEqual((await self.click(node))['blocked'], music.AMBIGUOUS)
        self.assertEqual(self.actions, [])

    async def test_unchanged_editor_blocks_and_cannot_replay_or_advance(self):
        self.after_delete = self.selected
        result = await self.drive()
        self.assertEqual((result['status'], result['reason']), ('blocked', music.UNCONFIRMED))
        self.assertEqual((await self.click(self.delete))['blocked'], music.UNCONFIRMED)
        self.current = self.empty  # A later change is not the missing readback.
        self.assertEqual((await self.click(self.next_page))['blocked'], music.UNCONFIRMED)
        self.assertEqual(self.actions, [music.DELETE])

    async def test_read_failure_after_dispatch_blocks_without_replay(self):
        self.read_failure = True
        result = await self.drive()
        self.assertEqual((result['status'], result['reason']), ('blocked', music.UNCONFIRMED))
        self.assertEqual(self.actions, [music.DELETE])

    async def test_lost_ack_blocks_without_replay(self):
        self.dispatch_error = UnconfirmedAction('uncertain')
        result = await self.drive()
        self.assertEqual((result['status'], result['reason']), ('blocked', music.UNCONFIRMED))
        self.assertEqual((await self.click(self.delete))['blocked'], music.UNCONFIRMED)
        self.assertEqual(self.actions, [music.DELETE])

    async def test_multi_image_carousel_stale_observation_uses_target_match_for_delete_and_next(self):
        slides = lambda active: [
            dict(node=200 + i, package=music.PACKAGE, visible=True, enabled=True,
                 scrollable=False, password=False, clickable=True, editable=False,
                 selected=False, checked=(i == active), view=None, description='null',
                 text=f'图片{i}', bounds=[29 + (i - 1) * 172, 2102, 188 + (i - 1) * 172, 2207],
                 **{'class': 'android.widget.Button'})
            for i in range(1, 7)
        ]
        self.current = self.selected + slides(1)
        self.after_delete = self.empty + slides(3)
        calls = []

        async def animated_tree():
            self.frames += 1
            if self.current is not self.caption:
                base = self.empty if music.DELETE in [c[0] for c in calls if c[1] is None] else self.selected
                self.current = base + slides((self.frames % 6) + 1)
            return {'snapshot': f'frame-{self.frames}', 'nodes': self.current, 'control_epoch': self.epoch}

        async def animated_dispatch(action, target, value='', *, snapshot=None):
            calls.append((target['view'], snapshot))
            if target['view'] in (music.DELETE, music.NEXT) and snapshot is not None:
                raise UnconfirmedAction('Result: Bundle[{error=java.lang.Exception: stale observation}]')
            self.actions.append(target['view'])
            if target == self.delete:
                self.current = self.after_delete
            elif target == self.next_page:
                self.current = self.caption
            return {'dispatched': True}

        self.screen.tree = animated_tree
        self.screen.dispatch = AsyncMock(side_effect=animated_dispatch)
        result = await self.drive()
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(self.actions, [music.DELETE, music.NEXT,
                                        music.PLUGIN + 'et_title_editor', music.PLUGIN + 'edt_content_editor'])
        self.assertEqual(self.actions.count(music.DELETE), 1)
        self.assertEqual(result['evidence']['music_check'], {'editor': 'absent', 'publish_page': 'unverified'})

    async def test_stale_observation_blocks_on_single_image_or_non_indicator_change(self):
        # Single-image editor has no slide buttons: stale observation must never fall back.
        self.dispatch_error = UnconfirmedAction('Result: Bundle[{error=java.lang.Exception: stale observation}]')
        result = await self.drive()
        self.assertEqual((result['status'], result['reason']), ('blocked', music.UNCONFIRMED))
        self.assertEqual(self.actions, [music.DELETE])

        # Multi-image editor where a non-indicator node also changed: must also block.
        self.setUp()
        slides = [
            dict(node=200 + i, package=music.PACKAGE, visible=True, enabled=True,
                 scrollable=False, password=False, clickable=True, editable=False,
                 selected=False, checked=(i == 1), view=None, description='null',
                 text=f'图片{i}', bounds=[29 + (i - 1) * 172, 2102, 188 + (i - 1) * 172, 2207],
                 **{'class': 'android.widget.Button'})
            for i in range(1, 7)
        ]
        self.current = self.selected + slides
        extra = dict(node=999, package=music.PACKAGE, visible=True, enabled=True,
                     text='新弹层', view=None, bounds=[0, 0, 100, 100], **{'class': 'android.view.View'})
        stale_raised = False

        async def changing_dispatch(action, target, value='', *, snapshot=None):
            nonlocal stale_raised
            self.actions.append((target['view'], snapshot is not None))
            if not stale_raised:
                stale_raised = True
                self.current = self.selected + slides + [extra]
                raise UnconfirmedAction('Result: Bundle[{error=java.lang.Exception: stale observation}]')
            return {'dispatched': True}

        self.screen.dispatch = AsyncMock(side_effect=changing_dispatch)
        result = await self.drive()
        self.assertEqual((result['status'], result['reason']), ('blocked', music.UNCONFIRMED))
        self.assertEqual(self.actions, [(music.DELETE, True)])

    async def test_rejects_unsafe_and_stale_targets_without_input(self):
        for row in (self.by_view(music.PICKER), self.title, self.by_view(music.QUICK),
                    next(n for n in self.selected if n.get('text') == '下一步')):
            with self.assertRaises(PermissionError):
                await self.click(row)
        with self.assertRaises(PermissionError):
            await self.call('step', action='click', node=self.delete['node'])
        with self.assertRaises(ValueError):
            await self.click(dict(self.delete, bounds=[0, 0, 1, 1]))
        with self.assertRaises(PermissionError):
            await self.click(self.delete, send_key='invalid-send')
        self.assertFalse((await self.click(self.next_page))['dispatched'])
        self.current = self.caption
        with self.assertRaises(PermissionError):
            await self.click(next(n for n in self.caption if n.get('view') == music.PLUGIN + 'publish_container'))
        self.assertEqual(self.actions, [])

    async def test_caption_cannot_override_selected_music_or_reuse_old_epoch(self):
        self.current = self.empty
        self.assertTrue((await self.click(self.next_page))['dispatched'])
        self.current = self.caption + [self.title]
        composed = await self.call('compose')
        self.assertFalse(composed['preview_verified'])
        self.assertEqual(composed['music_check']['publish_page'], 'present')
        self.current = self.caption
        self.epoch += 1
        composed = await self.call('compose')
        self.assertFalse(composed['preview_verified'])
        self.assertEqual(composed['music_check'], dict(editor='unverified', publish_page='unverified'))
        self.current = self.caption + [dict(self.title, text='选择音乐')]
        self.assertTrue((await self.call('compose'))['preview_verified'])

    def test_partial_tree_or_conflicting_song_text_is_not_removal_proof(self):
        self.assertEqual(music.edit_music(self.caption), ('unverified', None))
        self.assertEqual(music.edit_music([n for n in self.selected if n != self.delete]), ('unverified', None))


class RealAfterDelete(unittest.TestCase):
    def test_real_device_a_page_after_delete_reads_absent(self):
        import json
        from pathlib import Path
        raw = json.loads((Path(__file__).parent / 'fixtures/douyin-edit-after-music-delete-device-a-3171.json').read_text())['nodes']
        nodes = [{'visible': True, 'enabled': True, 'password': False, 'package': music.PACKAGE, **n} for n in raw]
        self.assertEqual(music.edit_music(nodes), ('absent', None))
