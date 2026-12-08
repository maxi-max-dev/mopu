"""Let a calling assistant operate a signed review job from its current screen."""
import argparse
import asyncio
import hashlib
import json
import os
import socket
from pathlib import Path

from .paths import default_state


def approved_session(state, review):
    path = state / 'review-assistant-jobs.json'
    if not path.exists():
        return None
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise PermissionError('审稿任务名单必须由本机用户独有')
    ticket = json.loads(path.read_text()).get(review['job_id'])
    if (isinstance(ticket, dict) and ticket.get('platform') == review['platform']
            and ticket.get('version_id') == review['version_id']):
        return ticket
    return None


def directory(state):
    return state / 'review-sessions'


def address(state, job_id):
    # macOS Unix-domain socket paths have a small fixed length.
    digest = hashlib.sha256(job_id.encode()).hexdigest()[:16]
    return directory(state) / (digest + '.sock')


class ReviewSession:
    def __init__(self, review, call):
        self.review = review
        self.call = call
        self.latest = None
        self.attempted = False
        self.result = None

    async def command(self, msg):
        op = msg['operation']
        if self.attempted and op not in ('verify_work', 'observe'):
            raise ValueError('已经发起提交；请回查作品')
        if self.review.get('preview_only') and op in ('submit','verify_work'):
            raise PermissionError('本任务只授权预览')
        if op == 'observe':
            tree = await self.call('observe')
            self.latest = tree
            # Keep the full fresh targets locally for dispatch. The assistant needs
            # the visible controls on its own screen, not the preloaded feed.
            from .multiscreen_publish import ROUTES, camera_once_target
            package = ROUTES[self.review['platform']]['package']
            camera = camera_once_target(self.review['platform'], tree['nodes'])
            visible = []
            for node in tree['nodes']:
                if not node.get('visible') or (node.get('package') != package and node != camera and
                        not (tree.get('photo_picker') and node.get('package') == tree['photo_picker'])) or node.get('password'):
                    continue
                labels = {k:str(node[k])[:240] for k in ('text','description','view')
                          if node.get(k) and node[k] != 'null'}
                if labels or node.get('clickable') or node.get('editable') or node.get('scrollable'):
                    visible.append({**{k:node[k] for k in ('node','bounds','clickable','editable','scrollable','selected','checked','enabled')
                                       if k in node}, **labels})
            return {'display': tree['display'], 'observation': tree['observation'],
                    'nodes': visible, 'frame_path': tree.get('frame_path'),
                    'job_id': self.review['job_id'], 'platform': self.review['platform'],
                    'account': self.review['account'], 'material_names': [i['name'] for i in self.review['images']],
                    'send_attempted': self.attempted}
        if op == 'leave':
            self.result = {'status':'blocked', 'reason':str(msg['reason'])[:180]}
            return self.result
        if op in ('check_profile', 'import_materials', 'compose', 'verify_work'):
            answer = await self.call(op)
            if op == 'compose' and self.review.get('preview_only') and answer.get('preview_verified'):
                self.result = {'status':'preview', 'evidence':answer}
            if op == 'verify_work' and answer.get('url') and answer.get('observation_id'):
                self.result = {'status':'published','url':answer['url'],'evidence':answer}
            elif op == 'verify_work' and answer.get('review_state') and answer.get('observation_id'):
                self.result = {'status':'unknown', 'reason':'work_title_seen_but_no_work_url',
                               'review_state': answer['review_state'], 'evidence':answer}
            return answer
        if op in ('inspect_works', 'review_back'):
            return await self.call(op)
        if op == 'search_title':
            op = 'search'
        if op == 'pick_material':
            return await self.call(op, name=msg['name'])
        if op not in ('click','profile_menu','scroll_forward','scroll_backward','title','body','search','submit'):
            raise ValueError('未知操作')
        tree = self.latest
        if not tree or msg.get('observation') != tree['observation']['id']:
            raise ValueError('请先读取该副屏当前状态')
        n = next((n for n in tree['nodes'] if n['node']==msg.get('node')), None)
        if not n or not n.get('visible') or not n.get('enabled'):
            raise ValueError('请重新观察目标控件')
        args = {'action':'click','node':n['node'],'observed_target':n}
        if op in ('scroll_forward','scroll_backward'):
            args['action'] = op
        if op == 'profile_menu':
            args['profile_menu'] = True
        if op in ('title','body'):
            args.update(action='text',field=op,value=self.review[op])
        if op == 'search':
            args.update(action='text',field='search',value=self.review['title'])
        if op == 'submit':
            composed = await self.call('compose')
            route = self.review['platform']
            if route == 'xhs' and composed.get('preview_verified') is False:
                return composed
            if not (composed.get('title_visible') and composed.get('body_visible')):
                raise ValueError('编辑页还没有核对完整图文')
            args['send_key'] = f"{route}-{self.review['version_id']}-{self.review['job_id']}"[:100]
            self.attempted = True
        self.latest = None
        return await self.call('step', **args)


