import unittest

PUBLISH_CONFIG = {'publish_account_label': '示例账号'}
from unittest.mock import patch

from mopu.douyin_preview import PLUGIN, check_preview
from mopu.publish_recipes import douyin_photo_next
from mopu.publish_recovery import classify_list


PACKAGE = 'com.ss.android.ugc.aweme'


class DouyinCheckTests(unittest.TestCase):
    def test_owner_result_and_public_search_footer(self):
        def row(view, text):
            return dict(visible=True, package=PACKAGE, view=PACKAGE + view, text=text)
        title = '示例标题：进度条怎么对齐？'
        header = '.search_lite_plugin:id/search_more_desc'
        rows = [row(header, '找到你发过的1个相关视频'), row(':id/desc', title + '补充说明'),
                row(':id/2y', '示例账号'), row(':id/et_search_kw', '示例标题'),
                row(header, '视频、用户、音乐、话题、地点等')]
        self.assertEqual(classify_list(rows, title, '示例账号'), ('works', 'found'))
        for index, changes in [(0, {'text': '找到你喜欢的1个相关视频'}), (0, {'text': '未找到相关视频'}),
                               (1, {'text': '其他标题'}), (1, {'visible': False}),
                               (2, {'text': '其他作者'}), (2, {'package': 'other'}),
                               (3, {'text': '别的稿'})]:
            altered = rows.copy()
            altered[index] = dict(altered[index], **changes)
            self.assertEqual(classify_list(altered, title, '示例账号'), (None, 'unverified'))
        self.assertEqual(classify_list(rows + [rows[1]], title, '示例账号'), (None, 'unverified'))

    def test_photo_editor_next_only_with_exact_numbered_set(self):
        def button(text):
            return dict(package=PACKAGE, visible=True, enabled=True, text=text)
        next_page = button('下一步')
        rows = [button('图片1'), button('图片2'), button('朋友日常'), next_page]
        self.assertEqual(douyin_photo_next(rows, 2), next_page)
        self.assertIsNone(douyin_photo_next(rows, 3))
        self.assertIsNone(douyin_photo_next(rows + [next_page], 2))
        self.assertIsNone(douyin_photo_next(rows[:-1] + [button('发布')], 2))

    def test_preview_requires_exact_fields_and_counts_only_photo_strip(self):
        def row(kind, field, name, bounds):
            return f'{kind} {field} id="{PLUGIN}{name}" {bounds}'
        thumb = lambda box: row('ImageView', 'label="图片"', 'images_thumbnail', box)
        rows = [row('EditText', 'text="定稿"', 'et_title_editor', 'at=1,50 size=30x20'),
                row('EditText', 'text="一\\n二"', 'edt_content_editor', 'at=1,70 size=30x20'),
                row('FrameLayout', 'label="发布"', 'publish_container', 'at=10,90 size=25x15'),
                row('ImageView', 'label="重新选择照片"', 'open_photo_select_page', 'at=30,30 size=10x10'),
                thumb('at=10,0 size=20x20'), thumb('at=0,30 size=10x10'), thumb('at=15,30 size=10x10')]
        request = dict(title='定稿', body='一\n二', images=['a', 'b'])
        def run(lines, review=request):
            return check_preview([dict(type='text', text='\n'.join(lines))], review)['status']
        self.assertEqual(run(rows), 'preview')
        for index in (0, 1, 2, 3, 6):
            self.assertEqual(run(rows[:index] + rows[index+1:]), 'unverified')
        self.assertEqual(run(rows, dict(request, body='一')), 'unverified')


