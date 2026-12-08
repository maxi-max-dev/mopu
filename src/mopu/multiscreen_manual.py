"""Lease-scoped manual agent control on task-assigned displays; never starts a model."""
import asyncio
import re
import base64, struct, time
from .multiscreen_agent import Backend as Base
from .multiscreen_backend import Screen, bind_callback
from .public_config import daily_scheduler_path, device_config, recruitment_platforms

class Backend(Base):
    async def run(self):
        components=self.job['components']
        catalog=await self.adb('shell','cmd','package','query-activities','--brief','-a','android.intent.action.MAIN','-c','android.intent.category.LAUNCHER')
        installed=set(re.findall(r'^\s*([\w.$]+/[\w.$]+)\s*$',catalog,re.M))
        if any(c not in installed for c in components):
            raise ValueError('component not in device launcher catalog')
        home=await self.adb('shell','cmd','package','resolve-activity','--brief','-a','android.intent.action.MAIN','-c','android.intent.category.HOME')
        self.job['_launcher_packages']={line.strip().split('/')[0] for line in home.splitlines() if '/' in line and re.match(r'^[\w.]+/',line.strip())}
        secondary=await self.adb('shell','cmd','package','query-activities','--brief','-a','android.intent.action.MAIN','-c','android.intent.category.SECONDARY_HOME')
        self.job['_secondary_home']=re.findall(r'^\s*([\w.$]+/[\w.$]+)\s*$',secondary,re.M)
        self.job['_launcher_packages'].update(c.split('/')[0] for c in self.job['_secondary_home'])
        allapps=await self.adb('shell','cmd','package','query-activities','--brief','-a','android.intent.action.ALL_APPS')
        self.job['_all_apps']=re.findall(r'^\s*([\w.$]+/[\w.$]+)\s*$',allapps,re.M)
        self.job['_launcher_packages'].update(c.split('/')[0] for c in self.job['_all_apps'])
        packages = [component.split('/')[0] for component in components]
        await self.enter()
        await self.capture_primary(packages)
        await self.c.multiscreen_jobs.displays.reserve(self.job, packages, self.guard)
        await bind_callback(self)
        for i,component in enumerate(components):
            screen=Screen(self,str(i))
            screen.assigned_package = component.split('/')[0]
            self.screens.append(screen);await screen.start()
            await self.check_main()
            self.registry.append({'id':screen.display,'app':component,'step':'等待当前助手','status':'就绪',
                'viewer':f"http://127.0.0.1:{self.reverse_port}/ms/{self.job['_viewer_token']}/frame/{screen.display}",
                'human_url':f"http://127.0.0.1:{self.reverse_port}/ms/{self.job['_viewer_token']}/human/{screen.display}"})
            await self.c.multiscreen_jobs.displays.claim(self.job,'legacy',screen.display,screen)
            await self.c.multiscreen_jobs.displays.adopt(self.job,screen.display,self.registry[-1])
        await self.publish()
        for screen,component in zip(self.screens,components):
            async with self.c.op:
                await self.check_main()
                await self.c.multiscreen_jobs.displays.check_primary(component.split('/')[0])
                self.guard(1)
                await self.adb('shell','am','start','--display',str(screen.display),'-f','0x18000000','-n',component)
                await self.check_main()
        while True:
            self.guard()
            for screen in self.screens:
                if screen.video.done():screen.video.result()
            await asyncio.sleep(.5)

# These exact control classes are permitted only in this scoped mode. Unknown
# controls which could initiate contact remain blocked rather than guessed.
OUTGOING=re.compile(r'立即沟通|继续沟通|聊一聊|打招呼|立即投递|立即申请|一键投递|投递简历|申请职位|发送|投递|申请', re.I)
SEND_EXACT={'立即沟通','打招呼','立即投递','一键投递','投递简历','申请职位','立即申请',
            '投简历','我要投递','立即申请职位'}
