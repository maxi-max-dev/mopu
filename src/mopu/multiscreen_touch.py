"""Display-bound scrcpy input. No device-global input or automatic replay."""
import asyncio
import struct
import time

async def dispatch(manager, job, screen, action, points=()):
    if type(screen.display)is not int or screen.display<=0:raise ValueError('main display forbidden')
    if action not in ('home','back','tap','swipe'):raise ValueError('unsupported input')
    if len(points)!={'tap':2,'swipe':4,'home':0,'back':0}[action]:raise ValueError('invalid point count')
    def local_check():
        manager.guard(job)
        if screen.display in job.get('_held',set()) or (job.get('_hold_all') and screen.display not in job.get('_returned',set())):
            raise PermissionError('display held by human; input stopped')
    async def check():
        local_check()
        inv=await manager.inventory(job)
        row=next((r for r in inv['screens'] if r['display']==screen.display),None)
        if not row or row['paused']:raise PermissionError('display held by human; input stopped')
    async def write(packet):
        local_check()
        screen.cw.write(packet)
        await asyncio.wait_for(screen.cw.drain(),3)
    await check()
    if action in ('home','back'):
        code={'home':3,'back':4}[action]
        for phase in (0,1):await write(struct.pack('>BBIII',0,phase,code,0,0))
    else:
        w,h=screen.size
        if any(type(v)is not int or not 0<=v<(w if i%2==0 else h) for i,v in enumerate(points)):
            raise ValueError('coordinates outside current display')
        x,y=points[:2]
        cue={'type':'action','action':action,'bounds':[x-8,y-8,x+8,y+8],'state':'pending'}
        screen.broadcast(cue)
        async def touch(phase,x,y):
            await write(struct.pack('>BBQiiHHHII',2,phase,(1<<64)-2,x,y,w,h,0 if phase==1 else 65535,0,0))
        await touch(0,x,y)
        if action=='swipe':
            ex,ey=points[2:]
            for i in range(1,9):
                await asyncio.sleep(.035)
                await touch(2,round(x+(ex-x)*i/8),round(y+(ey-y)*i/8))
            x,y=ex,ey
        await touch(1,x,y)
        screen.broadcast({**cue,'state':'dispatched'})
    await check()
    return {'dispatched':True,'verify_required':True}
