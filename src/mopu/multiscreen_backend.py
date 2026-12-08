"""device-a backend: bounded read-only Settings/Calculator acceptance domain.
The model splits a sentence; trusted recipes execute with fresh node validation.
No raw model command is ever executed.
"""
from .local_transport import adb_env, create_forward, open_forward, forward_spec
from .public_config import bridge_authority, calculator_package, device_config
from .transport_guard import stop_process
import asyncio, contextlib, json, os, re, secrets, shlex, struct, time
from pathlib import Path
from .tasks import atomic

def acceptance_apps(config=None):
    package = calculator_package(config)
    return {'settings':('设置','com.android.settings/.Settings'),
            'calculator':('计算器', package + '/.Calculator')}

class Screen:
    def __init__(self,b,name):self.b=b;self.name=name;self.scid=secrets.randbits(31);self.port=None;self.proc=None;self.writers=[];self.video=None;self.display=None;self.decoder=None;self.viewers=set();self.config_packet=None
    async def start(self, *, primary_fence=None):
        b=self.b;c=b.c.device.config
        from .display_safety import geometry
        async def shell(*args): return await b.adb('shell', *args)
        size, density = await geometry(shell)
        self.geometry = (size, density)
        remote=f'/data/local/tmp/codex-ms-{self.scid:08x}.jar'
        await b.adb('push',c['scrcpy_server'],remote)
        self.port=await create_forward(c,b.c.device.state,b.adb,f'localabstract:scrcpy_{self.scid:08x}')
        self.resource={'display':None,'scid':f'{self.scid:08x}','forward':self.port,'host_pid':None};b.manifest.append(self.resource);atomic(b.folder/'resources.json',b.manifest)
        self.logpath=b.folder/(self.name+'.log');self.log=self.logpath.open('wb');self.rawpath=b.folder/(self.name+'.h264');self.raw=self.rawpath.open('wb')
        before = await primary_fence() if primary_fence else None
        b.guard()
        self.proc=await asyncio.create_subprocess_exec(c['adb'],'-s',c['serial'],'shell','CLASSPATH='+remote,'app_process','/','com.genymobile.scrcpy.Server','5.0.1',f'scid={self.scid:08x}','tunnel_forward=true','audio=false','control=true','video_codec=h264','max_fps=30','video_bit_rate=4000000','send_device_meta=false','clipboard_autosync=false','power_on=false','stay_awake=false','keep_active=true','power_off_on_close=false',f'new_display={size}/{density}','display_ime_policy=local','vd_destroy_content=true','log_level=debug',stdout=self.log,stderr=self.log,env=adb_env(c,b.c.device.state))
        self.resource['host_pid']=self.proc.pid;atomic(b.folder/'resources.json',b.manifest)
        for _ in range(40):
            b.guard()
            w=None
            try:
                self.reader,w=await asyncio.wait_for(open_forward(self.port),2)
                if await asyncio.wait_for(self.reader.readexactly(1),1)!=b'\0':raise RuntimeError('invalid handshake')
                self.writers.append(w)
                break
            except (OSError,asyncio.TimeoutError,asyncio.IncompleteReadError):
                if w:w.close()
                await asyncio.sleep(.1)
            except BaseException:
                if w:w.close()
                raise
        else:raise RuntimeError('scrcpy handshake failed')
        self.cr,self.cw=await asyncio.wait_for(open_forward(self.port),2);self.writers.append(self.cw)
        if await asyncio.wait_for(self.reader.readexactly(4),2)!=b'h264':raise RuntimeError('codec mismatch')
        for _ in range(30):
            m=re.search(r'\(id=(\d+)\)',self.logpath.read_text())
            if m:break
            await asyncio.sleep(.1)
        if not m:raise RuntimeError('display not confirmed')
        self.display=int(m[1])
        if primary_fence:
            await primary_fence(before)
        self.resource['display']=self.display
        atomic(b.folder/'resources.json',b.manifest)
        if await geometry(shell, self.display) != self.geometry:
            raise RuntimeError('副屏尺寸或 DPI 未匹配主屏；不打开 App')
        self.framepath=b.folder/(self.name+'-latest.png')
        self.decoder=await asyncio.create_subprocess_exec('/opt/homebrew/bin/ffmpeg','-loglevel','error','-probesize','32','-analyzeduration','0','-flags','low_delay','-f','h264','-i','pipe:0','-vf',r"select=isnan(prev_selected_t)+gte(t-prev_selected_t\,0.5)",'-fps_mode','passthrough','-update','1','-atomic_writing','1','-y',str(self.framepath),stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.DEVNULL,stderr=self.log)
        self.video=asyncio.create_task(self.read())
        self.resource['display']=self.display
        atomic(b.folder/'resources.json',b.manifest)
    async def read(self):
        while True:
            h=await self.reader.readexactly(12)
            if h[0]&0x80:self.size=struct.unpack('>II',h[4:]);continue
            n=struct.unpack('>I',h[8:])[0]
            if n>16000000:raise RuntimeError('video packet size limit')
            data=await self.reader.readexactly(n)
            packet=h+data
            if h[0]&0x40:self.config_packet=packet
            self.broadcast(packet)
            if self.raw.tell()<8_000_000:self.raw.write(data);self.raw.flush()
            self.decoder.stdin.write(data);await asyncio.wait_for(self.decoder.stdin.drain(),3)
    def broadcast(self, message):
        for q in tuple(self.viewers):
            try:q.put_nowait(message)
            except asyncio.QueueFull:
                self.viewers.discard(q)
                while not q.empty():q.get_nowait()
                q.put_nowait(None)
    async def close(self):
        self.broadcast(None)
        if self.video:self.video.cancel();await asyncio.gather(self.video,return_exceptions=True)
        for w in self.writers:w.close()
        self.closed_processes=True
        if self.proc and not await stop_process(self.proc):
            self.closed_processes=False
            self.b.c.device.fault_transport('multiscreen_cleanup_stuck', self.proc.pid)
        if self.decoder:
            if self.decoder.stdin:self.decoder.stdin.close()
            if not await stop_process(self.decoder):
                self.closed_processes=False
                self.b.c.device.fault_transport('decoder_cleanup_stuck', self.decoder.pid)
        if self.port:
            # Cleanup-only operation: exact manifest-owned mapping, no broad kill.
            with contextlib.suppress(Exception):await self.b.c.device.adb('-s',self.b.c.device.serial,'forward','--remove',forward_spec(self.port))
        if hasattr(self,'raw'):self.raw.close()
        if hasattr(self,'log'):self.log.close()

