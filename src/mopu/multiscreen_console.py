"""Authenticated human-only multiscreen viewing and handback, under the parent lease."""
from .local_transport import adb_env
from .transport_guard import stop_process
import asyncio
import contextlib
import time
import secrets
import struct
from aiohttp import web

async def console_view(request):
    c=request.app['console'];m=c.multiscreen_jobs
    job=m.jobs.get(request.match_info['job'])
    try:
        if not job:raise PermissionError('作业不存在')
        m.guard(job);b=job['_backend'];op=request.match_info['operation'];display=int(request.match_info['display'])
        if job.get('scope')=='display' and display==0 and op not in ('list','hold_all'):
            raise PermissionError('发布任务仅控制自己的副屏')
        if op=='list' and request.method=='GET':return web.json_response(await m.inventory(job))
        # Console-only, explicit human remote operation of display 0. Never exposed
        # by phone_multiscreen, and never changes the parent lease or task grant.
        if op=='primary_enable' and display==0 and request.method=='POST':
            data=await request.json()
            if type(data.get('enabled')) is not bool:raise ValueError('需要明确开关')
            job['_primary_control']=data['enabled']
            job.pop('_primary_frame',None);job.pop('_primary_frames',None)
            return web.json_response({'enabled':job['_primary_control']})
        if op=='primary_input' and display==0 and request.method=='POST':
            async with c.op:
                m.guard(job)
                if not job.get('_primary_control'):raise PermissionError('先开启主屏操作')
                data=await request.json();kind=data.get('kind')
                if kind in ('wake','home','back'):
                    command=['input','-d','0','keyevent',{'wake':'KEYCODE_WAKEUP','home':'KEYCODE_HOME','back':'KEYCODE_BACK'}[kind]]
                elif kind in ('tap','swipe'):
                    frame=job.get('_primary_frames',{}).get(data.get('frame')) or job.get('_primary_frame')
                    if not frame or data.get('frame')!=frame['id'] or time.monotonic()-frame['at']>5:raise ValueError('主屏画面已过期，请观察新画面')
                    values=[data.get(k) for k in (('x','y') if kind=='tap' else ('x','y','end_x','end_y'))]
                    if any(type(v)is not int or not 0<=v<(frame['width'] if i%2==0 else frame['height']) for i,v in enumerate(values)):raise ValueError('无效主屏坐标')
                    command=['input','-d','0',kind,*map(str,values),*(['350'] if kind=='swipe' else [])]
                else:raise ValueError('不支持此主屏操作')
                # Consume before dispatch; failures/unknown outcomes cannot replay.
                job.pop('_primary_frame',None);job.pop('_primary_frames',None)
                await b.adb('shell',*command)
                m.guard(job)
                if kind=='wake':
                    # Explicit human wake also restores physical panel power.
                    # WAKEUP alone leaves a scrcpy-powered-off panel black.
                    screen=next((s for s in b.screens if getattr(s,'cw',None) and not s.video.done()),None)
                    if screen is None:raise RuntimeError('主屏唤醒已派发，但面板通道不可用；请核对手机')
                    screen.cw.write(bytes([10,1]));await asyncio.wait_for(screen.cw.drain(),3);m.guard(job)
                return web.json_response({'dispatched':True,'verify_required':True})

        if op in ('takeover','return') and request.method=='POST':
            return web.json_response(await m.hold(job,display,op=='takeover'))
        if op=='stream' and request.method=='GET':
            s=next((s for s in b.screens if s.display==display),None)
            s=getattr(s,'transport',s)
            if not s or not s.video or s.video.done() or not getattr(s,'size',None):raise ValueError('副屏视频不可用')
            ws=web.WebSocketResponse(heartbeat=15,compress=False,max_msg_size=1024)
            await ws.prepare(request)
            q=asyncio.Queue(maxsize=32);s.viewers.add(q)
            receiver=None
            try:
                async def receive():
                    async for _ in ws:pass
                receiver=asyncio.create_task(receive())
                await ws.send_json({'type':'size','width':s.size[0],'height':s.size[1]})
                if s.config_packet:await ws.send_bytes(s.config_packet)
                s.cw.write(bytes([17]));await asyncio.wait_for(s.cw.drain(),3)
                while not ws.closed and not receiver.done():
                    m.guard(job)
                    if s.video.done():break
                    try:msg=await asyncio.wait_for(q.get(),1)
                    except asyncio.TimeoutError:continue
                    if msg is None:break
                    await asyncio.wait_for(ws.send_bytes(msg) if isinstance(msg,bytes) else ws.send_json(msg),1)
            except (ConnectionError, asyncio.TimeoutError, PermissionError):pass
            finally:
                s.viewers.discard(q);await ws.close()
                if receiver:
                    receiver.cancel();await asyncio.gather(receiver,return_exceptions=True)
            return ws
        if op=='frame' and request.method=='GET':
            if display==0:
                # Read the default physical display without waking it or starting a foreground stream.
                proc=None
                try:
                    m.guard(job)
                    proc=await asyncio.create_subprocess_exec(c.device.config['adb'],'-s',c.device.serial,'exec-out','screencap','-p',stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,env=adb_env(c.device.config,c.device.state))
                    data,error=await asyncio.wait_for(proc.communicate(),5);m.guard(job)
                    if proc.returncode or not data.startswith(b'\x89PNG'):raise RuntimeError('主屏画面不可用；不会唤醒或解锁')
                    stamp=time.time()
                    width,height=struct.unpack('>II',data[16:24]);frame={'id':secrets.token_hex(12),'at':time.monotonic(),'width':width,'height':height};job['_primary_frame']=frame
                    frames=job.setdefault('_primary_frames',{});frames[frame['id']]=frame
                    job['_primary_frames']={key:value for key,value in list(frames.items())[-12:] if time.monotonic()-value['at']<=5}
                finally:
                    if proc and not await stop_process(proc):
                        c.device.fault_transport('primary_frame_cleanup_stuck',proc.pid)
            else:
                s=next((s for s in b.screens if s.display==display),None)
                if not s or not s.framepath.exists():raise ValueError('画面未就绪')
                data=s.framepath.read_bytes();stamp=s.framepath.stat().st_mtime
            return web.Response(body=data,content_type='image/png',headers={'Cache-Control':'no-store','X-Frame-Time':str(stamp),**({'X-Primary-Frame':job['_primary_frame']['id']} if display==0 else {})})
        if op=='tap' and request.method=='POST':
            async with c.op:
                m.guard(job);inventory=await m.inventory(job)
                row=next((r for r in inventory['screens'] if r['display']==display),None)
                if not row or not row['paused']:raise PermissionError('先接管此副屏')
                s=next(s for s in b.screens if s.display==display)
                s=getattr(s,'transport',s);data=await request.json();x,y=data['x'],data['y'];w,h=s.size
                if type(x)is not int or type(y)is not int or not (0<=x<w and 0<=y<h):raise ValueError('无效坐标')
                if row['phone_paused']:raise PermissionError('手机端接管仍有效，请先在手机交还')
                tree=await b.bridge('tree',{'display':display})
                candidates=[]
                for n in tree['nodes']:
                    bounds=n.get('bounds',[])
                    if len(bounds)!=4 or not n.get('visible') or not n.get('enabled') or n.get('password'):continue
                    l,t,r,bottom=bounds
                    if l<=x<r and t<=y<bottom:candidates.append(((r-l)*(bottom-t),n))
                if not candidates:raise ValueError('点击处没有可核验节点；未发送触摸')
                node=min(candidates,key=lambda item:item[0])[1]
                target={k:v for k,v in node.items() if k!='node'}
                ack=await b.bridge('action',{'display':display,'target':target,'action':'click','value':''})
                if not ack.get('dispatched'):raise RuntimeError('点击未确认，请观察后再操作')
                job['_human_epoch']=job.get('_human_epoch',0)+1
            return web.json_response({'dispatched':True,'verify_required':True})
        raise ValueError('不支持此操作')
    except (ValueError,KeyError,PermissionError,RuntimeError,StopIteration) as exc:
        return web.json_response({'error':str(exc)},status=409)
