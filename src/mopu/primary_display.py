"""Display-0 implementation of the whole-phone client's Android UI tools."""
import asyncio
import base64
import hashlib
import json
import re
import shlex
import time
from pathlib import Path
from urllib.parse import urlsplit

from .feedback import describe
from .public_config import DEFAULT_BRIDGE_AUTHORITY, bridge_authority, bridge_package

PROVIDER = DEFAULT_BRIDGE_AUTHORITY
READS = {'mobile_list_elements_on_screen', 'mobile_take_screenshot', 'mobile_get_foreground_app',
         'mobile_get_screen_size', 'mobile_get_orientation'}


async def bridge(device, method, payload=None, *, before_dispatch=None):
    args = ['content', 'call', '--uri', bridge_authority(getattr(device, 'config', None)), '--method', method]
    if payload is not None:
        args.extend(['--arg', shlex.quote(json.dumps(payload, ensure_ascii=False))])
    result = (await device.shell(*args) if before_dispatch is None else
              await device.adb('-s', device.serial, 'shell', *args, before_dispatch=before_dispatch))
    prefix = 'Result: Bundle[{result='
    if not result.startswith(prefix):
        raise RuntimeError('主屏无障碍服务无法完成操作，请核对手机连接与无障碍状态')
    record = json.loads(result[len(prefix):-2])
    if record.get('display') != 0:
        raise RuntimeError('主屏回读缺少显示 0 的标识')
    return record


async def ensure_bridge(device, guard):
    if getattr(device, '_primary_bridge_ready', False):
        return
    guard()
    package = await device.shell('dumpsys','package', bridge_package(device.config))
    version = re.search(r'\bversionCode=(\d+)', package)
    if not version or int(version[1]) < 8:
        apk = Path(device.config['primary_display_bridge'])
        if hashlib.sha256(apk.read_bytes()).hexdigest() != device.config['primary_display_sha256']:
            raise RuntimeError('主屏组件与本机部署记录不一致')
        guard()
        installed = await device.adb('-s',device.serial,'install','-r',str(apk),timeout=45)
        if 'Success' not in installed:
            raise RuntimeError('主屏组件更新未成功')
    for attempt in range(12):
        guard()
        try:
            await bridge(device, 'primary_info')
            device._primary_bridge_ready = True
            return
        except RuntimeError:
            if attempt == 11: raise
            await asyncio.sleep(.35)


def element_lines(nodes):
    lines = ['Display 0 · primary']
    for n in nodes:
        if not n.get('visible'): continue
        left, top, right, bottom = n['bounds']
        if right <= left or bottom <= top: continue
        fields = [str(n.get('class') or 'View').rsplit('.',1)[-1]]
        for key, attr in (('text','text'),('description','label'),('view','id')):
            val = n.get(key)
            if val and val != 'null':
                fields.append(attr+'='+json.dumps(val,ensure_ascii=False))
        fields.extend([f'at={left},{top}', f'size={right-left}x{bottom-top}'])
        if not n.get('enabled'): fields.append('disabled')
        lines.append(' '.join(fields))
    if len(lines) == 1: raise RuntimeError('主屏未返回可见元素')
    return '\n'.join(lines)


def physical_id(listing):
    ids = {match[1] for line in listing.splitlines()
           if 'mBaseDisplayInfo=' in line and re.search(r'\bdisplayId 0\b',line)
           for match in re.finditer(r'\buniqueId[ =]+"local:(\d+)"',line)}
    if len(ids) != 1: raise RuntimeError('无法核实显示 0 对应的物理显示器')
    return ids.pop()


async def primary_screenshot(device):
    ident = physical_id(await device.shell('dumpsys display | grep mBaseDisplayInfo='))
    encoded = await device.shell(f'screencap -d {ident} -p | base64')
    data = base64.b64decode(''.join(encoded.split()), validate=True)
    if not data.startswith(b'\x89PNG\r\n\x1a\n'): raise RuntimeError('主屏截图无效')
    return {'type':'image','mimeType':'image/png','data':base64.b64encode(data).decode()}