class SignedDisplayPreviewTests(unittest.IsolatedAsyncioTestCase):
    def test_signed_preview_creates_no_send_allowance(self):
        import tempfile
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from mopu.app import Console
        from mopu.tasks import Queue
        from mopu.publish_proof import sign, verify_proof

        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            queue = Queue(state / 'queue.json')
            console = SimpleNamespace(agents={'worker': {'name': 'worker'}}, state_dir=state)
            document = dict(job_id='preview-1', version_id='v3', intent='preview', platform='douyin',
                            account='示例账号', title='定稿', body='正文',
                            images=[dict(name='01.png', sha256='a'*64)], expires_at=int(time.time())+300)
            from mopu.publish_proof import load_key
            load_key(state, create=True)
            verified, _ = verify_proof(state, sign(state, document), config=PUBLISH_CONFIG)
            task = Console.publish_task(console, queue, verified, 'worker')
            self.assertEqual(task['task_limits']['delivery_ceiling'], 0)
            self.assertEqual(queue.stage(task)['max_deliveries'], 0)
            self.assertEqual(task['publish_review']['intent'], 'preview')
            publish = {k:v for k,v in document.items() if k != 'intent'}
            with self.assertRaises(PermissionError):
                Console.publish_task(console, queue, publish, 'worker')
            forged = dict(payload=sign(state, publish)['payload'], signature=sign(state, document)['signature'])
            with self.assertRaises(PermissionError):
                verify_proof(state, forged, config=PUBLISH_CONFIG)

    async def test_draft_driver_stops_before_submit_with_or_without_evidence(self):
        from unittest.mock import AsyncMock, patch
        from mopu.publish_worker import _drive
        plan = dict(steps=[dict(kind='check', key='preview_check'), dict(kind='submit', key='publish')])
        for verified, status in [(True,'preview'), (False,'blocked')]:
            call = AsyncMock(return_value=dict(title_visible=True, body_visible=True, preview_verified=verified))
            with patch('mopu.publish_recipes.recipe', return_value=plan):
                result = await _drive(None, 'worker', 'job', 'douyin', dict(grant_key='grant'),
                                      dict(images=['01.png']), call, mode='draft')
            self.assertEqual(result['status'], status)
            self.assertEqual(call.await_count, 1 if verified else 3)
            self.assertTrue(all(c.args == ('compose',) for c in call.await_args_list))

    async def test_signed_preview_never_dispatches_even_with_publish_mode(self):
        from mopu.multiscreen_publish import PublishOps
        with self.assertRaisesRegex(PermissionError, '预览任务不允许'):
            await PublishOps._send(None, {'_approved_review':{'intent':'preview'}},
                                   None, 'douyin', None, {}, {'mode':'publish'}, {})

    async def test_preview_ticket_rejects_publish_grant(self):
        from types import SimpleNamespace
        from mopu.app import Console
        doc = dict(intent='preview', expires_at=9999999999, platform='douyin',
                   account='示例账号', title='标题', body='正文', images=[])
        class Jobs:
            jobs = {'j':dict(id='j', agent='worker', task_id='t', kind='publish', _approved_review=doc)}
        console = SimpleNamespace(agents={'worker':{'name':'worker'}}, multiscreen_jobs=Jobs(),
                                  queue={'t':{}})
        payload = dict(operation='grant',job_id='j', account=doc['account'], title=doc['title'],
                       body=doc['body'], platform='douyin', selected_materials=[], mode='publish')
        with self.assertRaisesRegex(PermissionError, '发布动作'):
            await Console.publish_request(console,payload,'worker')

    async def test_guided_preview_only_finishes_with_compose_readback(self):
        from unittest.mock import AsyncMock
        from mopu.publish_session import ReviewSession
        evidence = dict(preview_verified=True, observation_id='preview-result', display=17)
        call = AsyncMock(return_value=evidence)
        session = ReviewSession({'preview_only': True}, call)
        for operation in ('submit','verify_work'):
            with self.assertRaises(PermissionError):
                await session.command({'operation': operation})
        call.assert_not_awaited()
        self.assertEqual(await session.command({'operation':'compose'}), evidence)
        self.assertEqual(session.result, {'status':'preview','evidence':evidence})


class PublishWorksLabelTest(unittest.TestCase):
    def test_preview_accepts_renamed_publish_button(self):
        import mopu.douyin_preview as dp
        rows = [({'type': 'FrameLayout', 'id': dp.PLUGIN + 'publish_container', 'label': '发作品'}, (0, 0, 1, 1), True)]
        with patch.object(dp, 'elements', return_value=rows), patch.object(dp, 'photo_strip', return_value=None):
            result = dp.check_preview([], {'title': 't', 'body': 'b', 'images': [{}]})
        self.assertTrue(result['checks']['editor'])


class DouyinEditPage3171(unittest.TestCase):
    """Real device-a Douyin 31.7.1 image-edit page between album and caption."""

    def frame(self):
        import json
        from pathlib import Path
        raw = json.loads((Path(__file__).parent / 'fixtures/douyin-edit-page-device-a-3171.json').read_text())['nodes']
        return [{'visible': True, 'enabled': True, 'password': False,
                 'package': 'com.ss.android.ugc.aweme', **n} for n in raw]

    def test_targets_only_next_step_container(self):
        from mopu.publish_recipes import douyin_photo_next
        node = douyin_photo_next(self.frame(), 1)
        self.assertEqual(node['view'], 'm.l.plugin.tools_plugin:id/fl_next_step')

    def test_multi_image_infini_editor_still_targets_next_step_container(self):
        from mopu.publish_recipes import douyin_photo_next
        slides = [dict(node=200 + i, package='com.ss.android.ugc.aweme', visible=True,
                       enabled=True, clickable=True, text=f'图片{i}',
                       **{'class': 'android.widget.Button'}) for i in range(1, 7)]
        node = douyin_photo_next(self.frame() + slides, 6)
        self.assertEqual(node['view'], 'm.l.plugin.tools_plugin:id/fl_next_step')

    def test_refuses_without_edit_page_label_or_with_duplicate_button(self):
        from mopu.publish_recipes import douyin_photo_next
        for change in ('no_page', 'no_label', 'two_buttons', 'quick_overlaps'):
            with self.subTest(change=change):
                nodes = self.frame()
                by = lambda leaf: [n for n in nodes if str(n.get('view') or '').endswith('/' + leaf)]
                if change == 'no_page':
                    nodes = [n for n in nodes if n not in by('edit_page_container')]
                if change == 'no_label':
                    nodes = [n for n in nodes if n.get('text') != '下一步']
                if change == 'two_buttons':
                    nodes.append({**by('fl_next_step')[0], 'node': 900})
                if change == 'quick_overlaps':
                    by('infini_quick_publish')[0]['bounds'] = list(by('fl_next_step')[0]['bounds'])
                self.assertIsNone(douyin_photo_next(nodes, 1))
