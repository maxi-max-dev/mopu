from .transfers import Transfers, TransferJobs, TOOLS as FILE_TOOLS, NAMES as FILE_NAMES
from .scripts import PhoneScripts, ScriptPort, verify_scope
from .targets import validate_target, resolve_target
from .scope import ScopeNavigation, summary as scope_summary
from . import __version__
import asyncio
import contextlib
import json
import secrets
import signal
import time
from pathlib import Path
from aiohttp import web
from .device import Device, ALLOWED
from .local_transport import private_directory
from .tasks import Queue, atomic, now
from .input_activity import probe_inputs, InputMonitor
from .activity import ActivityLog
from .app_activity import AppActivityMonitor
from .contracts import Observations, explanation, REASON_TEXT
from .capabilities import catalog, READS

WEB = Path(__file__).parent / 'web'


def _publish_limits():
    from .multiscreen_publish import LIMITS, PUBLISH_SCREEN_MAX, PUBLISH_SCREEN_TOTAL_MAX
    return {'publish_screens_per_job': PUBLISH_SCREEN_MAX,
            'total_virtual_screens': PUBLISH_SCREEN_TOTAL_MAX, **LIMITS}
# A dropped USB link may recover within this window without a new grant, but
# only for the whole-task grant that held the phone and only if nobody acted.
RECONNECT_GRACE = 1800


def latest_observation(result):
    """Return the broker-issued observation id that a screen read appended."""
    for block in reversed(result.get('content', [])):
        text = block.get('text', '') if isinstance(block, dict) else ''
        if 'phone_harness_observation' not in text:
            continue
        try:
            value = json.loads(text).get('phone_harness_observation') or {}
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get('id'), str) and value['id']:
            return value['id']
    return None


from .multiscreen import MultiscreenJobs