async def bind_callback(backend):
    base = int(backend.c.origin.rsplit(':', 1)[1])
    target = getattr(backend.c, 'android_endpoint', None)
    if backend.c.device.config.get('host_transport') == 'unix' and not target:
        raise RuntimeError('Private Android callback socket unavailable')
    async with backend.c.multiscreen_jobs.displays.lock:
        used = {line.split()[-2] for line in (await backend.adb('reverse', '--list')).splitlines()
                if len(line.split()) >= 2}
        for port in range(base, base + 32):
            if f'tcp:{port}' in used:
                continue
            await backend.adb('reverse', '--no-rebind', f'tcp:{port}', target or f'tcp:{base}')
            backend.reverse_port = port
            backend.job['reverse_port'] = port
            return
    raise RuntimeError('手机副屏回调端口已满')


async def remove_display_rows(backend, ids):
    if not ids:
        return
    c = backend.c
    cmd = ('content', 'call', '--uri', bridge_authority(device_config(c)), '--method')
    prefix = 'Result: Bundle[{result='
    async with c.multiscreen_jobs.displays.lock:
        raw = await c.device.shell(*cmd, 'status')
        if not raw.startswith(prefix):
            raise RuntimeError('无法核对手机上的副屏列表')
        before = json.loads(raw[len(prefix):-2])['screens']
        other = [r for r in before if r.get('id') not in ids or
                 c.multiscreen_jobs.displays.owners(r.get('id')) not in (None, backend.job['id'])]
        if len(before) != len(other):
            await c.device.shell(*cmd, 'publish', '--arg', shlex.quote(json.dumps(other, ensure_ascii=False)))