class StepSession(ReviewSession):
    """A selector handoff. The session cannot itself dispatch an action."""
    def __init__(self, review, call, step):
        super().__init__(review, call)
        self.step = step

    async def command(self, msg):
        if msg['operation'] == 'observe':
            return {**await super().command(msg), 'failed_step':self.step}
        if msg['operation'] == 'leave':
            return await super().command(msg)
        if msg['operation'] != 'select' or not self.latest:
            raise PermissionError('只能观察或选择本次失败步骤的确切控件')
        if msg.get('observation') != self.latest['observation']['id']:
            raise ValueError('选择必须绑定本次新观察')
        from .multiscreen_publish import ROUTES, PUBLISH_FORBIDDEN
        from .publish_recipes import popup
        route = self.review['platform']
        pool = self.latest['nodes']
        if popup(pool, route)[0] is not None:
            raise PermissionError('弹窗不属于本次接管；停止')
        node = next((n for n in pool if n.get('node') == msg.get('node')), None)
        if (not node or not node.get('visible') or not node.get('enabled') or node.get('password')
                or node.get('package') != ROUTES[route]['package']
                or PUBLISH_FORBIDDEN.search(' '.join(str(node.get(k) or '') for k in ('text','description','view')))
                or (self.step in ('title','body') and not node.get('editable'))):
            raise PermissionError('该控件超出失败步骤范围')
        self.result = {'status':'step_selected','target':node}
        return {'status':'step_selected','step':self.step}


async def serve(state, review, call, timeout=350, *, step=None):
    folder = directory(state)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise PermissionError('本机任务目录需要归当前用户独有')
    sock = address(state,review['job_id'])
    if sock.exists():
        return {'status':'blocked','reason':'本稿已有会话，请接续原任务'}
    session = StepSession(review,call,step) if step else ReviewSession(review,call)
    from .tasks import atomic, now
    receipt_path = sock.with_suffix('.json')
    progress = {'job_id':review['job_id'],'platform':review['platform'],'version_id':review['version_id']}
    if receipt_path.exists():
        previous = json.loads(receipt_path.read_text())
        if all(previous.get(k) == v for k,v in progress.items()) and previous.get('editor_note'):
            progress['editor_note'] = previous['editor_note']
    done = asyncio.Event()
    lock = asyncio.Lock()

    async def handle(reader,writer):
        try:
            raw = await asyncio.wait_for(reader.readline(),5)
            msg = json.loads(raw)
            async with lock:
                if session.result:
                    reply = session.result
                elif msg.get('operation') == 'info':
                    reply = {k:review[k] for k in ('job_id','version_id','platform','account')}
                    if step:
                        reply['failed_step'] = step
                    if 'editor_note' in progress:
                        reply['editor_note'] = progress['editor_note']
                elif msg.get('operation') == 'checkpoint' and not step:
                    note = msg.get('note')
                    if not isinstance(note,str) or not 0 < len(note.strip()) <= 500:
                        raise ValueError('请输入 1–500 字的查重进度')
                    progress['editor_note'] = {'text':note.strip(),'at':now()}
                    atomic(receipt_path,progress)
                    reply = {'saved':True}
                else:
                    reply = await session.command(msg)
                    progress.update(last_operation=msg['operation'],updated_at=now(),send_attempted=session.attempted)
                    if msg['operation'] == 'check_profile' and reply.get('confirmed'):
                        progress['account_verified'] = True
                    if msg['operation'] == 'import_materials':
                        progress['verified_imports'] = reply.get('imported')
                    if msg['operation'] == 'pick_material' and reply.get('verified'):
                        progress['selected_count'] = reply.get('count')
                    atomic(receipt_path,progress)
        except Exception as exc:
            reply = {'error':str(exc)[:240]}
        try:
            writer.write(json.dumps(reply,ensure_ascii=False).encode()+b'\n')
            await writer.drain()
        finally:
            writer.close()
            if session.result:
                done.set()

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(sock))  # Atomic claim, including concurrent starts.
        listener.setblocking(False)
        server = await asyncio.start_unix_server(handle,sock=listener)
    except BaseException:
        listener.close()
        raise
    try:
        async with server:
            try:
                await asyncio.wait_for(done.wait(), timeout)
            except TimeoutError:
                async with lock:
                    if not session.result:
                        session.result = {'status':'unknown' if session.attempted else 'blocked',
                                          'reason':'作品待回查' if session.attempted else '本次副屏会话已到期，尚未提交'}
            public = {k:v for k,v in session.result.items() if k != 'target'}
            progress.update(result=public,updated_at=now(),send_attempted=session.attempted)
            atomic(receipt_path,progress)
            return session.result
    finally:
        sock.unlink(missing_ok=True)