class Console:
    def __init__(self, config, state):
        self.state_dir = Path(state)
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.queue = Queue(self.state_dir / 'queue.json')
        self.device = Device(config, self.state_dir)
        self.script_sessions = {}
        self.transfers = Transfers(self.state_dir, self.device)
        self.transfer_jobs = TransferJobs(self)
        from .multiscreen_agent import Backend
        self.multiscreen_jobs = MultiscreenJobs(self, lambda job, guard: Backend(self,job,guard))
        self.device.active_publish_packages = self.active_publish_packages
        self.device.on_disconnect = self.disconnected
        self.op = asyncio.Lock()
        self.transition = asyncio.Lock()
        self.scope = ScopeNavigation(self)
        self.token = secrets.token_urlsafe(32)
        self.origin = ''
        self.agents = {}
        self.observations = Observations()
        self.available_tools = None
        self.tools_checked_at = None
        self.closed_view_at = None
        self.monitor = None
        self.error = None
        self.wanted = False
        self.retries = 0
        self.retry_at = None
        self.grace = None
        self.activity = ActivityLog(self.state_dir)
        self.app_activity = AppActivityMonitor(self.device,self.activity)
        self.device.on_action = self.activity.known
        self.inputs = InputMonitor(self.device, self.activity,
            lambda: not self.queue.current and not self.op.locked() and not self.device.active_touch and time.time()-self.activity.last_human>3)

    def active_publish_packages(self):
        from .multiscreen_publish import ROUTES
        return set(self.multiscreen_jobs.displays.reservations) | {ROUTES[route]['package'] for job in self.multiscreen_jobs.jobs.values()
                if not job.get('finished_at') for route in job.get('publish_routes', ())}

    def disconnected(self, *, allow_resume=True):
        self.available_tools = None
        self.tools_checked_at = None
        self.activity.apps.end('offline')
        task = self.grace_candidate() if allow_resume else None
        self.grace = None
        if task:
            self.grace = {'task':task['id'], 'agent':task['agent'], 'review':self.queue.stage(task)['id'],
                          'until':time.monotonic()+RECONNECT_GRACE}
        self.queue.revoke_continuations('连接中断：检查未完成动作后重新审批', keep=task['id'] if task else None)
        self.queue.invalidate('连接中断；先核实最后动作是否完成')
        self.queue.owner = 'paused'
        if task:
            task.update(action='连接中断：30分钟内恢复会交回原助手，先重新观察并核对最后动作')
            self.queue.event('连接中断，任务进度保留；不会重放输入。30分钟内恢复连接会交回原助手')
        else:
            self.queue.intake_open = False
            self.queue.intake_task = None
            self.queue.event('连接中断，任务进度保留；不会重放输入')
        if self.wanted:
            self.retry_at = time.monotonic() + 15

    def grace_candidate(self):
        """The whole-task grant that held the phone when the link dropped, if any."""
        q = self.queue
        if q.owner != 'agent':
            return None
        ident = q.lease['task'] if q.lease else q.current
        task = q.get(ident) if ident else q.head()
        stage = q.stage(task) if task else None
        if (not task or task.get('deleted_at') or task.get('user_held') or not stage
                or stage.get('kind') != 'whole_task' or stage['state'] not in ('approved', 'active')
                or q.needs_review(task)):
            return None
        return task

    def grace_task(self):
        """The task still eligible to resume after reconnect; ends an expired or stale grace."""
        g = self.grace
        if not g:
            return None
        if time.monotonic() > g['until']:
            self.end_grace('连接中断超过30分钟：授权停止，保留进度；回原助手按当前授权续接')
            return None
        try:
            task = self.queue.get(g['task'])
        except ValueError:
            self.grace = None
            return None
        stage = self.queue.stage(task)
        if (task.get('deleted_at') or task.get('user_held') or not stage or stage['id'] != g['review']
                or self.queue.needs_review(task)):
            self.end_grace('断线期间任务已变化：授权停止，保留进度')
            return None
        return task

    def end_grace(self, reason):
        g, self.grace = self.grace, None
        self.queue.intake_open = False
        self.queue.intake_task = None
        if not g:
            return
        with contextlib.suppress(ValueError):
            task = self.queue.get(g['task'])
            stage = self.queue.stage(task)
            if stage and stage['state'] in ('approved', 'active'):
                self.queue.stop_for_review(task, reason)
        self.queue.event(reason)

    async def resume_after_reconnect(self):
        """Call with self.op held, right after the device reconnected."""
        task = self.grace_task()
        self.grace = None
        if not task:
            return False
        with contextlib.suppress(Exception): await self.device.release_touch()
        self.device.observed_at = 0
        if self.queue.head() is not task:
            self.queue.prioritize(task['id'])
        task.update(wait_reason='', action='连接已恢复：先重新观察，核对断线前最后动作')
        self.queue.owner = 'agent'
        self.queue.event('连接已恢复；交回原助手，先重新观察：' + task['title'])
        return True

    def reconnect_failed(self):
        try:
            self.device.check_transport()
            healthy_transport = True
        except RuntimeError:
            healthy_transport = False
        if healthy_transport and self.retries < 3:
            self.retry_at = time.monotonic() + 30 * self.retries
            return
        self.wanted, self.retry_at = False, None
        reason = '三次重连失败，停止自动尝试；检查连接后显式恢复' if healthy_transport else '传输故障已锁定，停止自动重连；保留现场供排查'
        self.end_grace(reason)
        self.queue.event(reason)

    def snapshot(self):
        telemetry = dict(self.device.telemetry)
        age = time.monotonic()-self.device.panel_sampled if self.device.panel_sampled is not None else None
        telemetry['panel_age'] = round(age, 2) if age is not None else None
        if not self.device.connected or age is None or age > 5:
            telemetry['panel'] = 'unknown'
        queue = self.queue.snapshot()
        for task in queue['tasks']:
            if task.get('scope_card'):
                task['scope_card'] = scope_summary(task['scope_card'])
                task['continuation'] = None
            else:
                task['continuation'] = self.queue.review_summary(self.queue.get(task['id']))
            task['delivery_summary'] = self.queue.delivery_summary(self.queue.get(task['id']))
        head = self.queue.head()
        for task in queue['tasks']:
            online = time.monotonic()-self.agents.get(task['agent'], {}).get('seen', 0) < 90
            task['wait'] = explanation(task, queue['owner'], self.device.connected, head['id'] if head else None, online)
            if self.grace and task['id'] == self.grace['task'] and not self.device.connected:
                label, action = REASON_TEXT['reconnecting']
                task['wait'] = {'code':'reconnecting', 'label':label, 'next_action':action, 'detail':task.get('action', ''),
                                'lock_hint':False, 'grace_seconds':self.grace_remaining()}
        jobs = list(self.multiscreen_jobs.jobs.values())
        visible_jobs = [self.multiscreen_jobs.public(job) for index, job in enumerate(jobs)
                        if not job.get('finished_at') or index >= len(jobs) - 3]
        return {**queue, 'multiscreen_jobs':visible_jobs, 'server_version':__version__, 'file_transfer':{'protocol':1,'continuous':True,'chunk_bytes':4194304,'lease_required':True}, 'capabilities':catalog(self.device.connected, queue['owner'], self.available_tools, self.tools_checked_at), 'activity':self.activity.snapshot(self.device.connected), 'device': {'connected': self.device.connected, 'background_mode':self.device.background_mode,
            'error': self.device.error, 'telemetry': telemetry, 'health': self.device.health_snapshot(), 'width': self.device.width,
            'height': self.device.height, 'geometry_note':'width/height describe the video stream only. Agent coordinates use mobile_get_screen_size and fresh element bounds; these can be larger.', 'frame_age': round(time.monotonic()-self.device.last_packet, 1) if self.device.last_packet else None},
            'agents': self.known_agents(),
            'error': self.error, 'recovery': {'attempts':self.retries, 'pending':self.retry_at is not None,
                'grace_task':self.grace['task'] if self.grace else None, 'grace_seconds':self.grace_remaining()}}

    def grace_remaining(self):
        return max(0, round(self.grace['until']-time.monotonic())) if self.grace else None

    def known_agents(self):
        known = {t['agent']: {'id': t['agent'], 'name': t['agent_name'], 'online': False} for t in self.queue.data['tasks']}
        known.update({k: {'id': k, 'name': a['name'], 'online': time.monotonic()-a['seen'] < 90} for k,a in self.agents.items()})
        return list(known.values())

    async def transition_to(self, owner, reason, *, remember_handback=False, release=False):
        async with self.transition:
            q = self.queue
            if release and (q.lease or q.current or q.owner == 'transition'):
                raise PermissionError('已有任务占用手机，不能重复交出控制权抢占')
            if remember_handback:
                q.remember_handback()
            elif owner != 'agent':
                q.data.pop('handback_task', None)
            if owner in ('human','paused'):
                self.queue.data['last_human_stop_at'] = time.time()
                self.queue.data['last_human_stop_reason'] = reason
                self.queue.save()
            self.grace = None  # Any explicit ownership change ends a reconnect grace.
            if owner != 'agent':
                self.queue.intake_open = False
                self.queue.intake_task = None
                self.queue.revoke_continuations(reason)
            self.queue.invalidate(reason)
            self.queue.owner = 'transition'
            await self.device.clear_actions()
            async with self.op:  # Already-issued input may finish; no new input can enter.
                with contextlib.suppress(Exception): await self.device.release_touch()
                self.device.observed_at = 0
                if release:
                    candidate = q.handback_candidate()
                    if candidate:
                        try:
                            await self.device.prepare_mode(candidate.get('execution_mode', 'main'))
                        except Exception:
                            q.owner = 'human'
                            q.intake_open = False
                            raise
                        q.activate_handback(candidate)
                    else:
                        q.data.pop('handback_task', None)
                        head = q.head()
                        stage = q.stage(head) if head else None
                        q.intake_task = head['id'] if stage and stage['state']=='approved' and stage.get('kind')!='whole_task' else None
                        if q.intake_task: head['wait_reason'] = ''
                    q.intake_open = True
                elif owner == 'human' and getattr(self.device, 'background_mode', False):
                    await self.device.prepare_mode('main')
                self.queue.owner = owner
                self.queue.event(reason)

    async def agent_request(self, payload):
        name = str(payload.get('agent', ''))
        if name not in self.agents:
            raise PermissionError('请重新连接 MCP')
        agent = self.agents[name]
        if not secrets.compare_digest(str(payload.get('agent_token', '')), agent['token']):
            raise PermissionError('助手连接已失效')
        agent['seen'] = time.monotonic()
        action = payload.get('action')
        if action in ('start','resume') and payload.get('execution_mode','main') not in ('main','background'):
            raise ValueError('execution_mode必须为main或background')
        q = self.queue
        token = payload.get('lease', '')
        if action == 'look':
            return await self.scope.look(payload, agent['name'])
        if action == 'scope_start':
            return await self.scope.start(payload, name, agent['name'])
        if action == 'scope_end':
            self.scope.end(name)
            return {'closed':True}
        if action == 'submit':
            required=payload.get('required_milestones',[])
            if not isinstance(required,list) or len(required)>20 or any(not isinstance(k,str) or not k.strip() or len(k)>80 for k in required) or len(set(required))!=len(required):
                raise ValueError('required_milestones必须为至多20个唯一阶段key')
            task=q.add(payload.get('title',''), payload.get('instruction',''), name, agent['name'])
            q.get(task['id'])['required_milestones']=required
            task['required_milestones']=required;q.save()
            return task
        if action == 'status':
            return self.snapshot()
        if action == 'session':
            snap = self.snapshot()
            own = [t for t in snap['tasks'] if t['agent'] == name and not t.get('deleted_at')]
            return {'server_version':__version__, 'owner':q.owner, 'generation':q.generation,
                'connected':self.device.connected, 'lease_active':bool(q.lease),
                'client_agent':name,
                'last_human_stop_at':q.data.get('last_human_stop_at'),
                'client_lease_valid':bool(q.owner == 'agent' and q.lease
                    and q.lease['agent'] == name and q.lease['expires'] > time.monotonic()
                    and secrets.compare_digest(q.lease['token'], str(payload.get('lease') or ''))),
                'client_lease_task_id':q.lease['task'] if q.lease and q.lease['agent'] == name else None,
                'intake_open':q.intake_open,
                'handback_task_id':(q.data.get('handback_task') or {}).get('id'),
                'tasks':[{'id':t['id'], 'title':t['title'], 'status':t['status'],
                    'run_options':t.get('run_options', {}), 'execution_mode':t.get('execution_mode', 'main'),
                    'checkpoint':t.get('checkpoint'), 'continuation':t['continuation'],
                    **({'scope_card':t['scope_card']} if t.get('scope_card') else {'task_limits':t.get('task_limits')}),
                    'delivery_summary':t['delivery_summary'],
                    'updated_at':t.get('checkpoint_at') or t.get('finished_at') or t.get('created_at'),
                    'wait':t['wait']} for t in own],
                'head_id':q.head()['id'] if q.head() else None}
        if action == 'delivery_skip':
            async with self.transition, self.op:
                task = q.get(payload.get('task_id'))
                if task['agent'] != name:
                    raise PermissionError('只能处理自己的原任务')
                if self.grace_task():
                    raise PermissionError('重连宽限中不能跳过')
                return q.skip_delivery(task, payload)
        if action == 'resume':
            # Formal chat authorization, never a forged human-console approval.
            async with self.transition, self.op:
                request = {k:v for k,v in payload.items() if k not in ('agent','agent_token','lease','action')}
                grant = payload.get('authorization_id')
                for old in q.data['tasks']:
                    previous = next((r for r in old.get('reviews', []) if r.get('authorization_id') == grant), None)
                    if previous:
                        if old['agent'] != name or previous.get('request') != request:
                            raise PermissionError('授权标识已用于不同请求')
                        return {'task_id':old['id'], 'duplicate':True, 'continuation':q.review_summary(old),
                            'next_action':'仅返回原回执；不重新打开已撤销控制，先phone_session'}
                for field, minimum, maximum in [('authorization_id',8,100),('user_authorization',1,1000),('authorization_source',1,500)]:
                    value = payload.get(field)
                    if not isinstance(value,str) or not minimum <= len(value.strip()) <= maximum:
                        raise ValueError('需要当前聊天明确授权、唯一标识及可定位来源：'+field)
                q.expire()
                task = q.get(payload.get('task_id'))
                if task.get('scope_card'):
                    raise PermissionError('旧范围卡不能续接；请使用新的范围卡')
                q.validate_chat_time(payload.get('authorization_issued_at'))
                options = q.run_options(payload)
                if task['agent'] != name:
                    raise PermissionError('只能续接自己的原任务')
                if self.grace_task() or q.lease or q.current or q.owner == 'transition' or self.scope.read_lease:
                    raise PermissionError('已有占用或重连宽限期，不抢占')
                selected = q.get(q.intake_task) if q.intake_task else None
                if selected and selected is not task and not q.needs_review(selected) and time.monotonic() < max(selected.get('claim_until',0),self.agents.get(selected['agent'],{}).get('seen',0)+90):
                    raise PermissionError('其他助手正在领取，不抢占')
                # Shared digest/counter/uncertainty validation; no counter reset.
                q.approve_continuation({**payload, 'id':task['id'], 'mode':'whole_task'},
                    chat_authorization={k:payload[k] for k in ('authorization_id','user_authorization','authorization_source','authorization_issued_at')})
                q.stage(task)['request'] = request
                if 'run_options' in payload:
                    task['run_options'] = options
                if (q.data.get('handback_task') or {}).get('id') == task['id']:
                    q.data.pop('handback_task', None)
                q.save()  # Consume authorization before connecting; failures cannot replay it.
                q.prioritize(task['id'])
                q.intake_task = task['id']
                q.intake_open = True
                task['claim_until'] = time.monotonic()+120
                q.owner = 'transition'
                try:
                    await self.device.clear_actions()
                    mode=payload.get('execution_mode',task.get('execution_mode','main'))
                    await self.device.prepare_mode(mode)
                    task['execution_mode']=mode
                    await self.device.release_touch()
                    self.device.observed_at = 0
                    q.owner = 'agent'
                    self.wanted, self.retry_at = True, None
                    q.event('聊天明确授权续接原任务：'+task['title'])
                except Exception:
                    q.stop_for_review(task, '连接失败；聊天授权已消费，不自动重放')
                    q.owner, q.intake_open, q.intake_task = 'paused', False, None
                    raise
                return {'task_id':task['id'], 'continuation':q.review_summary(task),
                    'task_limits':task['task_limits'], 'next_action':'phone_wait领取原任务并fresh observe；接管立即停止'}
        if action == 'start':
            # Idempotent grant receipt; a repeated request never reclaims after takeover.
            async with self.transition:
                grant = payload.get('authorization_id')
                for old in q.data['tasks']:
                    stage = next((x for x in old.get('reviews', []) if x.get('authorization_id') == grant), None)
                    if stage:
                        if old['agent'] != name or stage.get('request') != {k:v for k,v in payload.items() if k not in ('agent','agent_token','lease','action')}:
                            raise PermissionError('授权标识已用于不同请求')
                        return {'task_id':old['id'], 'duplicate':True, 'status':old['status'],
                            'continuation':q.review_summary(old), 'next_action':'读取phone_session；仅有效授权可phone_wait，不会自动重领已撤销控制'}
                q.expire()
                if self.grace_task():
                    raise PermissionError('手机断线重连中，原任务授权保留；继续调用 phone_wait，不要另开任务')
                if q.lease or q.owner == 'transition' or self.scope.read_lease:
                    raise PermissionError('手机正在执行其他操作；等待空闲后再开始，不抢占当前任务')
                chat_start = payload.get('authorization_source') is not None
                options = q.run_options(payload)
                if chat_start:
                    q.validate_chat_time(payload.get('authorization_issued_at'))
                if chat_start and (not isinstance(payload['authorization_source'],str) or not 1 <= len(payload['authorization_source'].strip()) <= 500 or type(payload.get('expected_generation')) is not int or payload['expected_generation'] != q.generation):
                    raise PermissionError('聊天授权需要可定位来源与当前expected_generation')
                if (not q.intake_open or q.owner != 'agent') and not chat_start:
                    raise PermissionError('手机由用户控制或已暂停；请点一次「交给助手」，接管后不得自动重领')
                # Reserve the gap between start and wait, and an actively renewing client.
                selected = q.get(q.intake_task) if q.intake_task else None
                if selected and selected['status'] in ('queued','paused','running') and not selected.get('deleted_at') and not selected.get('user_held') and not q.needs_review(selected):
                    active_until = max(selected.get('claim_until',0), self.agents.get(selected['agent'],{}).get('seen',0)+90)
                    if time.monotonic() < active_until:
                        raise PermissionError('已有助手正在领取或执行任务；等待空闲，不抢占')
                    q.stop_for_review(selected, '助手离线且租约已失效；保留原进度，需明确授权续接')
                task_id = payload.get('task_id')
                if task_id:
                    task = q.get(task_id)
                    if task.get('scope_card'):
                        raise PermissionError('不能把导航范围卡转换成旧授权')
                    if task['agent'] != name: raise PermissionError('只能继续自己的原任务')
                else:
                    pending = next((t for t in q.data['tasks'] if t['agent']==name and t.get('pending_delivery')), None)
                    if pending:
                        raise PermissionError(f"原任务有未确认发送；请用 task_id={pending['id']} 续接原任务")
                    # Validate all grant fields before persisting a task.
                    scratch = {'id':'validation', 'instruction':payload.get('instruction',''), 'steps':0, 'status':'queued'}
                    q.authorize_task(scratch, payload)
                    task = q.get(q.add(payload.get('title',''),payload.get('instruction',''),name,agent['name'],authorized_new=True)['id'])
                if any(t is not task and t['agent']==name and t.get('pending_delivery') for t in q.data['tasks']):
                    raise PermissionError('先续接原任务并核对未确认结果，不能另建任务跳过')
                stage = q.authorize_task(task, payload)
                if 'run_options' in payload:
                    task['run_options'] = options
                if options.get('resume_after_handback') and not task.get('task_limits'):
                    task['task_limits'] = {'call_ceiling': stage['ceiling'],
                        'delivery_ceiling': len(task.get('deliveries', [])) + stage['max_deliveries'],
                        'expires_at': stage['expires_at'], 'review_id': stage['id']}
                if chat_start:
                    stage['authorization_source'] = payload['authorization_source']
                    stage['authorization_issued_at'] = payload['authorization_issued_at']
                stage['request'] = {k:v for k,v in payload.items() if k not in ('agent','agent_token','lease','action')}
                q.prioritize(task['id'])
                q.intake_task = task['id']
                q.intake_open = True
                task['claim_until'] = time.monotonic()+120
                q.owner = 'transition'
                try:
                    await self.device.clear_actions()
                    async with self.op:
                        mode=payload.get('execution_mode',task.get('execution_mode','main'))
                        await self.device.prepare_mode(mode)
                        task['execution_mode']=mode
                        await self.device.release_touch()
                        self.device.observed_at = 0
                        q.owner = 'agent'
                        self.wanted, self.retry_at = True, None
                        q.event('整项任务授权：'+task['title'])
                except Exception:
                    q.stop_for_review(task, '连接失败；授权停止，保留进度，不重放')
                    q.owner = 'paused'
                    q.intake_open = False
                    q.intake_task = None
                    raise
                return {'task_id':task['id'], 'continuation':q.review_summary(task),
                    'next_action':'phone_wait领取租约，然后读屏；同一任务持续执行，无需每200调用换段'}
        if action == 'request_control':
            # A trusted client attests to a NEW direct human instruction. This is
            # not inferred from task text or automatically retried after takeover.
            ident = payload.get('task_id')
            authorization = payload.get('user_authorization')
            grant_id = payload.get('authorization_id')
            generation = payload.get('expected_generation')
            if not isinstance(authorization, str) or not authorization.strip() or len(authorization) > 1000:
                raise ValueError('需要当前用户明确授权的原话，最多1000字')
            if not isinstance(grant_id, str) or not 8 <= len(grant_id) <= 100:
                raise ValueError('需要本次用户授权的唯一标识')
            if type(generation) is not int:
                raise ValueError('需要最近状态中的expected_generation')
            async with self.transition:
                task = q.get(ident)
                if task.get('scope_card'):
                    raise PermissionError('旧范围卡不能重开；请用新的范围卡')
                if task.get('deleted_at') or task.get('user_held'):
                    raise PermissionError('此任务已删除或被你暂停，请先在控制台恢复')
                if any(t is not task and t['agent']==name and q.needs_review(t) for t in q.data['tasks']):
                    raise PermissionError('同一助手已有待检查原任务，不能切换任务绕过')
                if q.needs_review(task) or (task.get('long_task') and task['status'] in ('blocked','unverified')):
                    raise PermissionError('needs_review：控制授权不能替代人工阶段审批')
                grants = task.setdefault('control_authorizations', [])
                switch = payload.get('queue_switch_authorization')
                if switch is not None and (not isinstance(switch,str) or not switch.strip() or len(switch)>1000):
                    raise ValueError('切换队列需要当前用户明确指令')
                selecting = bool(switch) and task['status'] in ('queued','paused','blocked','unverified')
                if selecting and payload.get('expected_head') != (q.head()['id'] if q.head() else None):
                    raise PermissionError('队首已变化，不自动重试切换')
                resume = task['status'] in ('blocked', 'unverified') and (q.head() is None or selecting)
                if task['agent'] != name or (q.head() is not task and not resume and not selecting):
                    raise PermissionError('只能为自己的队首任务申请控制，不能插队')
                if any(g['id'] == grant_id for t in q.data['tasks'] for g in t.get('control_authorizations', [])):
                    raise PermissionError('这次授权已经使用；人工接管后需要新的用户指令')
                if generation != q.generation or q.owner == 'transition' or q.lease or self.scope.read_lease:
                    raise PermissionError('控制状态已变化；重新观察状态，不得自动重试接管')
                if len(grants) >= 100:
                    raise ValueError('本任务授权记录已满')
                # Persist consumption BEFORE connection or any awaited work.
                grants.append({'id': grant_id, 'user_authorization': authorization.strip(),
                               'at': now(), 'generation': generation, 'queue_switch_authorization': switch})
                if resume:
                    task.setdefault('attempts', []).append({k:task.get(k) for k in ('result','receipt','finished_at','steps','milestones')})
                    task.update(status='queued', milestones=[], wait_reason='',
                                action='当前用户授权原任务重新观察',
                                prior_steps=task.get('prior_steps',0)+task['steps'], steps=0)
                if selecting:
                    q.prioritize(ident)  # Normal queue operation, old tasks/checkpoints retained.
                q.invalidate('当前用户明确授权，申请交给原助手')
                q.owner = 'transition'
                try:
                    await self.device.clear_actions()
                    async with self.op:
                        if not self.device.connected:
                            await self.device.connect()
                        await self.device.release_touch()
                        self.device.observed_at = 0
                        task['wait_reason'] = ''
                        q.owner = 'agent'
                        self.wanted = True
                        self.retry_at = None
                        q.event('用户明确授权接管：' + task['title'])
                except Exception:
                    q.owner = 'paused'
                    q.event('授权接管未完成；保留任务，不自动重试')
                    raise
                return {'granted': True, 'task_id': ident, 'owner': q.owner,
                        'generation': q.generation,
                        'next_action': '调用phone_wait领取正常租约，然后重新观察屏幕'}
        if action == 'wait':
            q.expire()
            if q.owner == 'agent' and q.lease and q.lease['agent'] == name:
                task = q.check(name, q.lease['token'])
                if task.get('scope_card'):
                    return {'lease':q.lease['token'], 'task':self.scope_task_view(task), 'generation':q.generation}
                q.ensure_budget(task, 0)
                return {'lease':q.lease['token'], 'task':dict(task), 'generation':q.generation}
            for _ in range(50):
                if self.device.connected and not self.scope.read_lease:
                    claim = q.claim(name)
                    if claim:
                        if claim['task'].get('scope_card'):
                            claim['task'] = self.scope_task_view(claim['task'])
                        return claim
                await asyncio.sleep(.4)
                agent['seen'] = time.monotonic()
            own = next((t for t in self.snapshot()['tasks'] if t['agent']==name and not t.get('deleted_at') and t['status'] in ('queued','paused','running')), None)
            if self.grace_task() and self.grace['agent'] == name:
                return {'waiting': True, 'reason': own['wait'] if own else None, 'owner': q.owner, 'head': q.head(),
                        'retry_after': 30, 'grace_seconds': self.grace_remaining(),
                        'instruction': '手机断线，Mopu 正在自动重连，授权保留。不要结束本轮或另开任务；约30秒后再调用 phone_wait。恢复后先读屏，并核对断线前最后一条是否已送达。'}
            return {'waiting': True, 'reason': own.get('wait') if own else {'code':'no_task','label':'没有本对话待执行任务','next_action':'无须继续等待'}, 'owner': q.owner, 'head': q.head(), 'instruction': '等待人交回控制权或前序任务结束；可再次调用 phone_wait。不要另开控制通道。'}
        if action == 'delivery_lookup':
            async with self.op:
                original, row = q.delivery_attempt(name, payload.get('key'))
                if original is None:
                    return {'found': False}
                return {'found': True, 'task_id': original['id'], 'outcome': row['outcome'],
                        'pending': original.get('pending_delivery') == row['key'],
                        'deferred': bool(row.get('deferred_at') or row.get('skip_receipt')),
                        'started_at': row.get('started_at'),
                        'observation_id': next((item['observation_id'] for item in
                                                (row.get('receipt') or {}).get('checks', [])), None)}
        if action == 'publish':
            return await self.publish_request(payload, name)
        authorized_task = q.check(name, token)
        if authorized_task.get('scope_card'):
            if action == 'heartbeat':
                self.scope.guard(authorized_task, name, token)
                return {'task_id':authorized_task['id'], 'renewed':True, 'scope_card':scope_summary(authorized_task['scope_card'])}
            if action not in ('finish','checkpoint'):
                return await self.scope.step(action, payload, authorized_task, name, token)
            # Finish also must not race an in-flight input/readback.
            if self.op.locked():
                raise PermissionError('设备操作尚未结束；请先核对该操作')
        if action == 'script':
            task = q.check(name, token)
            if task.get('pending_delivery') or task.get('execution_mode') == 'background':
                raise PermissionError('脚本需要主屏且没有待确认发送')
            async def request(operation, args):
                return await self.agent_request({**args, 'agent': name, 'agent_token': agent['token'],
                                                 'lease': token, 'action': operation})
            async def read(tool, args):
                return await request('call', {'name': tool, 'arguments': args})
            port = ScriptPort(read, lambda args: request('step', args))
            session = self.script_session(name)
            return await session.handle(payload, port, (task['id'], token, q.generation))
        if action == 'set_mode':
            async with self.transition, self.op:
                task = q.check(name, token)
                mode = payload.get('execution_mode')
                if mode not in ('main', 'background') or not task.get('run_options', {}).get('resume_after_handback'):
                    raise PermissionError('mode change requires this whole-task authorization')
                if task.get('pending_delivery') or any(not worker.done() for worker in self.multiscreen_jobs.workers):
                    raise PermissionError('settle the active delivery and close owned displays first')
                q.ensure_budget(task, 0)
                q.invalidate('切换显示方式；等待原助手重新观察')
                q.owner = 'transition'
                try:
                    await self.device.prepare_mode(mode)
                except Exception:
                    q.owner = 'paused'
                    q.intake_open = False
                    q.stop_for_review(task, '切换显示方式失败')
                    raise
                task['execution_mode'] = mode
                q.intake_task = task['id']
                q.owner = 'agent'
                q.event('显示方式已切换：' + mode)
                return {'task_id': task['id'], 'execution_mode': mode}
        if action in ('delivery_defer', 'delivery_reconcile'):
            async with self.op:
                task = q.check(name, token)
                q.ensure_budget(task, 0)
                key = payload.get('key')
                if action == 'delivery_defer':
                    return q.defer_delivery(task, key, payload.get('reason'))
                receipt = self.observations.receipt(task['id'], q.generation, payload.get('checks'), [])
                return q.reconcile_deferred_delivery(task, key, payload.get('outcome'), receipt)
        if action == 'multiscreen':
            if 'publish' in str(payload.get('operation', '')):
                raise PermissionError('发布须使用审稿系统的已签名任务')
            task=q.check(name,token)
            q.ensure_budget(task,0)
            independent = (task.get('run_options', {}).get('defer_unconfirmed')
                           and task.get('pending_display') is not None
                           and payload.get('display') != task['pending_display']
                           and payload.get('input_kind') == 'navigation')
            if task.get('pending_delivery') and not independent and payload.get('operation') not in ('observe','screenshot','status','list','stop','takeover','takeover_all'):
                raise PermissionError('存在待核验发送，只能观察或让出')
            return await self.multiscreen_jobs.handle(payload,task,name,token)
        if action == 'heartbeat':
            task = q.check(name, token)
            q.ensure_budget(task, 0)
            return {'task_id':task['id'], 'renewed':True, 'continuation':q.review_summary(task)}
        if action == 'delivery_confirm':
            async with self.op:
                task = q.check(name, token)
                q.ensure_budget(task, 0)
                checks=payload.get('checks') or []
                if task.get('pending_display') is not None:
                    if not checks or any(self.observations.records.get(c.get('observation_id'),{}).get('display') != task['pending_display'] for c in checks):
                        raise ValueError('send confirmation requires fresh observation from the sending display')
                receipt = self.observations.receipt(task['id'], q.generation, checks, [])
                if task.get('pending_display') is not None:
                    if task.get('pending_delivery') != payload.get('key') or payload.get('outcome') not in ('delivered','not_sent') or receipt['verification']!='assistant_verified': raise ValueError('invalid pending confirmation')
                    if not task.get('run_options', {}).get('defer_unconfirmed'):
                        from .multiscreen_manual import resolve_index
                        resolve_index(payload.get('key'),payload.get('outcome'),checks[0]['observation_id'])
                result=q.confirm_delivery(task, payload.get('key'), payload.get('outcome'), receipt)
                task.pop('pending_display',None);q.save()
                return result
        if action == 'input_probe':
            if q.check(name, token).get('long_task'): raise PermissionError('长任务只通过phone_step输入')
            async with self.op:
                q.check(name, token)
                result = await probe_inputs(self.device)
                q.check(name, token)
                return result
        if action == 'milestone':
            async with self.op:
                task=q.check(name,token)
                key=payload.get('key')
                if not isinstance(key,str) or not key.strip() or len(key)>80: raise ValueError('阶段key需为1至80字')
                receipt=self.observations.receipt(task['id'],q.generation,payload.get('checks'),[])
                if receipt['verification'] != 'assistant_verified': raise ValueError('阶段必须有新鲜且通过的观察')
                stages=task.setdefault('milestones',[])
                old=next((m for m in stages if m['key']==key),None)
                if old:
                    if old['checks']==receipt['checks']: return {'saved':True,'duplicate':True,'milestone':old}
                    raise ValueError('阶段key已使用；先观察并使用新的修订key，不覆盖历史')
                if len(stages)>=20: raise ValueError('每次任务尝试至多20个阶段')
                stage={'key':key,'checks':receipt['checks'],'recorded_at':now(),'generation':q.generation,
                       'scope':'已发生的阶段观察；不是当前状态，不可替代最终读回'}
                stages.append(stage);q.save()
                return {'saved':True,'milestone':stage}
        if action == 'checkpoint':
            q.checkpoint(name, token, payload.get('progress',''), payload.get('next_action',''), payload.get('wait_reason',''))
            return {'saved': True}
        if action == 'finish':
            task = q.check(name, token)
            receipt = self.observations.receipt(task['id'], q.generation, payload.get('checks'), payload.get('unresolved'), bool(payload.get('blocked')))
            if task.get('pending_delivery'):
                receipt['verification']='unverified'
                receipt['unresolved'].append('存在未确认发送，禁止计入送达或重放')
            required=task.get('required_milestones',[]) or payload.get('required_milestones',[])
            if not isinstance(required,list) or len(required)>20 or any(not isinstance(k,str) or not k.strip() for k in required):
                raise ValueError('required_milestones必须为至多20个阶段key')
            present={m['key'] for m in task.get('milestones',[])}
            missing=[k for k in required if k not in present]
            receipt['milestones']=task.get('milestones',[])[:]
            receipt['required_milestones']=required
            if missing:
                receipt['verification']='unverified'
                receipt['unresolved'].append('缺少阶段验收：'+', '.join(missing))
            q.finish(name, token, payload.get('result',''), bool(payload.get('blocked')), receipt)
            return {'saved': True, 'task_id':task['id'], 'status':task['status'], 'receipt':receipt}
        if action == 'step':
            tool = payload.get('name')
            target=payload.get('target')
            if target is not None:
                validate_target(target)
                if tool!='mobile_click_on_screen_at_coordinates' or payload.get('arguments'):
                    raise ValueError('target只用于单击，不能同时提供坐标参数')
            mode = payload.get('observe', 'text')
            expected = payload.get('expected_text')
            settle_ms = payload.get('settle_ms',400)
            if type(settle_ms) is not int or not 400<=settle_ms<=5000:
                raise ValueError('settle_ms必须为400至5000的整数；等待不证明页面已加载')
            attempts = payload.get('read_attempts',1)
            if type(attempts) is not int or not 1<=attempts<=3 or (attempts>1 and (mode!='text' or expected is None)):
                raise ValueError('read_attempts为1至3；多次读回必须指定文字预期')
            if tool not in ALLOWED or tool in READS: raise ValueError('step只执行一个允许的输入动作')
            if mode not in ('text','screenshot'): raise ValueError('observe必须为text或screenshot')
            if expected is not None and (mode != 'text' or not isinstance(expected,str) or not expected.strip() or len(expected)>500):
                raise ValueError('expected_text仅支持文字读回，且需为1至500字')
            for key,label in (('progress','进度'),('next_action','下一步')):
                if payload.get(key) is not None and (not isinstance(payload[key],str) or len(payload[key])>16000):
                    raise ValueError(label+'必须是文字；可省略，沿用上次进度')
            if payload.get('observation_id') is not None and (not isinstance(payload['observation_id'],str) or not payload['observation_id'].strip()):
                raise ValueError('observation_id 需为非空文字；也可以省略，由控制台先观察')
            async with asyncio.timeout(55), self.op:
                task=q.check(name,token)
                if task.get('long_task'):
                    kind = payload.get('input_kind')
                    if kind not in ('navigation','send'):
                        raise ValueError('长任务需明确input_kind为navigation或send')
                    if (kind == 'send') != bool(payload.get('delivery_key')):
                        raise ValueError('发送必须标注delivery_key，导航不得冒用发送台账')
                needs_observe = 1 if (target is not None or not payload.get('observation_id')) else 0
                scope = payload.get('script_scope')
                q.ensure_budget(task, 1 + attempts + (2 if scope else needs_observe))
                scoped_tree = None
                if scope:
                    async def scope_read(tool, args):
                        return await self.agent_tool('call', {'name': tool, 'arguments': args}, name, token, agent)
                    _, scoped_tree = await verify_scope(scope_read, scope)
                if task.get('pending_delivery'):
                    raise PermissionError('上次发送未确认，只能先读取现场并核验')
                q.checkpoint(name,token,
                    payload.get('progress') or task.get('checkpoint') or task.get('instruction',''),
                    payload.get('next_action') or '继续当前任务')
                started=time.monotonic()
                observation_id=payload.get('observation_id') or ''
                if target is not None:
                    current=scoped_tree or await self.agent_tool('call',{'name':'mobile_list_elements_on_screen','arguments':{}},name,token,agent)
                    if current.get('isError'):return current
                    observation_id=observation_id or latest_observation(current) or ''
                    point,reason=resolve_target(current.get('content',[]),target)
                    if point is None:
                        current['isError']=True
                        current.setdefault('content',[]).append({'type':'text','text':json.dumps({'phone_harness_step':{'action_dispatched':False,'target_check':reason,'instruction':'未点击；基于本次新观察重新决定，不猜坐标或盲重试'}},ensure_ascii=False)})
                        return current
                    payload={**payload,'arguments':point}
                if not observation_id:
                    # 0.20: an omitted observation_id is filled by a broker-side
                    # pre-action observation, so one phone_step is one round trip.
                    fresh=scoped_tree or await self.agent_tool('call',{'name':'mobile_list_elements_on_screen','arguments':{}},name,token,agent)
                    if fresh.get('isError'):return fresh
                    observation_id=latest_observation(fresh) or ''
                    if not observation_id:
                        raise ValueError('控制台的前置观察没有返回观察ID；请显式观察后再输入')
                payload={**payload,'observation_id':observation_id}
                self.observations.receipt(task['id'],q.generation,[{'criterion':'input source','observed':'current screen',
                    'observation_id':observation_id,'passed':False}],[])
                source=self.observations.records[observation_id]
                if source['tool'] not in ('mobile_list_elements_on_screen','mobile_take_screenshot'):
                    raise ValueError('输入必须基于界面文字或截图，不能使用应用列表等观察')
                if payload.get('delivery_key') is not None:
                    q.begin_delivery(task, payload['delivery_key'])
                result=await self.agent_tool('call',payload,name,token,agent, step_input=True)
                if result.get('isError'): return result
                for attempt in range(attempts):
                    try:
                        await asyncio.sleep(settle_ms/1000 if attempt==0 else .6)
                        observed=await self.agent_tool('call',{'name':'mobile_take_screenshot' if mode=='screenshot' else 'mobile_list_elements_on_screen','arguments':{}},name,token,agent)
                    except Exception as exc:
                        raise RuntimeError('动作可能已生效，但读回失败；先重新观察，禁止重放。'+str(exc)) from exc
                    if observed.get('isError'): return observed
                    texts=[b.get('text','') for b in observed.get('content',[]) if b.get('type')=='text' and 'phone_harness_observation' not in b.get('text','')]
                    check='not_requested' if expected is None else 'text_present' if any(expected in t for t in texts) else 'text_not_found'
                    if check!='text_not_found':break
                observed.setdefault('content',[]).append({'type':'text','text':json.dumps({'phone_harness_step':{
                    'action_dispatched':True,'target_check':'target_matched' if target is not None else 'not_requested','read_attempts':attempt+1,'readback':mode,'settle_ms':settle_ms,'expected_text_check':check,'elapsed_ms':round((time.monotonic()-started)*1000),
                    'instruction':'文字匹配不是任务完成；检查读回。未找到预期时先观察/换策略，不自动重复输入。'}},ensure_ascii=False)})
                return observed
        if action in ('tools','call'):
            if action == 'call' and payload.get('name') in FILE_NAMES:
                task=q.check(name,token)
                if task.get('long_task') and (q.stage(task) or {}).get('kind') != 'whole_task':
                    raise PermissionError('旧分阶段任务不混用文件预算；文件实测需当前整项任务授权')
            if action == 'call' and payload.get('name') not in ALLOWED | FILE_NAMES:
                raise ValueError('需要有效的手机工具名称；读取目录请使用 phone_tools')
            if action == 'call' and payload.get('name') == 'mobile_transfer_job':
                # Progress reads must not wait behind a long checksum; caller
                # renewal still requires the normal authenticated lease above.
                task=q.check(name,token)
                if task.get('long_task'):
                    q.ensure_budget(task,1)
                    task['steps']+=1
                    task['file_calls']=task.get('file_calls',0)+1
                    q.save()
                value=self.transfer_jobs.handle(payload['name'],payload.get('arguments') or {},task,name,token)
                return {'content':[{'type':'text','text':json.dumps(value,ensure_ascii=False)}]}
            async with self.op:
                return await self.agent_tool(action,payload,name,token,agent)
        raise ValueError('未知助手动作')

    @staticmethod
    def scope_task_view(task):
        return {k:task[k] for k in ('id','title','instruction','status','action','checkpoint','execution_mode')} | {
            'scope_card':scope_summary(task['scope_card'])}

    def script_session(self, key):
        if key not in self.script_sessions:
            self.script_sessions[key] = PhoneScripts(self.state_dir)
        return self.script_sessions[key]

    async def human_script(self, payload):
        from .scripts import TAP, checked
        generation = payload.get('generation')
        session = self.script_session(('human',))
        def ownership():
            if (self.queue.owner != 'human' or self.queue.generation != generation
                    or not self.device.connected or self.device.background_mode):
                raise PermissionError('请在主屏取得控制权后录制或运行脚本')

        ownership()
        if payload.get('operation') == 'stop':
            session.stop_requested = True
            return {'stopping': session.busy}

        def guard():
            ownership()
            if session.stop_requested:
                raise PermissionError('你已停止脚本，请核对最后一个动作')

        async def read(tool, args):
            guard()
            result = await self.device.backend(tool, args, generation, guard, '人工录制')
            guard()
            return result

        async def step(data):
            guard()
            point, _ = await verify_scope(read, data['script_scope'])
            guard()
            self.queue.revoke_continuations('人工操作改变现场：需重新检查阶段')
            result = await read(data['name'], point if data['name'] == TAP else data['arguments'])
            checked(result)
            await asyncio.sleep(.4)
            guard()
            return result

        if session.busy:
            raise ValueError('上一次脚本操作仍在执行')
        async with self.op:
            ownership()
            if payload.get('operation') == 'pick':
                from .primary_display import bridge
                from .scripts import choices
                point = (payload.get('fx'), payload.get('fy'))
                if not all(type(v) in (int, float) and 0 <= v < 1 for v in point):
                    raise ValueError('请选择投屏内的控件')
                port = ScriptPort(read, step)
                _, content = await port.screen()
                info = await bridge(self.device, 'primary_info')
                guard()
                x, y = point[0]*info['width'], point[1]*info['height']
                hits = []
                for row in choices(content):
                    left, top, width, height = row['bounds']
                    if left <= x < left+width and top <= y < top+height:
                        hits.append((width*height, row['target']))
                hits.sort(key=lambda hit: hit[0])
                if not hits or (len(hits) > 1 and hits[0][0] == hits[1][0]):
                    raise ValueError('该位置没有唯一控件，请从列表选择')
                return {'target': hits[0][1]}
            return await session.handle(
                payload, ScriptPort(read, step), ('human', generation))

    def publish_task(self, q, document, name):
        """Establish the scoped publish task for one signed review request.

        The Mac worker supplies the review ``job_id``; it does not need any
        other phone_start. The task is server-created, bound to this agent and
        to the proof's platform, and carries a bounded call allowance with no
        delivery allowance of its own: every outgoing send still goes through
        the shared delivery ledger keyed by this task.
        """
        preview = document.get('intent') == 'preview'
        task = None
        from .transport_guard import pending_send
        if not preview and document.get('review_document_id') and any(
                old.get('publish_review', {}).get('review_document_id') == document['review_document_id']
                and old.get('publish_review', {}).get('version_id') != document['version_id']
                and pending_send([old]) for old in q.data['tasks']):
            raise PermissionError('本稿其他版本有待核手机发送，请先核对原任务')
        for previous in q.data['tasks']:
            proof = previous.get('publish_review', {})
            if (proof.get('platform'), proof.get('job_id'), proof.get('version_id')) != (
                    document['platform'], document['job_id'], document['version_id']):
                continue
            if preview or proof.get('intent') == 'preview':
                raise PermissionError('预览任务编号不能作为重发或发布授权复用')
            # Only an explicitly reconciled, pre-send failure can reuse its task.
            # begin_delivery persists every attempt before dispatching to Android.
            from .publish_session import approved_session
            ticket = approved_session(self.state_dir, document)
            from .publish_recovery import start_recovery
            if start_recovery(q, previous, document, name, ticket):
                return previous
            stage = q.stage(previous) or {}
            if (previous.get('stop_reason') == 'needs_review' or stage.get('state') not in ('active','approved')
                    or stage.get('expires_at',0) <= time.time()):
                raise PermissionError('原任务需要完成续接检查；保留历史发送账和累计上限')
            reviewed = (stage.get('source') in ('human_console','assistant_user_attestation')
                        and stage.get('state') in ('approved','active')
                        and previous.get('status') == 'queued' and previous.get('agent') == name
                        and stage.get('expires_at',0) > time.time())
            if not (ticket and ticket.get('resume_task') == previous['id']
                    and (reviewed or (previous.get('status') in ('blocked', 'unverified')
                         and ticket.get('resume_state', 'blocked') == previous.get('status')))
                    and not previous.get('deleted_at')
                    and ticket.get('resume_after') == previous.get('guided_resume_at')
                    and not previous.get('pending_delivery')
                    and not previous.get('deliveries') and proof['images'] == document['images']
                    and proof['account'] == document['account']
                    and (reviewed or stage.get('source') == 'review_publisher_proof')):
                raise PermissionError('此渠道和稿件版本已有发布记录，请核对此次结果')
            task = previous
            q.ensure_budget(task,0)
            task.update(guided_resume_at=time.time(), agent=name, agent_name=self.agents[name]['name'])
            task['publish_review']['expires_at']=document['expires_at']
            task['action']='等待原助手使用已批准的副屏'
            q.save()
            return task
        if task is None:
            action = '预览' if preview else '发布'
            task = q.get(q.add(
                title=f"{action} {document['platform']} / {document['job_id']}"[:120],
                instruction=f"按已签名审稿证明在专属副屏{action}并回查：{document['job_id']} v{document['version_id']}",
                agent=name, agent_name=self.agents[name]['name'], authorized_new=True, display_only=True)['id'])
        task['publish_review'] = {'job_id': document['job_id'], 'version_id': document['version_id'],
                                  'platform': document['platform'], 'account': document['account'],
                                  'images': document['images'], 'expires_at': document['expires_at']}
        if document.get('review_document_id'):
            task['publish_review']['review_document_id'] = document['review_document_id']
        if preview:
            task['publish_review']['intent'] = 'preview'
        sends = 0 if preview else 1
        task['long_task'] = True
        task['execution_mode'] = 'background'
        task['task_limits'] = {'call_ceiling': task['steps'] + 400,
                               'delivery_ceiling': sends,
                               'expires_at': float(document['expires_at'])}
        task.setdefault('reviews', []).append({'id': secrets.token_hex(12), 'state': 'active',
                            'reviewed_at': time.time(), 'expires_at': float(document['expires_at']),
                            'source': 'review_publisher_proof', 'kind': 'whole_task',
                            'scope': task['instruction'], 'budget': 400,
                            'start_total': task['steps'], 'ceiling': task['steps'] + 400,
                            'max_deliveries': sends})
        task['action'] = '等待发布worker在专属副屏执行'
        q.save()
        return task

    async def publish_request(self, payload, name):
        """Broker-side dispatch for the publish worker entry point.

        Authority model:

        * the caller must be a registered agent, but does NOT need the global
          lease; that is what lets a publish worker coexist with a running
          job-search agent;
        * ``start`` binds a new publish job to an existing task of that agent,
          and mints a display-scoped job authorization kept server-side only;
        * every later operation re-checks that authorization plus the parent
          task budget, generation and the per-display hold state.
        """
        q = self.queue
        if name not in self.agents:
            raise PermissionError('请重新连接 MCP')
        agent = self.agents[name]
        agent['seen'] = time.monotonic()
        operation = payload.get('operation')
        jobs = self.multiscreen_jobs
        if operation == 'list':
            rows = []
            for job in jobs.jobs.values():
                if job.get('kind') == 'publish' and job.get('agent') == name and not job.get('finished_at'):
                    rows.append({'job': jobs.public(job),
                                 'grants': [jobs.grants.public(g) for g in jobs.grants.grants.values()
                                            if g['job_id'] == job['id']]})
            return {'jobs': rows, 'free_slots':jobs.displays.free_slots(), 'limits': _publish_limits()}
        if operation == 'start':
            # The ONLY way to create a publish display task: a signed review
            # request. A registered agent creating its own Mopu task is not
            # evidence that the operator confirmed this manuscript.
            from .publish_proof import verify_proof
            seen = q.data.setdefault('publish_proofs', [])
            document, signature = verify_proof(self.state_dir, payload.get('proof'), seen, self.device.config)
            if document['platform'] not in (payload.get('routes') or []):
                raise PermissionError('routes 必须与已签名证明的渠道一致')
            if payload.get('routes') != [document['platform']]:
                raise PermissionError('一个证明只对应一个渠道；分渠道分别签发')
            if document.get('review_document_id'):
                from .publish_policy import web_account
                if web_account(self.device.config, document['platform']) != document.get('review_account_id'):
                    raise PermissionError('本机未绑定本次网页授权的平台账号')
                if document.get('intent') != 'preview' and document['review_issued_at'] <= (q.data.get('last_human_stop_at') or 0):
                    raise PermissionError('人工接管前的网页授权已失效')
                if not self.device.connected:
                    return {'waiting': True, 'reason': 'device_connecting', 'retry_after': 2}
                if any(j.get('kind') == 'publish' and not j.get('finished_at') for j in jobs.jobs.values()):
                    return {'waiting': True, 'reason': 'publisher_busy', 'retry_after': 2}
            # No task, display or one-use proof is consumed while this app is busy.
            if jobs.busy_publish_route([document['platform']]):
                return {'waiting': True, 'reason': 'channel_busy', 'retry_after': 2}
            seen.append(signature)
            q.data['publish_proofs'] = seen[-500:]
            task = self.publish_task(q, document, name)
            job = await jobs.handle({'operation': 'start_publish',
                                     'routes': [document['platform']], 'preferred_slots':payload.get('preferred_slots',[]),
                                     'instruction': payload.get('instruction')},
                                    task, name, agent['token'])
            job = jobs.jobs[job['id']]
            job['_approved_review'] = document
            job['proof'] = {'job_id': document['job_id'], 'version_id': document['version_id'],
                            'platform': document['platform'], 'account': document['account'],
                            'images': document['images'], 'expires_at': document['expires_at'],
                            'signature': signature}
            q.save()
            return {'job': jobs.public(job), 'task_id': task['id'],
                    'proof': {'job_id': document['job_id'], 'version_id': document['version_id'],
                              'platform': document['platform'], 'account': document['account'],
                              'expires_at': document['expires_at']}}
        job_id = payload.get('job_id')
        job = jobs.jobs.get(job_id)
        if not job or job.get('kind') != 'publish' or job.get('agent') != name:
            raise PermissionError('不是本助手的发布副屏作业')
        task = q.get(job['task_id'])
        if operation == 'status':
            if not job.get('finished_at'):
                jobs.guard(job)
            return {'job': jobs.public(job),
                    'grants': [jobs.grants.public(g) for g in jobs.grants.grants.values()
                               if g['job_id'] == job['id']],
                    'limits': _publish_limits()}
        if operation == 'grant':
            approved = job['_approved_review']
            if approved['expires_at'] <= time.time() or any(payload.get(k) != approved[k] for k in ('platform','account','title','body')):
                raise PermissionError('发布授权与已确认稿件不一致或已到期')
            images = [{'name': i.get('name'), 'sha256': i.get('sha256')} for i in payload.get('selected_materials', [])]
            expected_mode = 'draft' if approved.get('intent') == 'preview' else 'publish'
            if images != approved['images'] or payload.get('mode', 'publish') != expected_mode:
                raise PermissionError('配图顺序或发布动作与已确认稿件不一致')
            jobs.guard(job)
            q.ensure_budget(task, 0)
            from .multiscreen_publish import PublishOps
            return await PublishOps(jobs).grant(payload, task, name, agent['token'])
        if operation == 'revoke':
            jobs.guard(job)
            from .multiscreen_publish import PublishOps
            return await PublishOps(jobs).revoke(payload, task, name, agent['token'])
        if operation == 'close':
            jobs.guard(job)
            from .multiscreen_publish import PublishOps
            return await PublishOps(jobs).close(payload, task, name, agent['token'])
        jobs.guard(job)
        q.ensure_budget(task, 0)
        from .publish_recipes import recipe_scope
        with recipe_scope(job.get('_recipes', {}).get(payload.get('platform'))):
            return await jobs.handle({**payload, 'operation': f'publish_{operation}'},
                                     task, name, agent['token'])

    async def agent_tool(self, action, payload, name, token, agent, step_input=False):
        q=self.queue
        task = q.check(name, token)
        file_call = action == 'call' and payload.get('name') in FILE_NAMES
        if task.get('long_task'):
            if file_call and (q.stage(task) or {}).get('kind') != 'whole_task':
                raise PermissionError('旧分阶段任务不混用文件预算；文件实测需当前整项任务授权')
            if action == 'call' and not file_call and payload.get('name') not in READS and not step_input:
                raise PermissionError('长任务输入必须使用phone_step并保留读回预算')
        if task.get('pending_delivery') and action == 'call' and payload.get('name') not in READS and not step_input:
            raise PermissionError('存在未确认发送；先读屏核验，禁止继续输入')
        if action == 'call' and payload.get('name') not in READS and not file_call and not step_input:
            # 0.20: a direct input observes the screen first, in this lease and
            # before the action, instead of failing once with "observe again".
            probe = await self.agent_tool('call', {'name':'mobile_list_elements_on_screen','arguments':{}},
                                          name, token, agent)
            if probe.get('isError'): return probe
        if not file_call or task.get('long_task'):
            q.ensure_budget(task, 0 if action == 'tools' else 1)
        if file_call: task['file_calls'] = task.get('file_calls', 0) + 1
        if action != 'tools' and (not file_call or task.get('long_task')): task['steps'] += 1
        tool_name = payload.get('name','')
        if action == 'call' and tool_name not in READS:
            self.observations.invalidate(task['id'])
        task['wait_reason'] = ''
        task['action'] = {'mobile_click_on_screen_at_coordinates':'正在点击手机界面，随后核对结果',
            'mobile_double_tap_on_screen':'正在双击手机界面，随后核对结果',
            'mobile_long_press_on_screen_at_coordinates':'正在长按手机界面，随后核对结果',
            'mobile_swipe_on_screen':'正在滑动手机界面，随后重新观察',
            'mobile_type_keys':'正在输入任务所需文字，随后读回',
            'mobile_launch_app':'正在打开应用，随后核对界面',
            'mobile_press_button':'正在使用手机导航，随后重新观察'}.get(tool_name,
            '正在读取手机工具说明' if action == 'tools' else '正在观察并核对当前手机界面')
        q.save()
        try:
            async with asyncio.timeout(55):
                if action == 'call' and tool_name in FILE_NAMES:
                    if tool_name in ('mobile_transfer_start','mobile_transfer_job'):
                        value = self.transfer_jobs.handle(tool_name, payload.get('arguments') or {}, task, name, token)
                    else:
                        def file_guard():
                            q.check(name, token)
                            if task.get('long_task'): q.ensure_budget(task,0)
                        value = await self.transfers.handle(tool_name, payload.get('arguments') or {}, task, file_guard)
                    result = {'content':[{'type':'text','text':json.dumps(value,ensure_ascii=False)}]}
                else:
                    result = await self.device.backend(None if action == 'tools' else payload.get('name'), payload.get('arguments'), q.generation,
                                                       lambda: q.check(name, token), agent['name'])
                    if action == 'tools': result['tools'].extend(FILE_TOOLS)
        except Exception as exc:
            self.observations.invalidate(task['id'])
            self.device.observed_at = 0
            if q.lease and q.lease['token'] == token:
                q.checkpoint(name, token, task['checkpoint'], '工具失败，先重新观察；不要重复上一步')
            raise exc
        q.check(name, token)  # Discard late results after human takeover.
        if action == 'tools':
            self.available_tools = {t['name'] for t in result.get('tools', [])}
            self.tools_checked_at = now()
            result['capabilities'] = catalog(self.device.connected, q.owner, self.available_tools, self.tools_checked_at)
        elif tool_name in READS and tool_name not in ('mobile_transfer_manifest','mobile_transfer_job') and not result.get('isError'):
            # Screen reads must also pass the backend's nonempty observation guard.
            valid = bool(result.get('content'))
            if tool_name in ('mobile_take_screenshot','mobile_list_elements_on_screen'):
                valid = valid and self.device.observed_generation == q.generation and self.device.observed_at > 0
            if valid:
                obs = self.observations.record(task['id'], q.generation, tool_name)
                result.setdefault('content', []).append({'type':'text','text':json.dumps({'phone_harness_observation':obs},ensure_ascii=False)})
        return result

    async def control(self, data):
        action = data.get('action')
        q = self.queue
        notice = None
        self.error = None
        if action in ('trash', 'restore', 'hold', 'resume'):
            ids = data.get('ids')
            if not isinstance(ids, list) or not ids or len(ids)>500 or any(not isinstance(i,str) for i in ids) or len(set(ids))!=len(ids):
                raise ValueError('请选择有效任务')
            q.manage(action, ids, validate_only=True)
            if action in ('trash','hold') and q.current in ids:
                await self.transition_to('human', '停止所选任务，等待在途动作结束；进度保留')
            async with self.transition, self.op:
                q.manage(action, ids)
            return self.snapshot()
        if action == 'position':
            q.position(data['id'], data.get('position'), data.get('expected_order'))
            return self.snapshot()
        if action == 'review_approve':
            async with self.transition, self.op:
                if q.get(data.get('id')).get('scope_card'):
                    raise PermissionError('已停止的范围卡不能人工续接；请在原对话申请新卡')
                q.approve_continuation(data)
            return self.snapshot()
        if action == 'activity_preference':
            if not isinstance(data.get('enabled'),bool): raise ValueError('记录开关需要布尔值')
            self.activity.data['enabled']=data['enabled'];self.activity.save()
            if not data['enabled']:self.activity.apps.end('disabled')
            return self.snapshot()
        if action == 'activity_seen':
            self.activity.data['seen_at']=time.time();self.activity.save()
            return self.snapshot()
        if action == 'activity_notify_test':
            await self.activity.test_notification()
            return self.snapshot()
        if action == 'mode_main':
            if q.lease or q.current: raise PermissionError('先接管并结束当前副屏任务，再恢复主屏投屏')
            async with self.transition, self.op:
                await self.device.prepare_mode('main')
            return self.snapshot()
        if action == 'connect':
            self.available_tools = None
            self.tools_checked_at = None
            async with self.transition:
                async with self.op:
                    if not self.device.connected:
                        await self.device.close()
                        await self.device.connect()
                    if not await self.resume_after_reconnect():
                        q.revoke_continuations('新连接：需要重新人工检查')
                        q.owner = 'human'
                        q.intake_open = False
                        q.intake_task = None
                        q.invalidate('新会话由你控制')
                        q.event('手机已连接，控制权归你')
                    self.wanted, self.retries, self.retry_at = True, 0, None
        elif action in ('takeover', 'pause', 'release'):
            if action == 'release' and not self.device.connected:
                raise ValueError('请先连接手机')
            owner = {'takeover':'human', 'release':'agent', 'pause':'paused'}[action]
            if action == 'pause' and q.owner == 'human': owner = 'human'
            await self.transition_to(owner, {'takeover':'手机交给你，助手停止读取和输入',
                'release':'已交给助手；等待获授权的任务领取',
                'pause':'全部手机任务已暂停'}[action],
                remember_handback=action in ('takeover', 'pause'), release=action == 'release')
        elif action in ('disconnect', 'reconnect'):
            self.available_tools = None
            self.tools_checked_at = None
            self.wanted, self.retry_at = False, None
            await self.transition_to('paused', '会话暂停，任务进度保留', remember_handback=True)
            async with self.op:
                await self.device.close()
                if action == 'reconnect':
                    await self.device.connect()
                    q.owner = 'human'
                    self.wanted, self.retries = True, 0
        elif action in ('quiet', 'screen_off', 'panel_power', 'rotate'):
            async with self.op:
                if q.current: self.observations.invalidate(q.current)
                if not self.device.connected: raise ValueError('请先连接手机')
                if action == 'quiet':
                    await self.device.quiet()
                    await self.device.sample()
                    await self.device.sample_activity()
                    audio = self.device.health_snapshot().get('audio',{}).get('data',{})
                    call_muted = all(audio.get('streams',{}).get(n,{}).get('silent') is True for n in ('VOICE_CALL','BLUETOOTH_SCO'))
                    notice = '基础与通话通道当前已静音；接通后持续核验' if call_muted else '基础静音已恢复；通话通道仍需检查'
                elif action == 'rotate':
                    if q.owner != 'human': raise ValueError('先接管手机，再切换横竖屏')
                    await self.device.clear_actions()
                    changed = await self.device.rotate()
                    notice = '已切换为' + ('横屏' if self.device.width > self.device.height else '竖屏') if changed else '已请求旋转；当前应用仍保持原方向'
                else:
                    on = False if action == 'screen_off' else data.get('on')
                    await self.device.set_panel(on)
                    notice = '实体屏幕已亮起，身边的人可以看到' if on else '实体屏幕已关闭，投屏继续'
                q.event(notice)
        elif action == 'move':
            q.move(data['id'], -1 if data.get('direction') == 'up' else 1)
        elif action == 'prioritize':
            owner = q.owner
            await self.transition_to('human' if owner == 'human' else 'paused', '保存当前任务进度，准备优先任务')
            q.prioritize(data['id'])
            if owner == 'agent': q.owner = 'agent'
        elif action == 'cancel':
            if q.current == data['id']:
                owner = q.owner
                await self.transition_to('human' if owner == 'human' else 'paused', '结束当前任务')
                q.cancel(data['id'])
                if owner == 'agent': q.owner = 'agent'
            else: q.cancel(data['id'])
        elif action == 'retry':
            t = q.get(data['id'])
            if t.get('scope_card'):
                raise PermissionError('范围卡不能重新排队；请在原对话申请新卡')
            if t.get('deleted_at') or t.get('user_held'):
                raise PermissionError('请先恢复任务并取消单独暂停')
            if q.needs_review(t) or t.get('long_task'):
                raise PermissionError('needs_review：请使用人工阶段审批，不得重排清零')
            if t['status'] not in ('blocked','unverified','paused'): raise ValueError('只有受阻、待核验或暂停任务可重新排队')
            t.setdefault('attempts',[]).append({k:t.get(k) for k in ('result','receipt','finished_at','steps','milestones')})
            t.update(status='queued', milestones=[], wait_reason='', action='等待原助手重新观察', prior_steps=t.get('prior_steps',0)+t['steps'], steps=0)
            q.save()
        elif action == 'edit':
            async with self.transition, self.op:
                q.edit(data['id'], data.get('title'), data.get('instruction'), data.get('expected_title'), data.get('expected_instruction'))
        elif action == 'add':
            agent = next((a for a in self.known_agents() if a['id']==data.get('agent')), None)
            if not agent: raise ValueError('先接入一个助手，再将任务交给它')
            q.add(data.get('title',''), data.get('instruction',''), data['agent'], agent['name'])
        elif action == 'close_preference':
            if not isinstance(data.get('enabled'), bool): raise ValueError('设置值无效')
            q.data['settings']['close_pauses'] = data['enabled']
            q.event('关闭窗口后暂停已开启' if data['enabled'] else '允许关闭窗口后保留会话；助手仍需取得控制权')
        else:
            raise ValueError('未知操作')
        result = self.snapshot()
        if notice: result['notice'] = notice
        return result

    async def panel_loop(self):
        # Hardware status only: never read UI or wait behind a long Agent action.
        # The connected Device still owns the shared process-level lock.
        previous = None
        while True:
            if self.device.connected:
                try:
                    async with asyncio.timeout(4):
                        panel = await self.device.sample_panel()
                    if panel != previous and panel in ('on', 'off'):
                        self.queue.event('实体屏幕读回：' + ('亮屏' if panel == 'on' else '息屏'))
                    previous = panel
                except Exception:
                    self.device.panel_sampled = None
            else:
                previous = None
            await asyncio.sleep(1.5)

    async def activity_loop(self):
        previous = set()
        while True:
            if self.device.connected:
                await self.device.sample_activity()
                h = self.device.health_snapshot()
                audio = h.get('audio',{}).get('data',{})
                signals = {'摄像头':h.get('camera',{}).get('data',{}).get('active'),
                           '手电筒':h.get('torch',{}).get('data',{}).get('active'),
                           '麦克风':audio.get('microphone',{}).get('active'),
                           '系统录屏':h.get('projection',{}).get('data',{}).get('active'),
                           '通话音频':audio.get('call_active')}
                active = {k for k,v in signals.items() if v is True}
                for name in active - previous: self.queue.event(name + ('正在亮灯' if name == '手电筒' else '正在使用') + ('；静音不能保证通话无声' if name == '通话音频' else ''))
                for name in previous - active:
                    self.queue.event(name + ('已停止' if signals[name] is False else '状态暂时无法核验'))
                previous = active
            else: previous = set()
            await asyncio.sleep(2)

    async def pause_for_closed_console(self):
        self.closed_view_at = None
        self.wanted, self.retry_at = False, None
        # Closing the window is an interruption, not a decision to stop: keep the
        # opted-in task so one console handback resumes it within its original limits.
        await self.transition_to('paused', '控制台已关闭，自动暂停；重新打开后点「交给助手」继续原任务',
                                 remember_handback=True)
        async with self.op: await self.device.close()

    async def monitor_loop(self):
        tick = 0
        while True:
            await asyncio.sleep(2)
            self.queue.expire()
            tick += 1
            if self.device.connected and tick % 5 == 0 and not self.op.locked():
                try:
                    async with self.op:
                        await self.device.sample()
                except Exception:
                    self.device.telemetry.update(quiet=None, haptic_disabled=None)
                    self.device.health.pop('settings',None)
            if self.closed_view_at and not any(not task.done() for task in self.multiscreen_jobs.workers) and not self.device.background_mode and not self.device.watchers and time.monotonic()-self.closed_view_at > 12 and self.queue.data['settings']['close_pauses']:
                await self.pause_for_closed_console()
            from .watchdog import tick as watchdog_tick
            await watchdog_tick(self)
            if self.grace and not self.device.connected:
                self.grace_task()  # Ends the grace once its window has passed.

    async def notification_loop(self):
        while True:
            await self.activity.tick(self.device.connected)
            await asyncio.sleep(1)