class Backend:
    def __init__(self,c,job,guard):
        self.c=c;self.job=job;self.guard=guard;self.apps=acceptance_apps(device_config(c));self.screens=[];self.manifest=[];self.registry=[]
        self.folder=c.state_dir/'multiscreen'/job['id'];self.folder.mkdir(parents=True,exist_ok=True)
        self.events=[];self.model=None;self.entered=False;self.reverse_port=None
        self.job['_viewer_token']=secrets.token_urlsafe(32);self.job['_backend']=self
    async def adb(self,*args):
        self.guard();r=await self.c.device.adb('-s',self.c.device.serial,*args);self.guard();return r
    async def bridge(self,method,arg=None):
        a=['shell','content','call','--uri',bridge_authority(device_config(getattr(self, 'c', None))),'--method',method]
        if arg is not None:a+=['--arg',shlex.quote(json.dumps(arg,ensure_ascii=False))]
        a+=['2>&1']  # Android content may report a provider failure only on stderr.
        screen=next((s for s in self.screens if isinstance(arg,dict) and s.display==arg.get('display')),None)
        cue=None
        if method=='action' and screen:
            if getattr(screen,'assigned_package',None):
                await self.c.multiscreen_jobs.displays.check_primary(screen.assigned_package)
            target=arg.get('target') or {}; bounds=target.get('bounds')
            cue={'type':'action','action':arg.get('action'),'bounds':bounds,'state':'pending'}
            screen.broadcast(cue)
        try:
            raw=await self.adb(*a);prefix='Result: Bundle[{result='
            if not raw.startswith(prefix):raise RuntimeError(raw[:200])
            result=json.loads(raw[len(prefix):-2])
        except Exception:
            if cue:screen.broadcast({**cue,'state':'unknown'})
            raise
        if cue:screen.broadcast({**cue,'state':'dispatched' if result.get('dispatched') else 'not_dispatched'})
        return result
    async def plan(self):
        schema={'type':'object','properties':{'tasks':{'type':'array','items':{'type':'object','properties':{'app':{'type':'string','enum':['settings','calculator']},'goal':{'type':'string'}},'required':['app','goal'],'additionalProperties':False}},'blocker':{'type':'string'}},'required':['tasks','blocker'],'additionalProperties':False}
        atomic(self.folder/'schema.json',schema)
        prompt='你是纯JSON任务拆分器，禁止工具调用。仅支持设置中读取电池健康和计算器整数乘法；其它任务blocker说明不支持，不能外发或更改设置。将用户一句任务拆成1至2个app/goal子任务，保留乘法原始数字。用户任务：'+self.job['instruction']
        self.guard();log=(self.folder/'planner.log').open('wb')
        try:
            self.model=await asyncio.create_subprocess_exec('/opt/homebrew/bin/codex','exec','--ignore-user-config','--ephemeral','--skip-git-repo-check','-s','read-only','-c','features.shell_tool=false','-C',str(self.folder),'--output-schema',str(self.folder/'schema.json'),'-o',str(self.folder/'plan.json'),prompt,stdout=log,stderr=log,stdin=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(self.model.wait(),120)
            self.guard()
            if self.model.returncode:raise RuntimeError('planner failed; no phone actions')
            p=json.loads((self.folder/'plan.json').read_text())
            if p['blocker']:raise ValueError(p['blocker'])
            if not 1<=len(p['tasks'])<=2:raise ValueError('requires 1-2 tasks')
            for t in p['tasks']:
                if t['app'] not in self.apps:raise ValueError('unsupported app')
                if t['app']=='settings' and not ('电池' in t['goal'] and '健康' in t['goal']):raise ValueError('only battery-health reading is enabled')
                if t['app']=='calculator' and not re.search(r'(\d{1,5})\s*[×xX*乘]\s*(\d{1,5})',t['goal']):raise ValueError('only bounded integer multiplication is enabled')
            from collections import Counter
            pattern=r'(?<!\d)(\d{1,5})\s*(?:[×xX*]|乘以|乘)\s*(\d{1,5})(?!\d)'
            requested=Counter(tuple(map(int,x)) for x in re.findall(pattern,self.job['instruction']))
            planned=Counter(tuple(map(int,x)) for t in p['tasks'] if t['app']=='calculator' for x in re.findall(pattern,t['goal']))
            if requested!=planned:raise ValueError('规划未完整保留用户的乘法任务，未执行')
            if sum(t['app']=='settings' for t in p['tasks']) != int('电池' in self.job['instruction'] and '健康' in self.job['instruction']):raise ValueError('电池健康任务与原指令不一致')
            return p['tasks']
        finally:log.close()
    async def enter(self):
        d=self.c.device
        self.job['phase']='enter_background';self.c.multiscreen_jobs.save(self.job)
        if d.config.get('primary_display_bridge'):
            from .primary_display import ensure_bridge
            async with self.c.op:
                await ensure_bridge(d, self.guard)
            self.entered = True
            return
        async with self.c.op:
            self.guard()
            if not d.connected or not d.background_mode:
                raise PermissionError('副屏任务必须以execution_mode=background取得租约；不隐式切换主屏')
            cli=Path(d.config['backend_command'][1]).parents[3]/'mobilecli'/'index.js'
            if not cli.exists():raise RuntimeError('MobileCLI shutdown binary not resolved')
            panel=await d.sample_panel();self.guard()
            atomic(self.folder/'before-mode.json',{'panel':panel,'connected':d.connected,'background':True})
            p=await asyncio.create_subprocess_exec(d.config['backend_command'][0],str(cli),'daemon','stop',stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,env=adb_env(d.config,d.state))
            try:
                out,err=await asyncio.wait_for(p.communicate(),10);self.guard()
            finally:
                if not await stop_process(p):d.fault_transport('mobilecli_cleanup_stuck',p.pid)
            if p.returncode:raise RuntimeError('MobileCLI graceful stop failed')
        self.job['phase']='wait_accessibility';self.c.multiscreen_jobs.save(self.job)
        for _ in range(30):
            if (await self.bridge('status'))['connected']:break
            await asyncio.sleep(.2)
        else:raise RuntimeError('accessibility did not reconnect')
        self.entered=True
        self.job['phase']='accessibility_ready';self.c.multiscreen_jobs.save(self.job)
    async def capture_primary(self, packages):
        from .display_safety import foreground
        package = await foreground(self.c.device)
        if package in packages:
            raise PermissionError('主屏已打开作业中的应用；拒绝分配副屏')
        self.job['_primary_package'] = package

    async def check_main(self):
        from .display_safety import foreground
        expected = self.job.get('_primary_package')
        if expected is None:
            return
        try:
            if await foreground(self.c.device) == expected:
                return
        except (RuntimeError, ValueError, OSError):
            pass
        self.job['_primary_fence_failed'] = True
        raise PermissionError('主屏前台已变化或无法核对；整项副屏任务已停止')

    async def step(self,d,q,expect=None):
        while True:
            self.guard()
            st=await self.bridge('status');screen=next(x for x in st['screens'] if x['id']==d)
            if not screen['paused']:break
            await asyncio.sleep(.5)
        async with self.c.op:
            screen=next(s for s in self.screens if s.display==d)
            if screen.video.done():screen.video.result();raise RuntimeError('video transport stopped')
            await self.check_main()
            self.guard(1)
            tree=await self.bridge('tree',{'display':d})
            matches=[n for n in tree['nodes'] if any(q.get(k) is not None and n.get(k)==q[k] for k in ('view','text','description'))]
            if len(matches)!=1:raise RuntimeError('fresh target not unique')
            r=await self.bridge('action',{'display':d,**q})
            if not r.get('dispatched'):raise RuntimeError('action not accepted')
        for _ in range(12):
            await asyncio.sleep(.25);after=await self.bridge('tree',{'display':d})
            result_view = calculator_package(device_config(self.c)) + ':id/formula_or_result'
            calc_prefix = calculator_package(device_config(self.c)) + ':'
            if expect is None or any(str(n.get('text','')).replace(',','')==expect and (not q.get('view','').startswith(calc_prefix) or n.get('view')==result_view) for n in after['nodes']):break
        else:raise RuntimeError('readback mismatch')
        result_view = calculator_package(device_config(self.c)) + ':id/formula_or_result'
        self.events.append({'at':time.time(),'display':d,'action':q,'expected':expect,'tree_read':True,'verified_expectation':expect is not None,'observed_value':next((n.get('text') for n in after['nodes'] if n.get('view')==result_view),None)});atomic(self.folder/'events.json',self.events)
        return after
    async def work(self,s,t,launch_app=True):
        d=s.display;row=next(x for x in self.registry if x['id']==d)
        try:
            if launch_app:
                await self.check_main()
                await self.c.multiscreen_jobs.displays.check_primary(s.assigned_package)
                self.guard(1);launch=await self.adb('shell','am','start','--display',str(d),'-f','0x18000000','-n',self.apps[t['app']][1]);atomic(self.folder/f'launch-{d}.json',{'at':time.time(),'display':d,'output':launch});await asyncio.sleep(1)
                await self.check_main()
            if t['app']=='settings':
                steps=[({'action':'click','view':'com.android.settings:id/search_action_bar_title'},None),({'action':'text','view':'android:id/search_src_text','value':'电池'},'电池健康状况'),({'action':'click','text':'电池健康状况'},None)]
                expected=None
            else:
                a,b=map(int,re.search(r'(\d{1,5})\s*[×xX*乘]\s*(\d{1,5})',t['goal']).groups());expected=str(a*b)
                ids=['clr']+['digit_'+x for x in str(a)]+['op_mul']+['digit_'+x for x in str(b)]+['eq']
                calc_id = calculator_package(device_config(self.c)) + ':id/'
                steps=[({'action':'click','view':calc_id+i},expected if i=='eq' else None) for i in ids]
            for i,(q,expect) in enumerate(steps):
                row.update(step=f'{i+1}/{len(steps)}',status='运行中');await self.publish()
                task=self.guard();task['action']=f"副屏{d} / {row['app']} / {row['step']}";self.c.queue.save()
                after=await self.step(d,q,expect)
            result_view = calculator_package(device_config(self.c)) + ':id/formula_or_result'
            texts=[n['text'] for n in after['nodes'] if n.get('text') not in (None,'null') and (t['app']!='calculator' or n.get('view')==result_view)]
            if t['app']=='settings' and (not any('电池健康状况' in x for x in texts) or not any(re.fullmatch(r'(?:100|[0-9]{1,2})%',x) for x in texts)):
                raise RuntimeError('电池健康标题和百分比未读回')
            row.update(step=' / '.join(texts)[-160:],status='完成');await self.publish()
            return {'display':d,'app':t['app'],'texts':texts,'verified':True}
        except Exception as e:
            atomic(self.folder/f'failure-{d}.json',{'at':time.time(),'display':d,'error':str(e)[:250]})
            row.update(step=str(e)[:160],status='失败')
            with contextlib.suppress(Exception):await self.publish()
            raise
    async def run(self):
        tasks=await self.plan()
        by_package = {}
        for task in tasks:
            component = self.apps[task['app']][1]
            package = component.split('/')[0]
            if package in by_package:
                by_package[package]['goal'] += '\n' + task['goal']
            else:
                by_package[package] = {**task, '_duplicate':False}
        tasks = list(by_package.values())
        await self.enter()
        await self.capture_primary(by_package)
        await self.c.multiscreen_jobs.displays.reserve(self.job, by_package, self.guard)
        await bind_callback(self)
        for i,t in enumerate(tasks):
            s=Screen(self,str(i))
            s.assigned_package = self.apps[t['app']][1].split('/')[0]
            self.screens.append(s);await s.start()
            await self.check_main()
            await self.c.multiscreen_jobs.displays.claim(self.job,'legacy',s.display,s)
            row={'id':s.display,'app':self.apps[t['app']][0],'step':t['goal'],'status':'就绪',
                 'viewer':f"http://127.0.0.1:{self.reverse_port}/ms/{self.job['_viewer_token']}/frame/{s.display}",
                 'human_url':f"http://127.0.0.1:{self.reverse_port}/ms/{self.job['_viewer_token']}/human/{s.display}"}
            self.registry.append(row);await self.c.multiscreen_jobs.displays.adopt(self.job,s.display,row)
        self.job['screens']=self.manifest;await self.publish()
        async with asyncio.TaskGroup() as group:
            workers=[group.create_task(self.work(s,t)) for s,t in zip(self.screens,tasks)]
        results=[w.result() for w in workers]
        deadline=time.monotonic()+self.job.get('soak_seconds',0)
        while time.monotonic()<deadline:
            self.guard()
            await asyncio.sleep(min(20,max(0,deadline-time.monotonic())))
            for screen in self.screens:
                if screen.video.done():screen.video.result()
            for i,(screen,t) in enumerate(zip(self.screens,tasks)):
                if t['app']=='calculator':results[i]=await self.work(screen,t,launch_app=False)
            power=await self.adb('shell','dumpsys','power')
            wake=re.search(r'mWakefulness=(\w+)',power)
            self.events.append({'at':time.time(),'kind':'soak_sample','wakefulness':wake[1] if wake else 'unknown'})
            atomic(self.folder/'events.json',self.events)
        return results
    async def publish(self):
        """Merge-and-write the shared registry under the same coordinator lock
        the publish backend uses, so two writers can never interleave a read
        and a write. Foreign rows (other jobs, legacy, primary) are preserved.
        """
        job=self.job;mine={row['id']:row for row in self.c.multiscreen_jobs.displays.rows_for(job)}
        async with self.c.multiscreen_jobs.displays.lock:
            state=await self.bridge('status')
            if not isinstance(state.get('screens'),list):raise RuntimeError('共享桥接注册表返回异常结构，已放弃本次登记')
            preserved=[row for row in state['screens']
                       if row.get('id') not in mine and self.c.multiscreen_jobs.displays.owners(row.get('id'))!=job['id']]
            await self.bridge('publish',preserved+[mine[k] for k in sorted(mine)])
            job['screens']=[{k:v for k,v in row.items() if k not in ('viewer','human_url')}|{'display':row['id']} for row in mine.values()]
            self.c.multiscreen_jobs.save(job)
        return {'published':sorted(mine),'preserved_foreign_rows':[row.get('id') for row in preserved]}

    async def close(self):
        model_stopped=True
        if self.model:
            model_stopped=await stop_process(self.model)
            if not model_stopped:self.c.device.fault_transport('planner_cleanup_stuck',self.model.pid)
        ids = {s.display for s in self.screens if self.c.multiscreen_jobs.displays.owners(s.display) == self.job['id']}
        for s in self.screens:
            if s.display in ids:
                await self.c.multiscreen_jobs.displays.release(self.job,s.display)
            else:
                await s.close()
        # Remove only the mapping this job created, and only after confirming it
        # is still ours; a sibling job's reverse port is never touched.
        if self.reverse_port and self.job.get('reverse_port')==self.reverse_port:
            with contextlib.suppress(Exception):
                owned=await self.adb('reverse','--list')
                if f'tcp:{self.reverse_port}' in owned:
                    await self.adb('reverse','--remove',f'tcp:{self.reverse_port}')
        await remove_display_rows(self, ids)
        # Final state remains in background mode: never surprise the human by
        # reconnecting the foreground screen or silently restarting MobileCLI.
        remaining=None
        # Resource-only teardown verification, never reading an App screen or
        # issuing input after revocation. Do not destroy unowned displays.
        with contextlib.suppress(Exception):
            for _ in range(5):
                raw=await self.c.device.shell('dumpsys','display')
                remaining=[int(x) for x in re.findall(r'^  Display (\d+):',raw,re.M)]
                if not any(s.display in remaining for s in self.screens if s.display):break
                await asyncio.sleep(.2)
        return {'closed_owned_transports':model_stopped and all(getattr(s,'closed_processes',False) for s in self.screens),'resources':self.manifest,'remaining_displays':remaining,'display_absence_readback':remaining is not None and not any(s.display in remaining for s in self.screens if s.display),'background_mode':self.entered}

async def view(request):
    from aiohttp import web
    c=request.app['console'];key=request.match_info['key'];display=int(request.match_info['display'])
    job=next((j for j in c.multiscreen_jobs.jobs.values() if secrets.compare_digest(j.get('_viewer_token',''),key)),None)
    if not job:raise web.HTTPForbidden()
    try:
        c.multiscreen_jobs.guard(job);b=job['_backend'];s=next(s for s in b.screens if s.display==display)
        if request.match_info['operation']=='frame' and request.method=='GET':
            path=s.framepath
            b.guard()
            if not path.exists():raise ValueError('画面尚未就绪')
            return web.Response(body=path.read_bytes(),content_type='image/png',headers={'Cache-Control':'no-store','X-Frame-Time':str(path.stat().st_mtime)})
        if request.match_info['operation']!='human' or request.method!='POST':raise ValueError('unsupported operation')
        data=await request.json()
        async with c.op:
            b.guard();status=await b.bridge('status');row=next(x for x in status['screens'] if x['id']==display)
            if not row['paused']:raise PermissionError('先接管此副屏')
            if data.get('op')!='tap':raise ValueError('此版本人工通道只支持点击')
            s=getattr(s,'transport',s)
            x,y=data['x'],data['y'];w,h=s.size
            if type(x) is not int or type(y) is not int or not (0<=x<w and 0<=y<h):raise ValueError('invalid coordinates')
            for action in (0,1):
                b.guard();s.cw.write(struct.pack('>BBQiiHHHII',2,action,(1<<64)-2,x,y,w,h,0 if action else 65535,0,0));await asyncio.wait_for(s.cw.drain(),3)
        return web.json_response({'dispatched':True,'verify_required':True})
    except Exception as exc:return web.json_response({'error':str(exc)[:200]},status=409)