async def request(path,msg):
    reader,writer = await asyncio.open_unix_connection(str(path),limit=4*1024*1024)
    try:
        writer.write(json.dumps(msg,ensure_ascii=False).encode()+b'\n')
        await writer.drain()
        timeout = 245 if msg.get('operation') == 'import_materials' else 70
        return json.loads(await asyncio.wait_for(reader.readline(),timeout))
    finally:
        writer.close()
        await writer.wait_closed()


async def client(state,job,msg):
    if job == 'inbox':
        active = {r['job_id']:r for r in await client(state,'list',{}) if 'job_id' in r}
        tickets = state / 'review-assistant-jobs.json'
        if not tickets.exists():
            return list(active.values())
        if tickets.is_symlink() or tickets.stat().st_uid != os.getuid() or tickets.stat().st_mode & 0o077:
            raise PermissionError('审稿任务名单需要归本机用户独有')
        queue = state / 'queue.json'
        tasks = {t['id']:t for t in json.loads(queue.read_text())['tasks']} if queue.exists() else {}
        result = []
        for ident, ticket in json.loads(tickets.read_text()).items():
            task = tasks.get(ticket.get('resume_task'), {})
            receipt_path = address(state,ident).with_suffix('.json')
            progress = json.loads(receipt_path.read_text()) if receipt_path.is_file() else {}
            if (progress.get('job_id'),progress.get('version_id'),progress.get('platform')) != (ident,ticket['version_id'],ticket['platform']):
                progress = {}
            if ident in active:
                status = '副屏已打开，可用任务号观察'
            elif task.get('pending_delivery') or task.get('deliveries'):
                status = '已有发送记录，请查作品回执'
            elif task.get('stop_reason') == 'needs_review':
                status = ('旧任务缺少逐次发送记录，需要核对历史回执' if 'deliveries' not in task
                          else '原任务等待续接检查')
            elif not (state/'review-publisher.enabled').is_file():
                status = '执行器尚未开放本批任务'
            elif task.get('status') == 'blocked':
                status = '已分配，副屏尚未打开；等待原任务或核对执行器回执'
            else:
                status = '等待执行器打开副屏'
            result.append({'job_id':ident,'platform':ticket['platform'],'version_id':ticket['version_id'],
                           'active':ident in active,'status':status,'progress':progress})
        return result
    if job == 'wait':
        expected = msg.get('job_id')
        if not isinstance(expected, str) or not expected:
            raise ValueError('wait 需要指定原审稿任务 job_id')
        for _ in range(45):
            try:
                return await request(address(state,expected), {'operation':'info'})
            except (FileNotFoundError, ConnectionRefusedError):
                await asyncio.sleep(1)
        return {'job_id':expected, 'status':'waiting_for_executor'}
    if job == 'list':
        jobs=[]
        for p in sorted(directory(state).glob('*.sock')):
            try:
                jobs.append(await request(p,{'operation':'info'}))
            except (FileNotFoundError,ConnectionRefusedError):
                continue
        return jobs
    return await request(address(state,job), msg)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='操作审稿站已经授权并打开的手机副屏')
    parser.add_argument('job',help='inbox 查看已分配任务，list 查看已打开的副屏，wait 等待原任务，也可直接用任务 ID')
    parser.add_argument('message',nargs='?',default='{"operation":"observe"}',help='一个 JSON 操作')
    args=parser.parse_args()
    print(json.dumps(asyncio.run(client(default_state(),args.job,json.loads(args.message))),ensure_ascii=False))
