"""Offline concurrency and reclaim tests for publish screens.

No device, no ADB, no network: every transport call is a fake. These tests
pin the properties that make concurrent publishing safe:

* a publish worker can start and drive its displays while another agent holds
  the exclusive whole-phone lease;
* grants are job/route/manuscript/account bound and cannot be borrowed;
* the shared bridge registry is merged under one lock, foreign rows survive,
  and a failed registry read never overwrites the whole table;
* reclaiming one screen closes only that screen;
* a grant alone cannot submit: the import ledger and compose readback gate it;
* reverse ports are owned, so teardown never removes a sibling's mapping.
"""
import asyncio
import json
import tempfile
import time
import unittest

PUBLISH_CONFIG = {'publish_account_label': '示例账号'}
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from mopu.multiscreen_publish import (
    DisplayCoordinator, LIMITS, PUBLISH_SCREEN_MAX, PUBLISH_SCREEN_TOTAL_MAX,
    PublishBackend, PublishGrants, PublishScreen, text_digest,
)
from mopu.publish_proof import key_path, sign, verify_proof


def make_grant_request(job_id, platform='xhs', body='正文', title='标题', **over):
    images = [{'name': '01.png', 'sha256': 'a' * 64, 'bytes': 10},
              {'name': '02.png', 'sha256': 'b' * 64, 'bytes': 20}]
    payload = json.dumps({'title': title, 'body': body}, sort_keys=True, ensure_ascii=False)
    import hashlib
    request = {'job_id': job_id, 'platform': platform, 'account': '示例账号',
               'title': title, 'body': body, 'selected_materials': images,
               'actions': [{'action': 'wait', 'seconds': 1}], 'mode': 'publish',
               'manuscript_sha256': hashlib.sha256(payload.encode()).hexdigest(),
               'grant_key': f'grant-{job_id}-{platform}'}
    request.update(over)
    return request


class FakeQueue:
    """Explicit stand-in for the broker queue: no Mock auto-attribute traps."""

    def __init__(self):
        self.generation = 7
        self.lease = {'expires': time.monotonic() + 60, 'agent': 'jobseeker', 'task': 'other'}
        self.task = {'id': 'task-pub'}
        self.saved = 0
        self.deliveries = []
        self.confirmed = []

    def get(self, ident):
        return self.task

    def save(self):
        self.saved += 1

    def begin_delivery(self, task, key, display=None):
        self.deliveries.append({'key': key, 'display': display})
        task.setdefault('deliveries', []).append({'key': key, 'outcome': 'uncertain', 'display': display})
        task['pending_delivery'] = key

    def confirm_delivery(self, task, key, outcome, receipt):
        self.confirmed.append({'key': key, 'outcome': outcome})
        return {'key': key, 'outcome': outcome}


class FakeConsole:
    def __init__(self, state):
        self.state_dir = Path(state)
        self.op = asyncio.Lock()
        self.origin = 'http://127.0.0.1:59999'
        self.observations = Mock()
        self.observations.record.return_value = {'id': 'obs-1'}
        self.observations.records = {'obs-1': {}}
        self.observations.receipt.return_value = {'verification': 'assistant_verified', 'checks': []}
        self.queue = FakeQueue()
        self.device = Mock()
        self.device.serial = 'SERIAL'
        self.device.connected = True
        self.device.background_mode = True
        self.device.config = {'host_transport': 'tcp', 'publish_account_label': '示例账号'}
        self.device.adb = AsyncMock(return_value='')
        self.agents = {}
        self.multiscreen_jobs = Mock()
        self.multiscreen_jobs.save = Mock()
        self.multiscreen_jobs.displays = DisplayCoordinator(self)


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.c = FakeConsole(self.tmp.name)
        self.d = self.c.multiscreen_jobs.displays

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_publish_limit_two_and_total_six(self):
        for display in (1, 2):
            await self.d.claim({'id': 'j1'}, 'publish', display)
        with self.assertRaises(PermissionError):
            await self.d.claim({'id': 'j1'}, 'publish', 3)
        for display in (3, 4):
            await self.d.claim({'id': 'j2'}, 'legacy', display)
        for display in (5, 6):
            await self.d.claim({'id': 'j3'}, 'legacy', display)
        self.assertEqual(self.d.total(), PUBLISH_SCREEN_TOTAL_MAX)
        with self.assertRaises(PermissionError):
            await self.d.claim({'id': 'j4'}, 'publish', 7)

    async def test_claim_never_steals_another_job_display(self):
        await self.d.claim({'id': 'j1'}, 'publish', 3)
        with self.assertRaises(PermissionError):
            await self.d.claim({'id': 'j2'}, 'publish', 3)
        self.assertEqual(self.d.owners(3), 'j1')

    async def test_single_screen_reclaim_leaves_siblings(self):
        job = {'id': 'j1'}
        for display in (3, 4):
            await self.d.claim(job, 'publish', display)
        await self.d.adopt(job, 3, {'id': 3, 'app': '小红书'})
        await self.d.adopt(job, 4, {'id': 4, 'app': '抖音'})
        closed = []
        class Screen:
            def __init__(self, display):
                self.display = display
            async def close(self):
                closed.append(self.display)
                return {'closed': True}
        self.d.screens[3] = Screen(3)
        self.d.screens[4] = Screen(4)
        result = await self.d.release(job, 3)
        self.assertEqual(closed, [3])
        self.assertEqual(result['remaining_owned'], [4])
        self.assertIn(4, self.d.owned)
        self.assertEqual([row['id'] for row in self.d.rows_for(job)], [4])

    async def test_release_refuses_foreign_display(self):
        await self.d.claim({'id': 'j1'}, 'publish', 3)
        with self.assertRaises(PermissionError):
            await self.d.release({'id': 'j2'}, 3)


class GrantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.c = FakeConsole(self.tmp.name)
        self.g = PublishGrants(self.c)
        self.job = {'id': 'job1', 'task_id': 'task-pub', 'agent': 'worker', 'generation': 7}
        self.task = {'id': 'task-pub'}

    def tearDown(self):
        self.tmp.cleanup()

    def test_grant_binds_job_route_account_manuscript_and_materials(self):
        grant = self.g.bind(self.job, self.task, 'worker', 'xhs',
                            make_grant_request('job1'), 'token')
        self.assertEqual(grant['job_id'], 'job1')
        self.assertEqual(grant['route'], 'xhs')
        self.assertEqual(grant['account'], '示例账号')
        self.assertEqual(grant['platform'], 'com.xingin.xhs')
        self.assertEqual(len(grant['material_ids']), 2)
        self.assertEqual(grant['body_sha256'], text_digest('正文'))

    def test_grant_rejects_tampered_manuscript(self):
        with self.assertRaises(PermissionError):
            self.g.bind(self.job, self.task, 'worker', 'xhs',
                        make_grant_request('job1', manuscript_sha256='c' * 64), 'token')

    def test_grant_rejects_other_job_and_account(self):
        with self.assertRaises(PermissionError):
            self.g.bind(self.job, self.task, 'worker', 'xhs',
                        make_grant_request('other-job'), 'token')
        with self.assertRaises(PermissionError):
            self.g.bind(self.job, self.task, 'worker', 'xhs',
                        make_grant_request('job1', account='别人的号'), 'token')

    def test_grant_rejects_stale_generation_and_missing_lease(self):
        stale = {'id': 'job1', 'task_id': 'task-pub', 'agent': 'worker', 'generation': 6}
        with self.assertRaises(PermissionError):
            self.g.bind(stale, self.task, 'worker', 'xhs', make_grant_request('job1'), 'token')
        self.c.queue.lease = None
        with self.assertRaises(PermissionError):
            self.g.bind(self.job, self.task, 'worker', 'xhs', make_grant_request('job1'), 'token')

    def test_duplicate_material_is_rejected_not_deduplicated(self):
        request = make_grant_request('job1')
        request['selected_materials'] = [{'name': 'a.png', 'sha256': 'a' * 64},
                                         {'name': 'b.png', 'sha256': 'a' * 64}]
        with self.assertRaises(ValueError):
            self.g.bind(self.job, self.task, 'worker', 'xhs', request, 'token')

    def test_grant_is_idempotent_only_for_identical_request(self):
        request = make_grant_request('job1')
        first = self.g.bind(self.job, self.task, 'worker', 'xhs', request, 'token')
        again = self.g.bind(self.job, self.task, 'worker', 'xhs', request, 'token')
        self.assertIs(first, again)
        with self.assertRaises(PermissionError):
            self.g.bind(self.job, self.task, 'worker', 'xhs',
                        make_grant_request('job1', body='改过的正文'), 'token')

    def test_attach_refuses_primary_display_and_other_job(self):
        grant = self.g.bind(self.job, self.task, 'worker', 'xhs', make_grant_request('job1'), 't')
        with self.assertRaises(PermissionError):
            self.g.attach(grant, self.job, 0)
        self.c.multiscreen_jobs.displays.owned[9] = 'other-job'
        with self.assertRaises(PermissionError):
            self.g.attach(grant, self.job, 9)

    def test_revoke_blocks_further_use(self):
        grant = self.g.bind(self.job, self.task, 'worker', 'xhs', make_grant_request('job1'), 't')
        self.g.revoke(grant['grant_key'], 'test')
        with self.assertRaises(PermissionError):
            self.g.get(grant['grant_key'])