@web.middleware
async def secure(request, handler):
    c = request.app['console']
    if request.host != c.origin.removeprefix('http://'):
        raise web.HTTPForbidden(text='Invalid Host')
    origin = request.headers.get('Origin')
    if origin and origin != c.origin:
        raise web.HTTPForbidden(text='Invalid Origin')
    if request.path.startswith('/api/') or request.path == '/stream':
        token = request.headers.get('X-Phone-Token') or request.query.get('token', '')
        if not secrets.compare_digest(token, c.token):
            raise web.HTTPForbidden(text='Unauthorized local client')
    try:
        response = await handler(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response
    except (ValueError, RuntimeError, OSError, KeyError) as exc:
        c.error = '操作超时；请先观察当前界面，不要重放输入' if isinstance(exc, TimeoutError) else str(exc)
        return web.json_response({'error': c.error}, status=409)


async def home(request):
    c = request.app['console']
    page = (WEB / 'index.html').read_text().replace('__PHONE_TOKEN__', c.token)
    return web.Response(text=page, content_type='text/html', headers={
        'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'"})


async def publisher_health(request):
    c = request.app['console']
    platform = request.query.get('platform')
    from .multiscreen_publish import ROUTES
    from .publish_policy import web_account
    from .transport_guard import pending_send
    if (platform not in ROUTES or not web_account(c.device.config, platform)
            or not c.device.connected or c.op.locked()
            or pending_send(c.queue.data['tasks'])
            or any(not t.done() for t in c.multiscreen_jobs.workers)):
        return web.json_response({'ready': False})
    spec = ROUTES[platform]
    try:
        async with asyncio.timeout(2.5), c.op:
            c.device.check_transport()
            from .display_safety import check_ready, foreground
            awake, locked = check_ready(await c.device.shell('dumpsys', 'power'),
                                       await c.device.shell('dumpsys', 'window', 'policy'))
            # A known lock gets a broker attempt so it produces a real alert.
            # The health path itself is read-only and never wakes anything.
            if locked is True:
                return web.json_response({'ready': True, 'phone_locked': True})
            if awake is None or locked is not False:
                return web.json_response({'ready': False})
            if awake:
                from .publish_gallery import ANDROID_PICKER_PACKAGES
                if await foreground(c.device) in {spec['package'], *ANDROID_PICKER_PACKAGES}:
                    return web.json_response({'ready': False})
            version = await c.device.shell('dumpsys', 'package', spec['package'])
            from .publish_recipes import version_name, recipe
            name = version_name(version)
            plan = recipe(platform, name, c.state_dir / 'recipes')
            return web.json_response({'ready': True, 'app_version': name,
                                      'pairing_required': plan['app_version'] != name})
    except (OSError, TimeoutError, RuntimeError, ValueError):
        return web.json_response({'ready': False})


async def state(request):
    return web.json_response(request.app['console'].snapshot())


async def control(request):
    return web.json_response(await request.app['console'].control(await request.json()))


async def human_script(request):
    return web.json_response(await request.app['console'].human_script(await request.json()))


async def agent(request):
    c = request.app['console']
    payload = await request.json()
    if payload.get('action') == 'register':
        ident = payload.get('agent','')
        if not ident or len(ident) > 80 or not all(x.isalnum() or x in '-_' for x in ident):
            raise ValueError('助手标识只能包含字母、数字、横线')
        existing = c.agents.get(ident)
        # Same named integration reconnects to its queue, but invalidates its old lease.
        if existing:
            c.scope.end(ident, '原对话重新连接；旧范围卡失效')
        if existing and c.queue.lease and c.queue.lease['agent'] == ident:
            c.queue.invalidate('原助手重新连接，必须重新观察')
        token = secrets.token_urlsafe(32)
        c.agents[ident] = {'name': str(payload.get('name',ident))[:80], 'token': token, 'seen': time.monotonic()}
        return web.json_response({'agent': ident, 'agent_token':token})
    return web.json_response(await c.agent_request(payload))


async def authorized_control(request):
    """Compatibility CLI: same authenticated broker, no new agent registration.

    The console bearer is already checked by secure. Reuse the registered
    identity server-side without disclosing/rotating its private credential.
    All task/generation/one-use grant checks remain in agent_request.
    """
    c = request.app['console']
    payload = await request.json()
    registered = c.agents.get(payload.get('agent'))
    if not registered:
        raise PermissionError('请先通过原MCP客户端读取phone_status建立助手身份')
    return web.json_response(await c.agent_request({**payload,
        'action':'request_control', 'agent_token':registered['token']}))


async def stream(request):
    c = request.app['console']
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=32768, compress=False)
    await ws.prepare(request)
    c.closed_view_at = None
    c.device.watchers.add(ws)
    if c.device.width:
        await ws.send_json({'type':'size', 'width':c.device.width, 'height':c.device.height})
    if c.device.config_packet:
        await ws.send_bytes(c.device.config_packet)
        if c.device.connected: await c.device.send(bytes([17]))  # reset video produces a fresh key frame
    try:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT: continue
            try:
                data = json.loads(msg.data)
                if data.get('type') == 'refresh':
                    if c.device.connected: await c.device.send(bytes([17]))
                    continue
                async with c.op:
                    if c.queue.owner != 'human' or data.get('generation') != c.queue.generation:
                        raise PermissionError('你还没有控制权，请先点击“我来操作”')
                    c.queue.revoke_continuations('人工操作改变现场：需重新检查阶段')
                    if data.get('type') == 'key': await c.device.key(int(data['code']))
                    elif data.get('type') == 'touch':
                        def guard_touch():
                            if c.queue.owner != 'human' or data.get('generation') != c.queue.generation or ws.closed:
                                raise PermissionError('控制权已变化，滑动已停止')
                        await c.device.touch(int(data['action']), data['x'], data['y'], int(data['width']), int(data['height']), guard_touch)
                    elif data.get('type') == 'text': await c.device.text(data.get('text',''))
                    else: raise ValueError('未知手机输入')
                    c.device.observed_at = 0
            except (ValueError, RuntimeError, PermissionError, KeyError) as exc:
                await ws.send_json({'type':'error','message':str(exc)})
    finally:
        if ws.exception():
            print('Viewer socket error:', type(ws.exception()).__name__, str(ws.exception())[:160], flush=True)
        c.device.watchers.discard(ws)
        async with c.op:
            with contextlib.suppress(Exception): await c.device.release_touch()
        if not c.device.watchers: c.closed_view_at = time.monotonic()
    return ws


async def serve(config, state_dir):
    from .transport_guard import require_enabled
    require_enabled(state_dir)
    c = Console(config, state_dir)
    app = web.Application(middlewares=[secure], client_max_size=60000)
    app['console'] = c
    app.router.add_get('/', home)
    app.router.add_static('/static/', WEB)
    app.router.add_get('/api/state', state)
    app.router.add_get('/api/publisher-health', publisher_health)
    from .multiscreen_console import console_view
    app.router.add_route('*','/api/multiscreen/{job}/{operation}/{display}',console_view)
    app.router.add_post('/api/control', control)
    app.router.add_post('/api/agent', agent)
    app.router.add_post('/api/script', human_script)
    app.router.add_post('/api/request-control', authorized_control)
    from .multiscreen_backend import view as multiscreen_view
    app.router.add_route('*','/ms/{key}/{operation}/{display}',multiscreen_view)
    app.router.add_get('/stream', stream)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', config.get('port', 0))
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    c.origin = f'http://127.0.0.1:{port}'
    socket_dir = private_directory(config, state_dir)
    android_socket = socket_dir / ('web-' + secrets.token_hex(4) + '.sock') if socket_dir else None
    if android_socket:
        await web.UnixSite(runner, str(android_socket)).start()
        c.android_endpoint = 'localfilesystem:' + str(android_socket)
    atomic(Path(state_dir)/'endpoint.json', {'url':c.origin,'token':c.token,'pid':__import__('os').getpid()})
    print(c.origin, flush=True)
    if config.get('auto_connect', True):
        c.wanted, c.retry_at = True, time.monotonic()
    c.monitor = asyncio.create_task(c.monitor_loop())
    panel_monitor = asyncio.create_task(c.panel_loop())
    activity_monitor = asyncio.create_task(c.activity_loop())
    input_monitor = asyncio.create_task(c.inputs.run())
    app_monitor = asyncio.create_task(c.app_activity.run())
    notifications = asyncio.create_task(c.notification_loop())
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        await stop.wait()
    finally:
        c.monitor.cancel()
        panel_monitor.cancel()
        activity_monitor.cancel()
        input_monitor.cancel()
        app_monitor.cancel()
        notifications.cancel()
        await asyncio.gather(c.monitor, panel_monitor, activity_monitor, input_monitor, app_monitor, notifications, return_exceptions=True)
        c.queue.invalidate('服务结束，等待手动恢复')
        await c.multiscreen_jobs.close()
        await c.transfer_jobs.close()
        async with c.op: await c.device.close()
        await asyncio.gather(*(ws.close() for ws in list(c.device.watchers)), return_exceptions=True)
        await runner.cleanup()
        if android_socket: android_socket.unlink(missing_ok=True)