async def run(device, name, args, generation, guard, actor):
    guard = guard or (lambda: None)
    await ensure_bridge(device, guard)
    guard()
    if name in READS:
        if name == 'mobile_take_screenshot':
            part = await primary_screenshot(device)
        elif name == 'mobile_list_elements_on_screen':
            tree = await bridge(device, 'primary_tree')
            part = {'type':'text','text':element_lines(tree['nodes'])}
        else:
            info = await bridge(device, 'primary_info')
            if name == 'mobile_get_foreground_app':
                if not info.get('package'): raise RuntimeError('主屏前台应用暂不可读')
                value = 'Foreground app: '+ info['package']
            elif name == 'mobile_get_screen_size':
                value = f"Screen size is {info['width']}x{info['height']} pixels"
            else:
                value = 'Current device orientation is ' + ('landscape' if info['width'] > info['height'] else 'portrait')
            part = {'type':'text','text':value}
        guard()
        if name in ('mobile_list_elements_on_screen','mobile_take_screenshot'):
            device.observed_at,device.observed_generation = time.monotonic(),generation
        result = {'content':[part]}
        if name == 'mobile_list_elements_on_screen' and tree.get('package'):
            result['screen'] = {'package':tree['package'], 'display':0}
        return result
    if time.monotonic()-device.observed_at>120 or device.observed_generation!=generation:
        raise PermissionError('需要新鲜的主屏观察')
    info=await bridge(device,'primary_info')
    size=(info['width'],info['height'])
    if name == 'mobile_swipe_on_screen':
        return await device.agent_swipe(args,generation,guard,actor)
    cue = device.new_action(describe(name,args,video=(device.width,device.height),natural=size),'agent',actor)
    command=None
    if name in ('mobile_click_on_screen_at_coordinates','mobile_long_press_on_screen_at_coordinates','mobile_double_tap_on_screen'):
        x,y=args.get('x'),args.get('y')
        if any(type(v) not in (float,int) or not 0<=v<limit for v,limit in zip((x,y),size)):
            raise ValueError('坐标不在主屏范围内')
        x,y=str(int(x)),str(int(y))
        command=['input','-d','0','tap',x,y]
        if name=='mobile_long_press_on_screen_at_coordinates':
            ms=args.get('duration',500)
            if type(ms) is not int or not 1<=ms<=10000: raise ValueError('无效长按时长')
            command=['input','-d','0','swipe',x,y,x,y,str(ms)]
        elif name=='mobile_double_tap_on_screen':
            command=[f'input -d 0 tap {x} {y} && input -d 0 tap {x} {y}']
    elif name=='mobile_press_button':
        command=['input','-d','0','keyevent','KEYCODE_'+args['button']]
    elif name in ('mobile_launch_app','mobile_open_url'):
        if name=='mobile_launch_app':
            pkg=args.get('packageName','')
            if not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+',pkg): raise ValueError('无效包名')
            intent=['-a','android.intent.action.MAIN','-c','android.intent.category.LAUNCHER','-p',pkg]
        else:
            url=args.get('url','')
            if urlsplit(url).scheme not in ('http','https') or not urlsplit(url).hostname: raise ValueError('无效网页地址')
            intent=['-a','android.intent.action.VIEW','-d',shlex.quote(url)]
        resolved=await device.shell('cmd','package','resolve-activity','--brief',*intent)
        component=resolved.splitlines()[-1] if resolved else ''
        if not re.fullmatch(r'[\w.$]+/[\w.$]+',component): raise ValueError('未找到主屏启动组件')
        if component.split('/')[0] in device.active_publish_packages():
            raise PermissionError('该应用已分配给发布副屏')
        command=['am','start','-W','--display','0',*intent,'-n',shlex.quote(component)]
    elif name=='mobile_type_keys':
        value=args.get('text')
        if not isinstance(value,str) or not value or len(value.encode())>10000:raise ValueError('无效输入内容')
    else: raise ValueError('没有已绑定主屏的操作')
    guard()
    device.observed_at=0
    try:
        if command:
            output=await device.shell(*command)
            if re.search(r'(?im)^(error|exception|unknown command|usage:)',output): raise RuntimeError('手机拒绝主屏动作')
        else:
            if not (await bridge(device,'primary_text',{'text':value})).get('dispatched'):raise RuntimeError('主屏输入未回执')
    except BaseException:
        await device.publish_action(cue,'uncertain')
        raise
    await device.publish_action(cue,'returned')
    return {'content':[{'type':'text','text':'Action dispatched to display 0. Observe to verify.'}]}
