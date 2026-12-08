"""Lease-scoped virtual-display lifecycle. No alternate grant or automatic reclaim."""
import asyncio
import contextlib
import json
import re
import secrets
import time
import traceback
from .tasks import atomic, now

class MultiscreenJobs:
    def __init__(self, console, backend=None):
        self.c = console
        self.backend = backend
        self.jobs = {}
        self.workers = set()
        from .multiscreen_publish import DisplayCoordinator, PublishGrants
        # One central coordinator for owned displays and the shared registry;
        # no second controller and no divergent 2 -> 6 screen logic.
        self.displays = DisplayCoordinator(console)
        self.grants = PublishGrants(console)

    def guard(self, job, cost=0, *, display=None, mutates=True):
        """Display-scoped authority.

        Exactly two authorities are accepted: the original whole-phone lease
        (unchanged behaviour), and a job-scoped display authorization used by a
        publishing worker that must run while another agent still holds the
        exclusive whole-phone lease. A display authorization is never issued to
        a client, never renews or replaces the global lease, and never unlocks
        any whole-phone tool.
        """
        self.c.device.check_transport()
        if job.get('_primary_fence_failed'):
            raise PermissionError('主屏前台改变；作业已停止')
        q = self.c.queue
        if job.get('scope') != 'display' and q.generation != job['generation']:
            raise PermissionError('副屏租约代际已变化')
        if job.get('scope') == 'display':
            if q.data.get('last_human_stop_at') != job.get('_last_human_stop_at'):
                raise PermissionError('人工已接管手机')
            task = self.check_display(job)
        else:
            # Work must never renew its own assistant lease.
            expiry = q.lease['expires'] if q.lease else None
            task = q.check(job['agent'], job['_lease'])
            q.lease['expires'] = expiry
        if task['id'] != job['task_id']:
            raise PermissionError('副屏任务归属已变化')
        q.ensure_budget(task, cost)
        if job['status'] not in ('starting', 'running'):
            raise PermissionError('副屏任务已停止')
        if display is not None and mutates and (display in job.get('_held', set()) or
                job.get('_hold_all') and display not in job.get('_returned', set())):
            raise PermissionError('副屏由人工接管')
        if cost:
            task['steps'] += cost
            if mutates:
                self.c.observations.invalidate(task['id'], display)
            q.save()
        return task

    def check_display(self, job):
        """Validate a display-scoped authorization without touching the queue.

        The parent task, its budget and its receipts stay authoritative; this
        only proves the caller still is the agent the job was bound to.
        """
        token = job.get('_display_lease')
        if not isinstance(token, str) or len(token) < 16:
            raise PermissionError('显示授权无效')
        if not secrets.compare_digest(token, job.get('_display_token') or ''):
            raise PermissionError('显示授权已失效')
        agents = getattr(self.c, 'agents', None)
        agent = agents.get(job['agent']) if isinstance(agents, dict) else None
        if agent is not None and not secrets.compare_digest(str(agent.get('token') or ''), token):
            raise PermissionError('发布助手身份已失效；重新登记后再操作')
        if time.monotonic() > job.get('_display_expires', 0):
            raise PermissionError('显示授权已到期；重新授权后再操作')
        return self.c.queue.get(job['task_id'])

    def public(self, job):
        return {k:v for k,v in job.items() if not k.startswith('_')}

    def save(self, job):
        atomic(self.c.state_dir/'multiscreen'/f"{job['id']}.json", self.public(job))

    def held_displays(self):
        return sorted({screen.display for job in self.jobs.values() if not job.get('finished_at')
                       for screen in getattr(job.get('_backend'), 'screens', [])
                       if screen.display is not None and (screen.display in job.get('_held', set())
                       or job.get('_hold_all') and screen.display not in job.get('_returned', set()))})

    async def inventory(self, job):
        self.guard(job)
        backend=job.get('_backend')
        screens=[]
        island=None
        if backend and backend.entered:
            state=await backend.bridge('status')
            island=state.get('island')
            for row in state['screens']:
                if row['id'] not in {s.display for s in backend.screens}:continue
                screens.append({k:row.get(k) for k in ('id','app','step','status')} | {
                    'display':row['id'],'paused':bool(row.get('paused') or row['id'] in job.get('_held',set()) or (job.get('_hold_all') and row['id'] not in job.get('_returned',set()))),
                    'phone_paused':bool(row.get('paused'))})
        return {'primary':{'display':0,'status':'human-owned'},'screens':screens,'job_id':job['id'],'island':island}

    async def hold(self, job, display, paused):
        async with self.c.op:
            self.guard(job)
            ids={s.display for s in job['_backend'].screens}
            if display != -1 and display not in ids:raise ValueError('Unknown owned display')
            held=job.setdefault('_held',set())
            targets=ids if display == -1 else {display}
            returned=job.setdefault('_returned',set())
            if display == -1:job['_hold_all']=paused;returned.clear()
            if paused:held.update(targets);returned.difference_update(targets)
            else:held.difference_update(targets);returned.update(targets)
            job['_human_epoch']=job.get('_human_epoch',0)+1
            self.c.observations.invalidate(job['task_id'])
            epochs=job.setdefault('_display_epochs',{})
            for ident in targets: epochs[ident]=epochs.get(ident,0)+1
        return await self.inventory(job)

    async def handle(self, payload, task, agent, token):
        op = payload.get('operation')
        if op == 'catalog':
            self.c.queue.check(agent,token)
            raw = await self.c.device.shell('cmd','package','query-activities','--brief',
                                            '-a','android.intent.action.MAIN','-c','android.intent.category.LAUNCHER')
            self.c.queue.check(agent,token)
            return {'components':sorted(set(re.findall(r'^\s*([\w.$]+/[\w.$]+)\s*$',raw,re.M))),
                    'free_slots':self.displays.free_slots()}
        if op == 'start_publish':
            return await self.start_publish(payload, task, agent, token)
        if op in ('publish_open', 'publish_observe', 'publish_step', 'publish_readback',
                  'publish_reclaim', 'publish_close', 'publish_import_materials', 'publish_compose', 'publish_check_profile', 'publish_pick_material', 'publish_inspect_works', 'publish_review_back', 'publish_verify_work', 'publish_cleanup_preview'):
            from .multiscreen_publish import PublishOps
            job = self.jobs.get(payload.get('job_id'))
            if not job or job.get('kind') != 'publish' or job['task_id'] != task['id'] or job['agent'] != agent:
                raise PermissionError('不是当前任务的发布副屏作业')
            ops = PublishOps(self)
            return await getattr(ops, op.removeprefix('publish_'))(payload, task, agent, token)
        if op == 'list':
            jobs=[j for j in self.jobs.values() if j['task_id']==task['id'] and j['agent']==agent and not j.get('finished_at')]
            return {'primary':{'display':0,'status':'human-owned'},'free_slots':self.displays.free_slots(), 'jobs':[await self.inventory(j) for j in jobs]}
        if op in ('status','stop','takeover','takeover_all','observe','screenshot','step'):
            job = self.jobs.get(payload.get('job_id'))
            if not job or job['task_id'] != task['id'] or job['agent'] != agent:
                raise PermissionError('不是当前任务的副屏')
            if op in ('observe','screenshot','step'):
                if not job.get('manual'): raise PermissionError('manual control not enabled')
                from .multiscreen_manual import control
                return await control(self,job,payload,task)
            if op in ('takeover','takeover_all'):
                return await self.hold(job,-1 if op=='takeover_all' else payload.get('display'),True)
            if op == 'stop' and not job.get('finished_at'):
                job['status']='stopping'
                job['_worker'].cancel()
                await asyncio.gather(job['_worker'],return_exceptions=True)
            return self.public(job)
        if op not in ('start','start_manual'): raise ValueError('unsupported operation')
        manual=op=='start_manual'
        components=payload.get('components')
        if manual:
            if not task.get('long_task') or task.get('execution_mode')!='background': raise PermissionError('background whole-task authorization required')
            from .multiscreen_publish import PUBLISH_SCREEN_TOTAL_MAX
            if (not isinstance(components,list) or not 1<=len(components)<=PUBLISH_SCREEN_TOTAL_MAX
                    or any(not isinstance(c,str) or len(c)>200 or not re.fullmatch(r'[\w.$]+/[\w.$]+',c) for c in components)):
                raise ValueError('需要一至六个真实安装的启动组件')
            packages = [component.split('/')[0] for component in components]
            if len(set(packages)) != len(packages):
                raise ValueError('同一个应用需要在同一副屏上顺序操作')
            from .public_config import blocked_component_prefixes, device_config
            if any(c.startswith(blocked_component_prefixes(device_config(self.c))) for c in components):
                raise PermissionError('该组件超出普通副屏任务范围')
        instruction=payload.get('instruction')
        if not isinstance(instruction,str) or not 1<=len(instruction)<=2000:
            raise ValueError('需要一句任务，最多2000字')
        soak=payload.get('soak_seconds',0)
        if type(soak) is not int or not 0<=soak<=2400:raise ValueError('soak_seconds须为0-2400')
        if self.backend is None:
            raise RuntimeError('副屏设备后端尚未装配；不创建显示或改主屏')
        # The backend reserves the planned packages and available displays
        # before opening anything. Independent jobs may progress together.
        job={'id':secrets.token_hex(10),'task_id':task['id'],'agent':agent,
             'generation':self.c.queue.generation,'instruction':instruction,
             'status':'starting','started_at':now(),'screens':[],'soak_seconds':soak,'preferred_slots':payload.get('preferred_slots',[]),
             '_lease':token,'manual':manual,'components':components if manual else None}
        self.guard(job)
        self.jobs[job['id']]=job
        worker=asyncio.create_task(self.work(job))
        job['_worker']=worker;self.workers.add(worker);worker.add_done_callback(self.workers.discard)
        self.save(job)
        return self.public(job)

    def busy_publish_route(self, routes):
        return next((route for route in routes for job in self.jobs.values()
                     if not job.get('finished_at') and route in job.get('publish_routes', ())), None)

    async def start_publish(self, payload, task, agent, token):
        """Create one publish job bound to an existing, server-confirmed task.

        Unlike ``start``/``start_manual`` this does NOT require the caller to
        hold the exclusive whole-phone lease: a publishing worker must be able
        to create and drive its own publish displays while another agent still
        holds the global job-search lease. The display authorization is minted
        here, server-side, and is never returned to the client.
        """
        from .multiscreen_publish import ROUTES
        routes = payload.get('routes')
        if not isinstance(routes, list) or not 1 <= len(routes) <= 2:
            raise ValueError('routes 必须为1至2个渠道')
        if len(set(routes)) != len(routes) or any(r not in ROUTES for r in routes):
            raise ValueError('routes 只支持 xhs 与 douyin，且不重复')
        instruction = payload.get('instruction')
        if not isinstance(instruction, str) or not 1 <= len(instruction) <= 2000:
            raise ValueError('需要一句任务，最多2000字')
        if self.backend is None:
            raise RuntimeError('副屏设备后端尚未装配；不创建显示或改主屏')
        if not task.get('long_task') or task.get('execution_mode') != 'background':
            raise PermissionError('发布副屏需要 background 整项任务授权')
        if self.busy_publish_route(routes):
            raise PermissionError('该渠道的发布副屏已有任务')
        job = {'id': secrets.token_hex(10), 'task_id': task['id'], 'agent': agent,
               'generation': self.c.queue.generation, 'instruction': instruction,
               'status': 'starting', 'started_at': now(), 'screens': [], 'soak_seconds': 0,
               'kind': 'publish', 'scope': 'display', 'publish_routes': routes, 'preferred_slots':payload.get('preferred_slots',[]),
               '_last_human_stop_at': self.c.queue.data.get('last_human_stop_at'),
               '_lease': token, '_display_lease': token, '_display_token': token,
               '_display_expires': time.monotonic() + 3600, 'manual': False, 'components': None}
        self.guard(job)
        self.jobs[job['id']] = job
        worker = asyncio.create_task(self.work_publish(job))
        job['_worker'] = worker; self.workers.add(worker); worker.add_done_callback(self.workers.discard)
        self.save(job)
        return self.public(job)

    async def work_publish(self, job):
        from .multiscreen_publish import PublishBackend
        backend = None
        execution = None
        try:
            backend = PublishBackend(self.c, job, lambda cost=0, display=None: self.guard(job, cost, display=display))
            execution = asyncio.create_task(backend.run())
            job['status'] = 'running'; self.save(job)
            last_pulse = 0.0
            while not execution.done():
                self.guard(job)
                if getattr(backend, 'entered', False) and time.monotonic() - last_pulse >= 3:
                    await backend.bridge('heartbeat', {'held': self.held_displays()})
                    last_pulse = time.monotonic()
                await asyncio.sleep(.1)
            job['result'] = await execution
            self.guard(job)
            job['status'] = 'complete'
        except (Exception, asyncio.CancelledError) as exc:
            job['status'] = 'interrupted'
            job['error'] = str(exc)[:250] or ('任务停止' if isinstance(exc, asyncio.CancelledError) else type(exc).__name__)
            job['error_type'] = type(exc).__name__
            job['error_trace'] = traceback.format_exception(exc)[-4:]
            if isinstance(exc, BaseExceptionGroup): job['causes'] = [str(e)[:250] for e in exc.exceptions]
        finally:
            if execution and not execution.done(): execution.cancel()
            if execution: await asyncio.gather(execution, return_exceptions=True)
            try:
                job['cleanup'] = await backend.close() if backend else {'closed_owned_transports': True, 'resources': []}
            except Exception as exc:
                job['cleanup'] = {'verified': False, 'error': str(exc)[:250]}
            self.grants.revoke_for_job(job, '发布副屏作业结束；授权随之失效')
            task = self.c.queue.get(job['task_id'])
            if task.get('publish_review'):
                delivered = any(row.get('outcome') == 'delivered' for row in task.get('deliveries', []))
                previewed = (task['publish_review'].get('intent') == 'preview'
                             and (task.get('preview_receipt') or {}).get('preview_verified') is True)
                task.update(status='done' if delivered or previewed else 'unverified',
                            action='已核对发布前预览' if previewed else '副屏已结束')
                stage = self.c.queue.stage(task)
                if stage and stage.get('state') in ('active', 'approved'):
                    if not delivered and not previewed:
                        self.c.queue.stop_for_review(task, '发布会话结束；旧审批阶段立即失效')
                    else:
                        stage.update(state='closed', closed_at=now())
                self.c.queue.save()
            if (job.get('cleanup') or {}).get('display_absence_readback') or not self.displays.rows_for(job):
                self.displays.unreserve(job)
            job['finished_at'] = now(); self.save(job)

    async def work(self, job):
        backend=None
        execution=None
        try:
            if job.get('manual'):
                from .multiscreen_manual import Backend
                backend=Backend(self.c,job,lambda cost=0:self.guard(job,cost))
            else:
                backend=self.backend(job,lambda cost=0:self.guard(job,cost))
            job['_backend'] = backend
            # Backend owns only resources in its manifest, never arbitrary PIDs.
            execution=asyncio.create_task(backend.run())
            job['status']='running';self.save(job)
            last_pulse=0.0
            while not execution.done():
                self.guard(job)
                if getattr(backend,'entered',False) and time.monotonic()-last_pulse>=3:
                    await backend.bridge('heartbeat', {'held': self.held_displays()})
                    last_pulse=time.monotonic()
                await asyncio.sleep(.1)
            job['result']=await execution
            self.guard(job)
            job['status']='partial' if isinstance(job['result'],list) and any(r.get('verified') is False for r in job['result']) else 'complete'
        except (Exception,asyncio.CancelledError) as exc:
            job['status']='interrupted';job['error']=str(exc)[:250] or ('任务停止' if isinstance(exc,asyncio.CancelledError) else type(exc).__name__)
            job['error_type']=type(exc).__name__
            job['error_trace']=traceback.format_exception(exc)[-4:]
            if isinstance(exc,BaseExceptionGroup):job['causes']=[str(e)[:250] for e in exc.exceptions]
        finally:
            if execution and not execution.done():execution.cancel()
            if execution:await asyncio.gather(execution,return_exceptions=True)
            # Narrow cleanup remains permitted after revocation: close only owned
            # sockets/process handles/mappings, never new screen reads or inputs.
            try:job['cleanup']=await backend.close() if backend else {'closed_owned_transports':True,'resources':[]}
            except Exception as exc:job['cleanup']={'verified':False,'error':str(exc)[:250]}
            if job['status']=='complete' and job.get('cleanup',{}).get('display_absence_readback'):
                job['observation']=self.c.observations.record(job['task_id'],job['generation'],'phone_multiscreen_result')
            if job.get('cleanup', {}).get('display_absence_readback') or not self.displays.rows_for(job):
                self.displays.unreserve(job)
            job['finished_at']=now();self.save(job)

    async def close(self):
        for w in list(self.workers):w.cancel()
        await asyncio.gather(*self.workers,return_exceptions=True)