FORBIDDEN=re.compile(r'支付|付款|购买|充值|会员|删除|拨打|电话|微信|交换|分享|举报|拉黑|接受|同意|协议|授权|登录|注册|发布|评论|回复', re.I)
CAPTCHA=re.compile(r'验证码|安全验证|滑块验证|身份验证|操作频繁|账号异常|风险验证')
SEARCH_CONTROLS = {'search_tip_vf', 'ly_menu', 'img_icon', 'tv_search_hint', 'fl_search_input_container',
    'constraintLayout_search_input', 'ivSearch', 'et_search', 'iv_clear', 'll_search',
    'keywordEditText', 'clearIcon', 'keywordTextViewTop', 'search_button', 'tv_search'}

async def control(manager, job, payload, task):
    """Only accessed after manager.guard and only for manual jobs."""
    c=manager.c;q=c.queue;b=job['_backend'];display=payload.get('display')
    screen=next((s for s in b.screens if s.display==display),None)
    if not screen:raise ValueError('display is not owned')
    op=payload.get('operation')
    daily = task.get('run_options', {}).get('defer_unconfirmed', False)
    package = next(component.split('/')[0] for item, component in zip(b.screens, job['components']) if item is screen)
    async with c.op:
        manager.guard(job)
        if op == 'step':
            if job.get('_primary_package'):
                await b.check_main()
            await manager.displays.check_primary(package)
        inv=await manager.inventory(job)
        row=next((r for r in inv['screens'] if r['display']==display),None)
        if not row or row['paused']:raise PermissionError('display held by human; re-observe after handback')
        tree=await b.bridge('tree',{'display':display})
        if not isinstance(tree.get('nodes'),list) or not tree.get('snapshot'):raise RuntimeError('missing accessible snapshot')
        text=' '.join(str(n.get(k,'')) for n in tree['nodes'] if n.get('visible') for k in ('text','description'))
        if CAPTCHA.search(text):
            job.setdefault('_held',set()).add(display);job['_human_epoch']=job.get('_human_epoch',0)+1
            return {'blocked':'captcha_or_risk','display':display,'tree':tree}
        if op in ('observe','screenshot'):
            manager.guard(job,1,mutates=False)
            obs=c.observations.record(task['id'],q.generation,'mobile_list_elements_on_screen')
            c.observations.records[obs['id']]['display']=display
            c.observations.records[obs['id']]['snapshot']=tree['snapshot']
            c.observations.records[obs['id']]['phone_epoch']=tree.get('control_epoch',0)
            c.observations.records[obs['id']]['nodes']=tree['nodes']
            c.observations.records[obs['id']]['display_epoch']=job.get('_display_epochs',{}).get(display,0)
            image={}
            if op=='screenshot':
                if screen.video.done():raise ValueError('live video frame unavailable')
                # A static UI may stop producing frames before a throttled PNG
                # decoder emits its final frame. Request a new video keyframe;
                # this refreshes capture only, with no Android input.
                before=screen.framepath.stat().st_mtime_ns if screen.framepath.exists() else 0
                manager.guard(job)
                screen.cw.write(bytes([17]));await asyncio.wait_for(screen.cw.drain(),3)
                for attempt in range(100):
                    manager.guard(job)
                    if screen.video.done():raise ValueError('live video stopped')
                    if screen.framepath.exists() and screen.framepath.stat().st_mtime_ns>before:break
                    if attempt==39:
                        screen.cw.write(bytes([17]));await asyncio.wait_for(screen.cw.drain(),3)
                    await asyncio.sleep(.05)
                else:raise ValueError('fresh screenshot frame unavailable')
                data=screen.framepath.read_bytes()
                if not data.startswith(b'\x89PNG'):raise ValueError('invalid frame')
                width,height=struct.unpack('>II',data[16:24])
                c.observations.records[obs['id']]['visual_at']=time.monotonic()
                c.observations.records[obs['id']]['visual_size']=[width,height]
                image={'image_base64':base64.b64encode(data).decode(),'mime_type':'image/png','width':width,'height':height,'frame_age_seconds':round(max(0,time.time()-screen.framepath.stat().st_mtime),2)}
            platforms = recruitment_platforms(device_config(c))
            index = next(i for i,s in enumerate(b.screens) if s.display==display)
            return {'display':display,'tree':tree,'observation':obs,**image,'size':getattr(screen,'size',None),'launcher_info':{'home':job.get('_secondary_home',[]),'apps':job.get('_all_apps',[])},'send_contract':{'platform':platforms[index]['platform'],'required_candidate_fields':['platform','delivery_key','company','role','disqualifiers_reviewed'],'evidence_required':'job/card observation and observed company facts; shared index gate applies'}}
        if op!='step':raise ValueError('unsupported manual operation')
        if task.get('pending_delivery') and (not daily or task.get('pending_display') in (None, display)
                                              or payload.get('input_kind') != 'navigation'):
            raise PermissionError('pending delivery: observe and confirm first')
        obs=c.observations.records.get(payload.get('observation_id'))
        c.observations.receipt(task['id'],q.generation,[{'criterion':'source','observed':'screen','observation_id':payload.get('observation_id'),'passed':False}],[])
        if not obs or obs.get('phone_epoch',0)!=tree.get('control_epoch',0) or obs.get('display')!=display or obs.get('display_epoch')!=job.get('_display_epochs',{}).get(display,0):
            raise ValueError('display or snapshot changed; observe again')
        action=payload.get('step_action');node=payload.get('node');value=payload.get('value','')
        if action not in ('click','text','ime_enter','scroll_forward','scroll_backward','tap','swipe','home','back','apps','open_app'):raise ValueError('unsupported action')
        if action in ('tap','swipe','home','back','apps','open_app'):
            text_swipe = daily and action == 'swipe' and any(
                n.get('package') == package and n.get('visible') for n in tree['nodes'])
            if action in ('tap','swipe') and not text_swipe and (not obs.get('visual_at') or time.monotonic()-obs['visual_at']>30 or list(screen.size)!=obs.get('visual_size')):
                raise ValueError('fresh screenshot observation required (30 seconds)')
            if action in ('home','back','swipe','apps','open_app'):
                if payload.get('input_kind')!='navigation' or payload.get('delivery_key'):raise ValueError('navigation only')
                if action=='swipe' and obs['snapshot']!=tree['snapshot']:raise ValueError('screen changed; screenshot again')
                from .multiscreen_touch import dispatch
                points=[payload.get(k) for k in ('x','y','end_x','end_y')] if action=='swipe' else []
                manager.guard(job,1,display=display)
                if action == 'open_app':
                    component = next(c for c in job['components'] if c.split('/')[0] == package)
                    await b.adb('shell','am','start','--display',str(display),'-f','0x18000000','-n',component)
                    ack={'dispatched':True,'verify_required':True}
                elif action in ('home','apps'):
                    homes=job.get('_secondary_home' if action=='home' else '_all_apps',[])
                    if len(homes)!=1:raise ValueError('secondary launcher unavailable or ambiguous: '+str(homes))
                    await b.adb('shell','am','start','--display',str(display),'-f','0x18000000','-n',homes[0])
                    ack={'dispatched':True,'verify_required':True}
                else:ack=await dispatch(manager,job,screen,action,points)
                await asyncio.sleep(.6)
                after=await b.bridge('tree',{'display':display})
                return {'display':display,'tree':after,**ack,'next_action':'observe or screenshot before next input'}
        original=next((n for n in obs.get('nodes',[]) if n.get('node')==node),None)
        fingerprint=lambda n:{k:n.get(k) for k in ('package','class','view','text','description','bounds','clickable','editable','scrollable','password')}
        matches=[n for n in tree['nodes'] if original and fingerprint(n)==fingerprint(original)]
        if len(matches)!=1:raise ValueError('target changed or ambiguous; observe again')
        selected=matches[0]
        if not selected or not selected.get('visible') or not selected.get('enabled') or selected.get('password') or selected.get('package') not in ({package}|set(job.get('_launcher_packages',[]))):
            raise ValueError('invalid or cross-app target')
        platforms = recruitment_platforms(device_config(c))
        by_package = {item['package']: item for item in platforms}
        if selected.get('package') in job.get('_launcher_packages',()) and action in ('tap','click'):
            allowed={package, by_package.get(package, {}).get('launcher_label', package)}
            if not any(selected.get(k) in allowed for k in ('text','description')):
                raise PermissionError('请用 open_app 打开本屏分配的应用')
        label=' '.join(str(selected.get(k,'')) for k in ('text','description','view'))
        # This exact app-owned TextView is public JD prose, not a publish/send
        # control. Its trailing expansion span must not classify the JD's words
        # (e.g. 发布, 微信) as the action being requested.
        jd_expand=(action in ('click','tap') and payload.get('input_kind')=='navigation'
            and not payload.get('delivery_key')
            and package in by_package
            and selected.get('view')==f'{package}:id/tv_description'
            and selected.get('class')=='android.widget.TextView'
            and str(selected.get('text','')).rstrip().endswith('查看更多'))
        if jd_expand:label='查看更多'
        if FORBIDDEN.search(label):raise PermissionError('target outside permitted scope')
        kind=payload.get('input_kind');key=payload.get('delivery_key')
        if kind not in ('navigation','send') or (kind=='send')!=bool(key):raise ValueError('send requires stable key')
        view = str(selected.get('view') or '').split('/')[-1]
        search_control = daily and selected.get('package') == package and view in SEARCH_CONTROLS
        old_contact = False
        if daily and package in by_package and selected.get('text') == '继续沟通' and payload.get('reconcile_key'):
            _, prior = q.delivery_attempt(task['agent'], payload['reconcile_key'])
            old_contact = bool(prior and prior['outcome'] == 'uncertain'
                               and (prior.get('deferred_at') or prior.get('skip_receipt')))
        if kind=='navigation' and not (search_control or old_contact) and (OUTGOING.search(label) or (action in ('click','tap') and not any(selected.get(k) not in (None,'null','') for k in ('text','description')))):raise PermissionError('unlabelled or outgoing target cannot be navigation')
        if kind=='send' and (action not in ('click','tap') or selected.get('text','').strip() not in SEND_EXACT):
            raise PermissionError('only recognized greeting/application controls can send')
        if action in ('text','ime_enter'):
            known_search=view in {'keywordEditText','et_search'} or bool(re.search(r'搜索|search',label,re.I))
            if not selected.get('editable') or not known_search or re.search(r'聊天|消息|回复|沟通|message|chat',label,re.I) or len(value)>100: raise ValueError('only a clearly identified search field is allowed')
        if action.startswith('scroll_') and not selected.get('scrollable'):raise ValueError('target is not scrollable')
        if action=='tap':
            x,y=payload.get('x'),payload.get('y');bounds=selected.get('bounds',[])
            if len(bounds)!=4 or type(x)is not int or type(y)is not int or not(bounds[0]<=x<bounds[2] and bounds[1]<=y<bounds[3]):raise ValueError('tap must be inside fresh target bounds')
        if kind=='send':
            # The caller must reserve through the shared gate before dispatch.
            candidate=payload.get('candidate')
            if not isinstance(candidate,dict) or candidate.get('delivery_key')!=key:raise ValueError('candidate and key required')
            expected=by_package.get(package, {}).get('platform')
            if expected is None:
                raise PermissionError('普通副屏仅支持导航，发布须进入已批准的发布任务')
            if candidate.get('platform','')!=expected: raise ValueError(f'candidate.platform must be {expected!r} for display {display}; action_dispatched=false')
            visible=' '.join(str(n.get(k,'')) for n in tree['nodes'] if n.get('visible') for k in ('text','description'))
            if daily and not all(str(candidate.get(k, '')).strip() in visible for k in ('company', 'role')):
                card = c.observations.records.get(candidate.get('job_card_observation_id'), {})
                if (card.get('display') != display or card.get('task_id') != task['id']
                        or card.get('generation') != q.generation
                        or time.monotonic()-card.get('monotonic', 0) > 120):
                    raise ValueError('fresh candidate card evidence from this display required')
                visible = ' '.join(str(n.get(k,'')) for n in card.get('nodes',[])
                                   if n.get('visible') and n.get('package') == package for k in ('text','description'))
                if candidate.get('job_observation_id') != payload.get('observation_id'):
                    raise ValueError('fresh reviewed detail observation required')
            if any(not str(candidate.get(k,'')).strip() or str(candidate[k]).strip() not in visible for k in ('company','role')):
                raise ValueError('company and role must both appear on the owned display')
            import sys
            path=daily_scheduler_path(device_config(c))
            if path not in sys.path:sys.path.insert(0,path)
            from application_index import DEFAULT_INDEX, load_index, reserve
            from pre_send_gate import validate_candidate
            errors=validate_candidate(candidate,load_index(DEFAULT_INDEX))
            if errors:raise PermissionError('index gate: '+str(errors))
            batch_id = candidate.get('batch_id') if daily else 'overnight-20261106'
            if daily and (not isinstance(batch_id, str) or not batch_id.startswith('jobsearch-auto-')):
                raise ValueError('daily runner batch identifier required')
            reservation=reserve(DEFAULT_INDEX,candidate,batch_id)
            if not reservation.get('reserved'):raise PermissionError('duplicate or reservation rejected')
            try:
                q.begin_delivery(task,key,display)
            except Exception:
                resolve_index(key,'not_sent','not-dispatched')
                raise
        manager.guard(job,1,display=display)
        target={k:v for k,v in selected.items() if k!='node'}
        if action=='tap':
            from .multiscreen_touch import dispatch
            ack=await dispatch(manager,job,screen,'tap',[payload['x'],payload['y']])
        else:
            ack=await b.bridge('action',{'display':display,'target':target,'action':action,'value':value})
        if not ack.get('dispatched'):raise RuntimeError('uncertain action, do not replay')
        await asyncio.sleep(.5)
        after=await b.bridge('tree',{'display':display})
        manager.guard(job)
        result=c.observations.record(task['id'],q.generation,'mobile_list_elements_on_screen')
        c.observations.records[result['id']]['display']=display
        c.observations.records[result['id']]['snapshot']=after.get('snapshot')
        c.observations.records[result['id']]['phone_epoch']=after.get('control_epoch',0)
        c.observations.records[result['id']]['nodes']=after.get('nodes',[])
        c.observations.records[result['id']]['display_epoch']=job.get('_display_epochs',{}).get(display,0)
        return {'display':display,'tree':after,'observation':result,'dispatched':True}

def resolve_index(key,outcome,evidence):
    import sys
    path=daily_scheduler_path()
    if path not in sys.path:sys.path.insert(0,path)
    from application_index import DEFAULT_INDEX, resolve, load_index
    rows=[r for r in load_index(DEFAULT_INDEX)['records'] if r.get('delivery_key')==key and r.get('source',{}).get('name')=='live_reservation']
    if len(rows)!=1: raise ValueError('index reservation missing or ambiguous')
    if rows[0].get('status')==outcome: return {'resolved':True,'duplicate':True}
    if rows[0].get('status')!='pending': raise ValueError('index reservation outcome conflicts')
    return resolve(DEFAULT_INDEX,key,outcome,evidence_ref=evidence,note='broker fresh same-display confirmation')