class RegistryMergeTests(unittest.IsolatedAsyncioTestCase):
    """Shared registry: one lock, foreign rows preserved, fail closed."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.c = FakeConsole(self.tmp.name)
        self.job = {'id': 'job-pub', 'task_id': 'task-pub', 'agent': 'worker',
                    'generation': 7, 'screens': [], 'displays': {}}
        self.c.multiscreen_jobs.displays.registry['job-pub'] = {}
        self.b = PublishBackend(self.c, self.job, lambda *a, **k: {'id': 'task-pub'})
        self.published = []
        async def bridge(method, arg=None, display=None):
            if method == 'status':
                return {'screens': self.device_rows}
            if method == 'publish':
                self.published.append(arg)
                return {'ok': True}
            return {'ok': True}
        self.b.bridge = bridge
        self.device_rows = []

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_foreign_rows_survive_our_write(self):
        self.c.multiscreen_jobs.displays.owned[4] = 'job-pub'
        self.c.multiscreen_jobs.displays.owned[9] = 'job-other'
        await self.c.multiscreen_jobs.displays.adopt(self.job, 4, {'id': 4, 'app': '小红书'})
        self.device_rows = [{'id': 9, 'app': '招聘平台 A'}, {'id': 4, 'app': '小红书'}]
        result = await self.b.publish_rows()
        written = self.published[-1]
        self.assertEqual([row['id'] for row in written], [9, 4])
        self.assertEqual(written[0]['app'], '招聘平台 A')
        self.assertEqual(result['preserved_foreign_rows'], [9])

    async def test_unknown_legacy_row_is_preserved(self):
        self.c.multiscreen_jobs.displays.owned[4] = 'job-pub'
        await self.c.multiscreen_jobs.displays.adopt(self.job, 4, {'id': 4})
        self.device_rows = [{'id': 12, 'app': '旧式任务屏'}]
        await self.b.publish_rows()
        self.assertEqual([row['id'] for row in self.published[-1]], [12, 4])

    async def test_failed_registry_read_does_not_overwrite_table(self):
        self.c.multiscreen_jobs.displays.owned[4] = 'job-pub'
        await self.c.multiscreen_jobs.displays.adopt(self.job, 4, {'id': 4})
        async def broken(method, arg=None, display=None):
            if method == 'status':
                raise RuntimeError('bridge unavailable')
            self.published.append(arg)
        self.b.bridge = broken
        with self.assertRaises(RuntimeError):
            await self.b.publish_rows()
        self.assertEqual(self.published, [])

    async def test_malformed_registry_read_is_refused(self):
        self.c.multiscreen_jobs.displays.owned[4] = 'job-pub'
        await self.c.multiscreen_jobs.displays.adopt(self.job, 4, {'id': 4})
        async def malformed(method, arg=None, display=None):
            if method == 'status':
                return {'screens': 'not-a-list'}
            self.published.append(arg)
        self.b.bridge = malformed
        with self.assertRaises(RuntimeError):
            await self.b.publish_rows()
        self.assertEqual(self.published, [])

    async def test_interleaved_writers_do_not_lose_rows(self):
        other = {'id': 'job-other', 'task_id': 't2', 'agent': 'x', 'generation': 7,
                 'screens': [], 'displays': {}}
        other_backend = PublishBackend(self.c, other, lambda *a, **k: {'id': 't2'})
        self.c.multiscreen_jobs.displays.owned[4] = 'job-pub'
        self.c.multiscreen_jobs.displays.owned[5] = 'job-other'
        await self.c.multiscreen_jobs.displays.adopt(self.job, 4, {'id': 4, 'app': '小红书'})
        await self.c.multiscreen_jobs.displays.adopt(other, 5, {'id': 5, 'app': '抖音'})
        self.device_rows = [{'id': 4, 'app': '小红书'}, {'id': 5, 'app': '抖音'}]
        async def other_bridge(method, arg=None, display=None):
            if method == 'status':
                return {'screens': list(self.device_rows)}
            if method == 'publish':
                self.published.append(arg)
                self.device_rows = list(arg)
            return {'ok': True}
        async def our_bridge(method, arg=None, display=None):
            if method == 'status':
                return {'screens': list(self.device_rows)}
            if method == 'publish':
                self.published.append(arg)
                self.device_rows = list(arg)
            return {'ok': True}
        other_backend.bridge = other_bridge
        self.b.bridge = our_bridge
        await asyncio.gather(self.b.publish_rows(), other_backend.publish_rows())
        self.assertEqual(sorted(row['id'] for row in self.device_rows), [4, 5])


class ImportGateTests(unittest.IsolatedAsyncioTestCase):
    """A grant is not proof of delivery: import ledger + compose gate submit."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.c = FakeConsole(self.tmp.name)
        self.job = {'id': 'job1', 'task_id': 'task-pub', 'agent': 'worker',
                    'generation': 7, 'screens': [], 'displays': {}, 'publish_routes': ['xhs']}
        self.c.multiscreen_jobs.displays.registry['job-pub'] = {}
        self.c.multiscreen_jobs.jobs = {'job1': self.job}
        self.b = PublishBackend(self.c, self.job, lambda *a, **k: {'id': 'task-pub'})
        self.job['_backend'] = self.b
        self.grants = PublishGrants(self.c)
        self.c.multiscreen_jobs.grants = self.grants
        self.c.multiscreen_jobs.guard = Mock()
        self.c.multiscreen_jobs.public = lambda job: {'id': job['id']}
        self.c.multiscreen_jobs.handle = AsyncMock(return_value={'id': 'job-pub'})
        self.grant = self.grants.bind(self.job, {'id': 'task-pub'}, 'worker', 'xhs',
                                       make_grant_request('job1'), 't')
        self.screen = Mock()
        self.screen.display = 4
        self.b.routes['xhs'] = {'screen': self.screen, 'component': 'c'}
        self.c.multiscreen_jobs.displays.owned[4] = 'job1'
        self.grants.attach(self.grant, self.job, 4)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def ops(self):
        from mopu.multiscreen_publish import PublishOps
        # The manager must expose the real console; a bare Mock would silently
        # resolve .c to a different object and hide delivery recording.
        self.c.multiscreen_jobs.c = self.c
        return PublishOps(self.c.multiscreen_jobs)

    async def test_submit_refused_without_import_ledger(self):
        with self.assertRaises(PermissionError) as caught:
            await self.ops()._send(self.job, self.screen, 'xhs', {'node': 1},
                                   {'id': 'task-pub'}, self.grant, {'send_key': 'k' * 10})
        self.assertIn('素材', str(caught.exception))
        self.assertEqual(self.c.queue.deliveries, [])

    async def test_submit_refused_without_compose_readback(self):
        self.b.materials.data['imports'] = {'xhs': {
            m: {'material_id': m, 'name': n, 'sha256': m.split(':')[0], 'order': i,
                'verified': True}
            for i, (m, n) in enumerate([('a' * 64 + ':01.png', '01.png'),
                                        ('b' * 64 + ':02.png', '02.png')])}}
        with self.assertRaises(PermissionError) as caught:
            await self.ops()._send(self.job, self.screen, 'xhs', {'node': 1},
                                   {'id': 'task-pub'}, self.grant, {'send_key': 'k' * 10})
        self.assertIn('正文', str(caught.exception))
        self.assertEqual(self.c.queue.deliveries, [])

    async def test_submit_refused_when_import_order_differs(self):
        self.job['_compose'] = {'route': 'xhs', 'grant_key': self.grant['grant_key'],
                                 'body_sha256': self.grant['body_sha256'],
                                 'title_sha256': self.grant['title_sha256']}
        self.b.materials.data['imports'] = {'xhs': {
            m: {'material_id': m, 'name': n, 'sha256': m.split(':')[0], 'order': i,
                'verified': True}
            for i, (m, n) in enumerate([('b' * 64 + ':02.png', '02.png'),
                                        ('a' * 64 + ':01.png', '01.png')])}}
        with self.assertRaises(PermissionError):
            await self.ops()._send(self.job, self.screen, 'xhs', {'node': 1},
                                   {'id': 'task-pub'}, self.grant, {'send_key': 'k' * 10})
        self.assertEqual(self.c.queue.deliveries, [])

    async def test_submit_allowed_only_after_both_gates(self):
        self.job['_compose'] = {'route': 'xhs', 'preview_verified': True, 'grant_key': self.grant['grant_key'],
                                 'body_sha256': self.grant['body_sha256'],
                                 'title_sha256': self.grant['title_sha256']}
        self.b.materials.data['imports'] = {'xhs': {
            m: {'material_id': m, 'name': n, 'sha256': m.split(':')[0], 'order': i,
                'verified': True}
            for i, (m, n) in enumerate([('a' * 64 + ':01.png', '01.png'),
                                        ('b' * 64 + ':02.png', '02.png')])}}
        self.job['_profile_grant'] = self.grant['grant_key']
        self.job['_approved_review'] = {'version_id':'v1','job_id':'fixture'}
        async def dispatched(*_args,before_dispatch,**_kwargs):
            before_dispatch()
            return {'dispatched':True}
        self.screen.dispatch = AsyncMock(side_effect=dispatched)
        with self.assertRaisesRegex(PermissionError, '发送的任务'):
            await self.ops()._send(self.job, self.screen, 'xhs', {'node': 1},
                                   {'id': 'task-pub'}, self.grant, {'send_key':'xhs-v1-fixture'})
        self.screen.dispatch.assert_not_awaited()
        policy = self.c.state_dir / 'review-publisher.enabled'
        async def submit():
            return await self.ops()._send(self.job, self.screen, 'xhs', {'node': 1},
                                          {'id':'task-pub'}, self.grant, {'send_key':'xhs-v1-fixture'})
        for text in ['', '{}', '{"authorized_jobs":{}}', '{"authorized_jobs":{"xhs":"other"}}',
                     '{"mode":"review_click","authorized_jobs":{}}']:
            policy.write_text(text)
            with self.assertRaises(PermissionError):
                await submit()
        proof = self.job['_approved_review']
        proof.update(review_document_id='doc-a',review_account_id='handleA',account='示例账号',platform='douyin',expires_at=time.time()+120)
        with self.assertRaises(PermissionError):
            await submit()
        proof.update(platform='xhs',expires_at=time.time()-1)
        with self.assertRaises(PermissionError):
            await submit()
        proof.update(expires_at=time.time()+120)
        policy.write_text('{"authorized_jobs":{"xhs":"fixture"}}')
        with self.assertRaises(PermissionError):
            await submit()
        policy.write_text('{"mode":"review_click","authorized_jobs":{},"account_ids":{"xhs":"handleA"}}')
        with self.assertRaises(PermissionError):
            await submit()
        self.job['_profile_account_id'] = 'handleA'
        with self.assertRaises(PermissionError):
            await submit()  # legacy flag cannot authorize web mode
        policy.unlink()
        self.c.device.config['review_publisher'] = {'account_ids':{'xhs':'handleA'}}
        self.job['_clean_start'] = {'xhs'}
        self.job['_app_versions'] = {'xhs':'9.8.7'}
        from mopu.publish_recipes import recipe, record_pairing
        self.job['_recipes'] = {'xhs':record_pairing(self.c.state_dir/'recipes','xhs','9.8.7',recipe('xhs'))}
        self.b.read_app_version = AsyncMock(return_value='9.8.7')
        self.screen.dispatch.assert_not_awaited()
        result = await self.ops()._send(self.job, self.screen, 'xhs', {'node': 1},
                                        {'id': 'task-pub'}, self.grant, {'send_key': 'xhs-v1-fixture'})
        self.assertTrue(result['dispatched'])
        self.assertEqual(len(self.c.queue.deliveries), 1)
        self.screen.dispatch.assert_awaited_once()


class ReverseOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_teardown_removes_only_own_reverse_port(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            c = FakeConsole(tmp.name)
            job = {'id': 'job-pub', 'task_id': 't', 'agent': 'w', 'generation': 7,
                   'screens': [], 'displays': {}, 'reverse_port': 59999}
            c.multiscreen_jobs.displays.registry['job-pub'] = {}
            b = PublishBackend(c, job, lambda *a, **k: {'id': 't'})
            b.reverse_port = 59999
            removed = []
            async def adb(*args):
                tail = args[2:]
                if tail[:2] == ('reverse', '--remove'):
                    removed.append(tail[2])
                    return ''
                if tail[:2] == ('reverse', '--list'):
                    return 'tcp:59999 tcp:60000'
                return ''
            c.device.adb = AsyncMock(side_effect=adb)
            c.device.shell = AsyncMock(return_value='')
            b.entered = False
            await b.close()
            self.assertEqual(removed, ['tcp:59999'])
        finally:
            tmp.cleanup()

    async def test_teardown_leaves_foreign_reverse_port(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            c = FakeConsole(tmp.name)
            job = {'id': 'job-pub', 'task_id': 't', 'agent': 'w', 'generation': 7,
                   'screens': [], 'displays': {},
                   'reverse_port': 60001}
            c.multiscreen_jobs.displays.registry['job-pub'] = {}
            b = PublishBackend(c, job, lambda *a, **k: {'id': 't'})
            b.reverse_port = 60000
            removed = []
            async def adb(*args):
                if args[:2] == ('reverse', '--remove'):
                    removed.append(args[2])
                return ''
            c.device.adb = AsyncMock(side_effect=adb)
            b.entered = False
            await b.close()
            self.assertEqual(removed, [])
        finally:
            tmp.cleanup()


class ProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        key_path(self.state).write_bytes(b'k' * 32)
        key_path(self.state).chmod(0o600)

    def tearDown(self):
        self.tmp.cleanup()

    def document(self, **over):
        base = {'job_id': 'review-1', 'version_id': 'v3', 'platform': 'xhs',
                'account': '示例账号', 'title': '标题', 'body': '正文',
                'images': [{'name': '01.png', 'sha256': 'a' * 64},
                            {'name': '02.png', 'sha256': 'b' * 64}],
                'expires_at': time.time() + 600}
        base.update(over)
        return base

    def test_valid_proof_verifies_and_returns_document(self):
        proof = sign(self.state, self.document())
        document, signature = verify_proof(self.state, proof, [], config=PUBLISH_CONFIG)
        self.assertEqual(document['version_id'], 'v3')
        self.assertEqual(signature, proof['signature'])

    def test_identity_comes_from_unique_profile_header_fields(self):
        from mopu.multiscreen_publish import profile_header_matches, ROUTES
        # From device-a owner profile observations on Nov 23 (XHS) and Nov 29 (Douyin).
        for route, nick, handle, label in [
                ('xhs', 'profile_new_page_avatar_card_nickname', 'profile_new_page_avatar_card_redid', '小红书号'),
                ('douyin', 'jdn', 'p6_', '抖音号')]:
            prefix = ROUTES[route]['package'] + ':id/'
            name = {'view': prefix + nick, 'text': '示例账号'}
            number = {'view': prefix + handle, 'text': label + '： target'}
            def matches(nodes):
                return profile_header_matches(nodes, route, '示例账号', 'target')
            self.assertTrue(matches([name, number]))
            for change in [{'text': label + '：target2'}, {'text': 'target'}, {'view': prefix + 'work_title'}]:
                self.assertFalse(matches([name, number | change]))
            self.assertFalse(matches([name | {'view': prefix + 'work_title'}, number]))
            self.assertFalse(matches([name, number, number | {'text': label + '：other'}]))

    def test_web_click_binds_document_id(self):
        proof = sign(self.state,self.document(review_document_id='doc-a',review_account_id='handleA',review_issued_at=time.time()-100))
        self.assertEqual(verify_proof(self.state,proof, config=PUBLISH_CONFIG)[0]['review_document_id'],'doc-a')
        other = sign(self.state,self.document(review_document_id='doc-b',review_account_id='handleA',review_issued_at=time.time()-100))
        with self.assertRaises(PermissionError):
            verify_proof(self.state,{'payload':other['payload'], 'signature':proof['signature']}, config=PUBLISH_CONFIG)

    def test_signature_covers_text_and_image_order(self):
        proof = sign(self.state, self.document())
        # Same signature, different text: the payload must be re-signed, so
        # reusing an old signature with new text is refused.
        other_text = sign(self.state, self.document(version_id='v4'))
        forged = {'payload': other_text['payload'], 'signature': proof['signature']}
        with self.assertRaises(PermissionError):
            verify_proof(self.state, forged, [], config=PUBLISH_CONFIG)
        swapped = self.document(images=[{'name': '02.png', 'sha256': 'b' * 64},
                                        {'name': '01.png', 'sha256': 'a' * 64}])
        other = sign(self.state, swapped)
        with self.assertRaises(PermissionError):
            verify_proof(self.state, {'payload': proof['payload'],
                                      'signature': other['signature']}, [], config=PUBLISH_CONFIG)

    def test_expired_and_replayed_proofs_are_refused(self):
        expired = sign(self.state, self.document(expires_at=time.time() - 1))
        with self.assertRaises(PermissionError):
            verify_proof(self.state, expired, [], config=PUBLISH_CONFIG)
        proof = sign(self.state, self.document())
        seen = []
        verify_proof(self.state, proof, seen, config=PUBLISH_CONFIG)
        seen.append(proof['signature'])
        with self.assertRaises(PermissionError):
            verify_proof(self.state, proof, seen, config=PUBLISH_CONFIG)

    def test_key_permissions_are_enforced(self):
        key_path(self.state).chmod(0o644)
        with self.assertRaises(PermissionError):
            verify_proof(self.state, sign(self.state, self.document()), [], config=PUBLISH_CONFIG)

    def test_missing_key_is_refused_not_generated(self):
        path = key_path(self.state)
        path.unlink()
        with self.assertRaises(PermissionError):
            verify_proof(self.state, {'payload': 'e30', 'signature': 'a' * 64}, [], config=PUBLISH_CONFIG)


class RecipeTests(unittest.TestCase):
    """The recipe must not degenerate into "look at the screen"."""

    def test_every_channel_recipe_is_explicit_and_unverified(self):
        from mopu.publish_recipes import PLATFORMS, recipe
        for platform in sorted(PLATFORMS):
            plan = recipe(platform)
            self.assertFalse(plan['verified'], platform)
            self.assertTrue(plan['note'], platform)
            kinds = [step['kind'] for step in plan['steps']]
            for required in ('click', 'pick', 'text', 'check', 'submit', 'verify'):
                self.assertIn(required, kinds, f'{platform} 缺少 {required} 步骤')
            self.assertEqual(kinds.count('submit'), 1, f'{platform} 只能有一次发送')
            self.assertEqual(kinds[-1], 'verify', f'{platform} 最后一步必须是作品回查')

    def test_recipe_confirms_account_on_own_profile_first(self):
        from mopu.publish_recipes import recipe
        for platform in ('xhs', 'douyin'):
            first = recipe(platform)['steps'][0]
            self.assertEqual(first['key'], 'profile')
            self.assertEqual(first.get('expect'), 'account_label')

    def test_recipe_checks_preview_count_before_submit(self):
        from mopu.publish_recipes import recipe
        for platform in ('xhs', 'douyin'):
            kinds = [s['kind'] for s in recipe(platform)['steps']]
            self.assertLess(kinds.index('check'), kinds.index('submit'))
            self.assertLess(kinds.index('pick'), kinds.index('check'))

    def test_locate_is_exact_and_refuses_ambiguity(self):
        from mopu.publish_recipes import locate
        nodes = [{'node': 1, 'visible': True, 'enabled': True, 'text': '发布笔记'},
                 {'node': 2, 'visible': True, 'enabled': True, 'text': '发布笔记'}]
        self.assertIsNone(locate(nodes, {'label': '发布笔记'}))
        self.assertEqual(locate([nodes[0]], {'label': '发布笔记'})['node'], 1)
        self.assertIsNone(locate(nodes, {'label': '不存在'}))

    def test_profile_tab_chooses_labelled_xhs_tab_and_rejects_duplicate_buttons(self):
        from mopu.publish_recipes import locate_profile_tab
        tab = {'node': 1, 'package': 'com.xingin.xhs', 'visible': True, 'enabled': True,
               'clickable': True, 'description': '我', 'view': 'com.xingin.xhs:id/index_me'}
        label = {**tab, 'node': 2, 'clickable': False, 'view': 'com.xingin.xhs:id/tab_title'}
        self.assertEqual(locate_profile_tab([label, tab], 'xhs'), (tab, None))
        self.assertEqual(locate_profile_tab([tab, {**tab, 'node': 3}], 'xhs'),
                         (None, 'profile_tab_ambiguous'))
        self.assertEqual(locate_profile_tab([{**tab, 'description': '其他'}], 'xhs'),
                         (None, 'profile_tab_missing'))

    def test_create_tab_requires_xhs_bottom_navigation_and_exact_resource(self):
        from mopu.publish_recipes import xhs_create_tab
        base = {'package': 'com.xingin.xhs', 'visible': True, 'enabled': True, 'clickable': True}
        def tab(name, description):
            return {**base, 'view': 'com.xingin.xhs:id/index_' + name, 'description': description}
        home, me, post = tab('home', '首页'), tab('me', '我'), tab('post', '发布')
        send = {**post, 'view': 'com.xingin.xhs:id/submit'}
        self.assertEqual(xhs_create_tab([home, me, post, send]), post)
        self.assertIsNone(xhs_create_tab([home, me, send]))
        self.assertIsNone(xhs_create_tab([post]))
        self.assertIsNone(xhs_create_tab([home, me, post, post]))

    def test_profile_tab_ignores_other_apps_and_preserves_exact_labels(self):
        from mopu.publish_recipes import locate_profile_tab
        tab = {'node': 1, 'package': 'com.ss.android.ugc.aweme', 'visible': True,
               'enabled': True, 'description': '我的'}
        others = [{**tab, 'package': 'com.xingin.xhs'}, {**tab, 'visible': False},
                  {**tab, 'description': '我的收藏'}, {**tab, 'enabled': False}]
        self.assertEqual(locate_profile_tab(others, 'douyin'), (None, 'profile_tab_missing'))
        self.assertEqual(locate_profile_tab([*others, tab], 'douyin'), (tab, None))

    def test_locate_ignores_hidden_disabled_and_password_nodes(self):
        from mopu.publish_recipes import locate
        for over in ({'visible': False}, {'enabled': False}, {'password': True}):
            node = {'node': 1, 'visible': True, 'enabled': True, 'text': '我', **over}
            self.assertIsNone(locate([node], {'label': '我'}), over)


class PublishClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_step_keeps_click_separate_from_rpc_action(self):
        from mopu.mcp import Client
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'endpoint.json').write_text('{}')
            client = Client(root, 'publisher', 'publisher')
            client.endpoint = {}
            client.identity = {'token': 'test'}
            client.post = AsyncMock(return_value={})
            await client.request('publish', {'operation': 'step', 'action': 'click'})
            wire = client.post.await_args.args[0]
            self.assertEqual((wire['action'], wire['publish_action']), ('publish', 'click'))


class WorkerVerifyTests(unittest.TestCase):
    """published requires the own-work page, not any URL in the app."""

    def test_own_work_url_accepts_known_hosts_only(self):
        from mopu.publish_worker import _own_work_url
        self.assertIsNone(_own_work_url('看到别人分享 https://example.com/post'))
        self.assertEqual(_own_work_url('https://www.xiaohongshu.com/explore/1'),
                         'https://www.xiaohongshu.com/explore/1')
        self.assertEqual(_own_work_url('https://v.douyin.com/abc/'),
                         'https://v.douyin.com/abc/')

    def test_review_state_is_reported_verbatim(self):
        from mopu.publish_worker import _review_state
        self.assertEqual(_review_state('作品 审核中'), '审核中')
        self.assertIsNone(_review_state('没有状态词'))

    def test_worker_rejects_images_not_matching_signed_hashes(self):
        import tempfile, os
        from mopu.publish_worker import load_review
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'a.png'
            path.write_bytes(b'image-bytes')
            document = {'proof': {}, 'job_id': 'j', 'version_id': 'v',
                        'platform': 'xhs', 'account': '示例账号',
                        'title': 't', 'body': 'b',
                        'images': [{'path': str(path), 'sha256': '0' * 64}]}
            with self.assertRaises(PermissionError):
                load_review(document)


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_refuses_while_send_is_pending(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            c = FakeConsole(tmp.name)
            job = {'id': 'job1', 'task_id': 't', 'agent': 'w', 'generation': 7,
                   'screens': [], 'displays': {},
                   '_pending_send': {'route': 'xhs', 'key': 'k'}}
            c.multiscreen_jobs.displays.registry['job1'] = {}
            b = PublishBackend(c, job, lambda *a, **k: {'id': 't'})
            b.materials.data['imports'] = {'xhs': {'x': {'name': 'a.png'}}}
            result = await b.materials.cleanup()
            self.assertEqual(result['routes'][0]['reason'], 'pending_send_unconfirmed')
            self.assertEqual(result['routes'][0]['removed'], 0)
        finally:
            tmp.cleanup()

    async def test_cleanup_reports_verified_absence(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            c = FakeConsole(tmp.name)
            job = {'id': 'job1', 'task_id': 't', 'agent': 'w', 'generation': 7,
                   'screens': [], 'displays': {}}
            c.multiscreen_jobs.displays.registry['job1'] = {}
            b = PublishBackend(c, job, lambda *a, **k: {'id': 't'})
            b.materials.data['imports'] = {'xhs': {'x': {'name': 'a.png'}}}
            c.device.adb = AsyncMock(return_value='absent')
            result = await b.materials.cleanup()
            self.assertEqual(result['routes'][0]['removed'], 1)
            self.assertTrue(result['routes'][0]['verified_absent'])
        finally:
            tmp.cleanup()


class LimitsTests(unittest.TestCase):
    def test_limits_state_no_real_device_pass(self):
        self.assertFalse(LIMITS['real_device_verified'])
        self.assertEqual(LIMITS['tested_channels'], ())
        self.assertTrue(LIMITS['unsupported'])


if __name__ == '__main__':
    unittest.main()

class ConcurrentBrokerEntryTests(unittest.IsolatedAsyncioTestCase):
    async def test_signed_channels_coexist_with_primary_and_close_independently(self):
        from mopu.app import Console
        from test_control import CONFIG
        from unittest.mock import patch
        import asyncio
        import copy

        class DisplayTransport:
            def __init__(self, c, job, guard):
                self.job = job
                self.job['_backend'] = self
                self.c = c
                self.entered = False
                self.screens = []

            async def run(self):
                self.job['phase'] = 'ready'
                await asyncio.Event().wait()

            async def close(self):
                return {'closed_owned_transports': True}

        with tempfile.TemporaryDirectory() as directory, patch('mopu.multiscreen_publish.PublishBackend', DisplayTransport):
            c = Console({**CONFIG, 'publish_account_label': '示例账号'}, directory)
            c.device.connected = True
            c.device.check_transport = Mock()
            q = c.queue
            state = Path(directory)
            key_path(state).write_bytes(b'x' * 32)
            key_path(state).chmod(0o600)
            primary = q.add('primary','synthetic ongoing activity','primary','Primary')
            q.owner = 'agent'
            q.claim('primary')
            original = copy.deepcopy(q.lease)
            tasks = {}
            async def call(platform, operation, **kw):
                return await c.agent_request({'agent':platform,'agent_token':platform * 10,'lease':'',
                                              'action':'publish','operation':operation,**kw})
            for platform in ('xhs','douyin'):
                c.agents[platform] = {'name':platform,'token':platform * 10,'seen':time.monotonic()}
                document = {'job_id':'review-' + platform,'version_id':'v1','platform':platform,
                            'account':'示例账号','title':'标题','body':'正文',
                            'images':[{'name':'01.png','sha256':'a'*64}], 'expires_at':time.time()+400}
                started = await call(platform, 'start', proof=sign(state, document),
                                     routes=[platform], instruction='隔离并行测试')
                tasks[platform] = started['job']['id']
            await asyncio.sleep(.02)
            for platform, ident in tasks.items():
                status = await call(platform, 'status', job_id=ident)
                self.assertEqual(status['job']['phase'], 'ready')
            await call('xhs', 'close', job_id=tasks['xhs'])
            self.assertEqual((await call('douyin','status',job_id=tasks['douyin']))['job']['status'], 'running')
            await call('douyin','close',job_id=tasks['douyin'])
            self.assertEqual(q.head()['id'],primary['id'])
            self.assertEqual(q.lease, original)
