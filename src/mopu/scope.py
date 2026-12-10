"""Primary-screen navigation grants, separate from whole-task input and delivery."""
import asyncio
import base64
import binascii
import hashlib
import io
import json
import re
import secrets
import time
import unicodedata

from PIL import Image

from .app_activity import APP_NAMES, read_foreground
from .primary_display import bridge, element_lines, primary_screenshot
from .public_config import bridge_package
from .targets import elements, validate_target

ACTIONS = ('look', 'tap', 'swipe', 'back', 'home', 'search_input')
DEFAULT_SECONDS = 20 * 60
MAX_SECONDS = 2 * 60 * 60
DEVICE_FUSE = 2000
STUCK_FUSE = 8
REFUSE_FUSE = 5
PACKAGE = re.compile(r'[A-Za-z][\w]*(?:\.[A-Za-z0-9_]+)+', re.ASCII)
TAP = 'mobile_click_on_screen_at_coordinates'
TREE = 'mobile_list_elements_on_screen'
SHOT = 'mobile_take_screenshot'
LOOK_BUSY_SECONDS = 6
SECURE_LOCK = '手机设置了安全锁，软件无法解锁'


class DeviceBusy(PermissionError):
    """Only a transient operation lock, not a conflicting owner or lease."""

# Inside the allowed apps the agent may operate within the authorized categories.
# Only payment controls and password fields are blocked,
# and every refusal says why and what to do next so agents don't loop.
PAY = re.compile(r'付款|支付(?!宝)|立即购买|购买|下单|结算|收银台|转账|充值|提现|'
                 r'(?<![a-z])(?:pay|payment|purchase|buy|checkout|transfer|topup|top_up|recharge|withdraw)(?![a-z])', re.I)
# Verification codes are not passwords.
SECRET = re.compile(r'密码|口令|支付密码|(?<![a-z])(?:password|passcode|passwd|pin)(?![a-z])', re.I)
NEXT = '下一步：换一个目标继续，或用 phone_scope_end 结束并告诉用户原因；照原样重试不会成功'


def system_package(package):
    return (package == 'android' or any(word in package.lower() for word in
            ('permissioncontroller','packageinstaller','systemui','settings','credential','keyguard','provision')))


def validate_card(payload, serial, identity):
    fields = {'device','allowed_apps','allowed_actions','endpoint','arrival_text','duration_seconds',
              'user_authorization','authorization_source','authorization_id','authorization_issued_at',
              'expected_generation','agent','agent_token','action','lease'}
    if payload.keys() - fields:
        raise ValueError('范围卡不接受次数、发送额度或其他未知参数')
    device = payload.get('device', serial)
    apps, acts = payload.get('allowed_apps'), payload.get('allowed_actions')
    if device != serial:
        raise PermissionError('范围卡仅可绑定本服务的手机')
    if (not isinstance(apps, list) or not 1 <= len(apps) <= 20 or
            any(not isinstance(app, str) or len(app)>180 or not PACKAGE.fullmatch(app) or system_package(app) for app in apps)
            or len(set(apps)) != len(apps)):
        raise ValueError('需提供1–20个不同的普通 App 包名，禁止系统设置和权限页')
    if (not isinstance(acts, list) or not acts or any(a not in ACTIONS for a in acts)
            or len(set(acts)) != len(acts) or 'look' not in acts):
        raise ValueError('动作须唯一，且必须包含 look')
    duration = payload.get('duration_seconds', DEFAULT_SECONDS)
    if type(duration) is not int or not 1 <= duration <= MAX_SECONDS:
        raise ValueError('范围卡有效期最多2小时，默认20分钟')
    card = dict(device=device, conversation=identity, allowed_apps=list(apps), allowed_actions=sorted(acts),
                duration_seconds=duration, max_deliveries=0)
    for key, bound in [('endpoint',1000), ('user_authorization',1000), ('authorization_source',500), ('authorization_id',100)]:
        v = payload.get(key)
        if not isinstance(v, str) or not 1 <= len(v.strip()) <= bound:
            raise ValueError('范围卡缺少或无效：'+key)
        card[key] = v.strip()
    marker = payload.get('arrival_text')
    if marker is not None and (not isinstance(marker, str) or not 1 <= len(marker.strip()) <= 500):
        raise ValueError('到达标记须为1–500字')
    card['arrival_text'] = marker.strip() if marker else None
    return card


def summary(card):
    if not card:
        return None
    return {k:card.get(k) for k in ('device','conversation','allowed_apps','allowed_actions','endpoint','arrival_text',
                                   'expires_at','state','reason','max_deliveries')}


def normalized(value):
    return unicodedata.normalize('NFKC', str(value or '')).casefold().strip()


def names(node):
    return [normalized(node.get(k)) for k in ('text','description','hint','view') if node.get(k) not in ('null', None, '')]


def view_id(node):
    return normalized(node.get('view')).rsplit('/',1)[-1]


def password_input(node):
    raw = node.get('input_type')
    return node.get('password') or (type(raw) is int and (
        ((raw & 0xf) == 1 and (raw & 0xff0) in (0x80, 0x90, 0xe0)) or
        ((raw & 0xf) == 2 and (raw & 0xff0) == 0x10)))


def payment(node):
    return any(PAY.search(v) for v in names(node))


def secret_field(node):
    return bool(password_input(node) or (node.get('editable') and any(
        SECRET.search(normalized(node.get(k))) for k in ('hint','description','view') if node.get(k))))


def danger(node):
    return payment(node) or secret_field(node)


def node_key(n):
    return (n.get('class'), n.get('view'), tuple(n['bounds']), n.get('text'), n.get('description'),
            bool(n.get('clickable')), bool(n.get('editable')), bool(n.get('focused')), bool(n.get('enabled')))


def region(tree, x, y):
    return sorted((node_key(n) for n in tree['nodes'] if n.get('visible')
                   and n['bounds'][0] <= x < n['bounds'][2] and n['bounds'][1] <= y < n['bounds'][3]), key=repr)


def contains(outer, inner):
    l,t,r,b = outer['bounds']; a,c,d,e = inner['bounds']
    return l <= a and t <= c and d <= r and e <= b


def tap_owner(tree, selected):
    """The innermost enabled clickable control under the selected node's center."""
    l,t,r,b = selected['bounds']; x,y = (l+r)//2,(t+b)//2
    hits = [n for n in tree['nodes'] if n.get('visible') and n.get('enabled') and n.get('clickable')
            and n['bounds'][0] <= x < n['bounds'][2] and n['bounds'][1] <= y < n['bounds'][3]]
    return innermost(hits)


def innermost(hits):
    def area(n):
        l, t, r, b = n['bounds']
        return (r-l)*(b-t)

    ordered = sorted(hits, key=area)
    if not ordered or (len(ordered) > 1 and area(ordered[0]) == area(ordered[1])):
        return None
    return ordered[0]


def ancestors(nodes, node):
    parent = node['parent']
    while parent >= 0:
        yield nodes[parent]
        parent = nodes[parent]['parent']


def reached(tree, card):
    marker = card['arrival_text']
    return marker and any(marker in str(n.get(k) or '') for n in tree['nodes']
                          if n.get('visible') for k in ('text','description'))


def checked_action(tree, card, data, shot_tree=None):
    """Return a single action for the allowed app, or refuse with the reason and the next step."""
    tool = data.get('name')
    args = data.get('arguments', {})
    target = data.get('target')
    if not isinstance(args, dict):
        raise ValueError('arguments 须为对象。'+NEXT)
    if data.get('delivery_key') is not None or data.get('script_scope') is not None:
        raise PermissionError('范围卡不记发送账、不跑脚本，去掉 delivery_key/script_scope 直接操作即可；'
                              '需要防重发登记的正式发布请用 phone_start。')
    if tree.get('safe_window') is not True or tree.get('complete') is not True:
        raise PermissionError('前台有弹窗、权限页或未知窗口，不在允许的 App 内。'
                              '可先用 BACK 关闭弹窗；系统授权需用户本人处理。')
    nodes = tree['nodes']
    visible = [n for n in nodes if n.get('visible')]
    verb = None
    selected = None
    value = None
    if tool == TAP and target is not None and not args:
        try:
            validate_target(target)
        except ValueError as exc:
            raise ValueError(f'{exc}。点击须用 target 指定屏幕列表里的控件（text/label/id，可加 type），不接受坐标。') from None
        matches = [n for n in visible if all({'text':n.get('text'),'label':n.get('description'),
                     'id':n.get('view'),'type':str(n.get('class','')).rsplit('.',1)[-1]}[k] == v for k,v in target.items())]
        if not matches:
            raise PermissionError('target 在当前屏幕上找不到。先 phone_call 看最新屏幕，按列表里的原文填 text/label/id。')
        if len(matches) > 1:
            raise PermissionError(f'target 匹配到 {len(matches)} 个控件。加上 id 或 type，或换一个更具体的字段。')
        selected = matches[0]
        if not selected.get('enabled'):
            raise PermissionError('目标控件当前不可用（灰色）。换一个目标，或先完成页面上的前置步骤。')
        if tree.get('legacy'):
            owner = tap_owner(tree, selected)
            if owner is None:
                raise PermissionError('目标位置下没有可点击的控件。换成它外面那个按钮或相邻的可点击控件。')
            if owner is not selected and not contains(owner, selected):
                raise PermissionError('目标中心落在另一个更小的可点击控件上。直接点那个控件。')
            area = [n for n in visible if contains(owner, n)] + [owner, selected]
        else:
            if not selected.get('clickable'):
                raise PermissionError('目标本身不可点击。改点包含它的按钮（看屏幕列表里外层的控件）。')
            related = {selected['node'], *(n['node'] for n in ancestors(nodes, selected))}
            area = [n for n in visible if n['node'] in related or any(a['node']==selected['node'] for a in ancestors(nodes,n))]
        if any(payment(n) for n in area):
            raise PermissionError('这个控件涉及付款（支付/购买/下单/充值等），范围卡不允许点击；付款请用户本人操作。')
        if secret_field(selected) or (tree.get('legacy') and secret_field(owner)):
            raise PermissionError('这是密码输入框，请用户本人操作。')
        verb = category = 'tap'
    elif tool == TAP and target is None and set(args) == {'x','y'}:
        # Some controls are drawn but missing from the v8 tree. Allow a point the
        # agent saw on this card's own screenshot of the unchanged screen.
        x, y = args['x'], args['y']
        if not tree.get('legacy'):
            raise PermissionError('当前手机组件能列出全部控件，请用 target 指定控件，不用坐标。')
        if type(x) is not int or type(y) is not int or not (0 <= x < tree['width'] and 0 <= y < tree['height']):
            raise ValueError(f'坐标须为整数并在屏幕内（0–{tree["width"]-1}, 0–{tree["height"]-1}，与截图像素相同）。')
        if (shot_tree is None or shot_tree['package'] != tree['package'] or shot_tree.get('window') != tree.get('window')
                or region(shot_tree, x, y) != region(tree, x, y)):
            raise PermissionError('坐标点击前须在本卡用 mobile_take_screenshot 看当前画面；该位置在截图后变了就要重新截图再点。'
                                  '控件列表里有的目标请直接用 target。')
        under = [n for n in visible if n['bounds'][0] <= x < n['bounds'][2] and n['bounds'][1] <= y < n['bounds'][3]]
        clickable = [n for n in under if n.get('enabled') and n.get('clickable')]
        owner = innermost(clickable)
        if clickable and owner is None:
            raise PermissionError('这个位置下有多个同样大小的控件；换一个明确的目标。')
        area = under + ([n for n in visible if contains(owner, n)] if owner else [])
        if any(payment(n) for n in area):
            raise PermissionError('这个位置是付款相关控件（支付/购买/下单/充值等），范围卡不允许点击；付款请用户本人操作。')
        if any(secret_field(n) for n in under):
            raise PermissionError('这个位置是密码输入框，请用户本人操作。')
        verb = category = 'tap'
        value = (x, y)
    elif tool == 'mobile_swipe_on_screen' and target is None and set(args) == {'direction'}:
        value = args['direction']
        if value not in ('up','down','left','right'):
            raise ValueError('滑动方向只能是 up/down/left/right。')
        scrolls = [n for n in visible if n.get('scrollable') and n.get('enabled')]
        if not scrolls:
            raise PermissionError('当前屏幕没有可滑动区域。改用点击或返回。')
        # Several lists on screen: operate on the largest one.
        selected = max(scrolls, key=lambda n: (n['bounds'][2]-n['bounds'][0])*(n['bounds'][3]-n['bounds'][1]))
        verb = category = 'swipe'
    elif tool == 'mobile_press_button' and target is None and set(args) == {'button'} and args['button'] in ('HOME','BACK'):
        verb = category = args['button'].lower()
    elif target is None and ((tool == 'mobile_type_keys' and set(args) == {'text'}) or
                             (tool == 'mobile_press_button' and args == {'button':'ENTER'})):
        focused = [n for n in visible if n.get('focused') and n.get('enabled') and n.get('editable')]
        if len(focused) != 1:
            raise PermissionError('没有正在输入的文本框。先点一下要输入的框，再输入。')
        selected = focused[0]
        if secret_field(selected):
            raise PermissionError('这是密码输入框，范围卡不允许输入密码；需要密码时请用户本人处理。验证码框可以填。')
        verb = 'text' if tool == 'mobile_type_keys' else 'enter'
        category = 'search_input'
        if verb == 'text':
            value = args['text']
            if not isinstance(value, str) or not 1 <= len(value) <= 5000 or not all(ch.isprintable() or ch == '\n' for ch in value):
                raise ValueError('输入文字需为 1–5000 个可见字符（可含换行）。')
    else:
        raise PermissionError('不支持的动作。可用：点击（target 指定控件；列表里没有的用截图坐标 x/y）、滑动（direction）、HOME/BACK/ENTER、输入文字。')
    if category not in card['allowed_actions']:
        raise PermissionError(f'这张卡没有开 {category} 动作。用卡里已开的动作，或请用户重开一张包含它的卡。')
    if selected is not None:
        width, height = tree.get('width'), tree.get('height')
        bounds = selected.get('bounds')
        if (type(width) is not int or type(height) is not int
                or not isinstance(bounds, list) or len(bounds) != 4 or any(type(v) is not int for v in bounds)
                or not 0 <= bounds[0] < bounds[2] <= width or not 0 <= bounds[1] < bounds[3] <= height):
            raise PermissionError('目标控件边界不在主屏内。')
    key = (region(tree, *value) if verb == 'tap' and selected is None else
           node_key(selected) if selected else None)
    return {'verb':verb, 'node':selected['node'] if selected else -1, 'value':value, 'key':key,
            'snapshot':tree['snapshot'], 'package':tree['package'], 'window':tree.get('window')}


def same_action(a, b):
    """Same action on the same control. Animated pages may change other nodes and indexes."""
    return all(a[k] == b[k] for k in ('verb','value','key','package','window'))


def same_pixels(before, after, tree, point):
    """Legacy nodes alone cannot establish that a custom-drawn control stayed put."""
    size = tree['width'], tree['height']
    x, y = point
    box = (max(0, x-8), max(0, y-8), min(size[0], x+9), min(size[1], y+9))

    def crop(shot):
        with Image.open(io.BytesIO(base64.b64decode(shot['data'], validate=True)), formats=('PNG',)) as image:
            if image.size != size:
                raise ValueError('screenshot geometry changed')
            return image.crop(box).convert('RGBA').tobytes()

    try:
        return crop(before) == crop(after)
    except (OSError, KeyError, TypeError, ValueError, binascii.Error, Image.DecompressionBombError):
        return False


async def legacy_window(device, foreground):
    # A flat tree can't identify a same-package dialog or a window with no
    # accessibility root. Independently require a single visible primary app
    # window, matching the focus token seen around the primary_tree call.
    raw = await device.shell("dumpsys window visible | grep -E '^[[:space:]]*(Window #|mDisplayId=|mOwnerUid=|mAttrs=)'")
    windows = re.split(r'(?m)^[ \t]*Window #\d+ ([^\n]*)\n', raw)
    primary = []
    for header, record in zip(windows[1::2], windows[2::2]):
        ident = re.match(r'Window\{([a-f0-9]+)\b',header)
        displays = re.findall(r'(?m)^\s*mDisplayId=(\d+)\b',record)
        if not ident or len(displays) != 1:
            return False
        if displays[0] != '0':
            continue
        owner = re.findall(r'(?m)^\s*mOwnerUid=[^\n]*\bpackage=([^\s]+)',record)
        kind = re.findall(r'(?m)^\s*mAttrs=[^\n]*\bty=([A-Z_0-9]+)\b',record)
        if len(owner) != 1 or len(kind) != 1:
            return False
        passive_systemui = owner[0] == 'com.android.systemui' and (
            kind[0] in ('STATUS_BAR','NAVIGATION_BAR') or
            (kind[0] == 'NAVIGATION_BAR_PANEL' and re.search(r'\bScreenDecorOverlay\}', header)))
        if kind[0] == 'WALLPAPER' or passive_systemui:
            continue
        primary.append((ident[1],owner[0],kind[0]))
    return primary == [(foreground.get('window'),foreground['package'],'BASE_APPLICATION')]


def legacy_tree(raw, foreground, window_safe):
    """Normalize the v8/v9 flat display-0 tree without inventing focus or type."""
    package = raw['package']
    width, height = raw.get('width'), raw.get('height')
    safe = type(width) is int and width > 0 and type(height) is int and height > 0
    complete = 0 < len(raw['nodes']) < 501  # Bridge.walk stops at 501 nodes.
    # The old bridge enumerates all windows. Only known passive SystemUI bar
    # subtrees are ignored, and their geometry is reserved against raw touches.
    bars = {'com.android.systemui:id/'+name for name in
            ('status_bar','navigation_bar_frame','navigation_bar_view')}
    reserved, nodes = [], []
    for n in raw['nodes']:
        if not isinstance(n, dict) or not isinstance(n.get('bounds'), list) or len(n['bounds']) != 4 or any(
                type(v) is not int for v in n['bounds']):
            raise PermissionError('旧版主屏组件的控件边界无效')
    # Reserve bar areas first: a legacy tree lists the bar's parent
    # containers (same bounds) before the status_bar node itself.
    for n in raw['nodes']:
        left, top, right, bottom = n['bounds']
        if (n.get('visible') and n.get('package') == 'com.android.systemui' and n.get('view') in bars and safe
                and 0 <= left < right <= width and 0 <= top < bottom <= height
                and ((bottom-top <= height/8 and (top == 0 or bottom == height)) or
                     (right-left <= width/8 and (left == 0 or right == width)))):
            reserved.append(n['bounds'])
    for n in raw['nodes']:
        left, top, right, bottom = n['bounds']
        if n.get('package') == package:
            if type(n.get('password')) is not bool:
                complete = False
            nodes.append({**n, 'node':len(nodes), 'parent':-1})
        elif n.get('visible'):
            if n.get('package') == 'com.android.systemui' and any(
                    l <= left < right <= r and t <= top < bottom <= b for l,t,r,b in reserved):
                continue
            safe = False
    observed = {'package':package,'window':foreground.get('window'), 'nodes':nodes, 'reserved':reserved,
                'width':width, 'height':height, 'rotation':raw.get('rotation')}
    snapshot = hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest()
    return {**observed, 'legacy':True, 'complete':complete,
            'safe_window':safe and window_safe, 'snapshot':snapshot}


def legacy_command(tree, native):
    verb = native['verb']
    if verb in ('back','home','enter'):
        return ('input','-d','0','keyevent','KEYCODE_'+verb.upper())
    if verb == 'text':
        return None  # Use primary_text only after the same focused-search check.
    if verb == 'tap' and native['node'] == -1:
        x,y = native['value']
        if any(l <= x < r and t <= y < b for l,t,r,b in tree['reserved']):
            raise PermissionError('坐标落在系统状态栏/导航栏上；范围卡不点系统栏。')
        return ('input','-d','0','tap',str(x),str(y))
    selected = tree['nodes'][native['node']]
    l,t,r,b = selected['bounds']
    if not (0 <= l < r <= tree['width'] and 0 <= t < b <= tree['height']):
        raise PermissionError('目标控件边界不在主屏内')
    x,y = (l+r)//2,(t+b)//2
    if verb == 'tap':
        points = (x,y)
        # A coordinate tap goes to the innermost clickable under the point;
        # checked_action already vetted that control on this same tree.
        owner = tap_owner(tree, selected)
        if owner is None or (owner is not selected and not contains(owner, selected)):
            raise PermissionError('目标中心落在另一个可点击控件上。直接点那个控件。')
    else:
        dx,dy = (r-l)//4,(b-t)//4
        points = {'up':(x,y+dy,x,y-dy), 'down':(x,y-dy,x,y+dy),
                  'left':(x+dx,y,x-dx,y), 'right':(x-dx,y,x+dx,y)}[native['value']]
        if points[:2] == points[2:]:
            raise PermissionError('滑动区域太小')
    xs,ys = points[::2],points[1::2]
    if any(min(xs) < r and max(xs) >= l and min(ys) < b and max(ys) >= t for l,t,r,b in tree['reserved']):
        raise PermissionError('动作落在系统栏上')
    return ('input','-d','0',verb,*map(str,points), *(('350',) if verb == 'swipe' else ()))


def screen_text(nodes):
    # Reuse the existing element parser and keep the model-facing text small.
    if not nodes or not any(n.get('visible') for n in nodes):
        return '', 0
    try:
        parsed = list(elements([{'type':'text','text':element_lines(nodes)}]))
    except RuntimeError:
        return '', 0
    lines, size, count = [], 0, 0
    for fields, _, enabled in parsed:
        has_text = bool(fields.get('text') or fields.get('label'))
        if has_text:
            count += 1
        if not has_text and not fields.get('id'):
            continue
        attrs = ' '.join(k+'='+json.dumps(v[:180],ensure_ascii=False) for k,v in fields.items() if k!='type')
        line = f"[{len(lines)+1}] {fields['type']} {attrs}" + ('' if enabled else ' [停用]')
        if size+len(line)+1 <= 3000:
            lines.append(line)
            size += len(line)+1
    return '\n'.join(lines), count


class ScopeNavigation:
    def __init__(self, console):
        self.c = console
        self.read_lease = None
        self.runtime = None

    def device_jobs_active(self):
        jobs = self.c.multiscreen_jobs
        return (any(not j.get('finished_at') for j in jobs.jobs.values()) or
                any(not w.done() for w in jobs.workers))

    def available(self, *, scope=False):
        c, q, d = self.c, self.c.queue, self.c.device
        d.check_transport()  # maintenance and fault have precedence over offline
        if not d.connected:
            raise PermissionError('手机未连接；连接成功后再查')
        if q.owner == 'paused':
            raise PermissionError('手机已暂停；交回助手后再查')
        if q.owner == 'human' and not scope:
            raise PermissionError('用户正控制手机；交回助手后再查')
        if q.owner == 'transition' or (not scope and c.transition.locked()):
            raise PermissionError('正在交接控制权；交接结束后再查')
        if d.active_touch:
            raise PermissionError('用户正在操作；手势结束后再查')
        q.expire()
        selected = q.lease['task'] if q.lease else q.current or q.intake_task
        task = q.get(selected) if selected else (None if q.intake_open else q.head())
        if task and task['status'] in ('queued','paused','running') and not task.get('user_held') and not task.get('deleted_at'):
            retry = max(1, int(q.lease['expires'] - time.monotonic())) if q.lease else 5
            raise PermissionError(f"{task['agent_name']} 正在使用或领取手机；约 {retry} 秒后再查，任务提前结束可立即再查")
        if self.device_jobs_active():
            raise PermissionError('有副屏任务在途；任务结束后再查')
        if self.read_lease:
            raise PermissionError(f'{self.read_lease["actor"]} 正在查看主屏；约 5 秒后再查')
        if c.op.locked():
            raise DeviceBusy('控制台或助手 正在执行设备操作；约 5 秒后再查')

    async def foreground(self, guard, *, wake):
        c, d = self.c, self.c.device

        async def sample():
            guard()
            result = await read_foreground(d, scope=True)
            guard()
            return result

        async def prepare(command, event):
            def before_dispatch():
                guard()
                if c.queue.owner != 'agent':
                    raise PermissionError('用户正控制手机；交回助手后再查')
                c.queue.event(event)
            await d.adb('-s', d.serial, 'shell', *command, before_dispatch=before_dispatch)
            guard()

        result = await sample()
        if wake and result['status'] == 'asleep':
            await prepare(('input','keyevent','KEYCODE_WAKEUP'), '主屏观察：请求唤醒手机')
            for _ in range(8):
                result = await sample()
                if result['status'] in ('known','locked'):
                    break
                await asyncio.sleep(.2)
        if result['status'] == 'locked':
            if result.get('secure') is not False:
                raise PermissionError(SECURE_LOCK)
            if not wake:
                raise PermissionError('主屏已重新锁定；未返回画面或派发动作')
            try:
                await prepare(('wm','dismiss-keyguard'), '主屏观察：请求解除非安全锁屏')
            except RuntimeError:
                guard()  # Preserve a transport/maintenance error if latched.
                if (await sample())['status'] == 'locked':
                    raise PermissionError(SECURE_LOCK) from None
                raise
            locked = True
            for _ in range(8):
                result = await sample()
                locked = result['status'] == 'locked'
                if result['status'] == 'known' or (locked and result.get('secure') is not False):
                    break
                await asyncio.sleep(.2)
            if locked:
                raise PermissionError(SECURE_LOCK)
        if result['status'] != 'known':
            raise PermissionError('手机仍在休眠或无法确认主屏前台；未返回画面')
        return result

    async def bridge_mode(self, guard):
        d = self.c.device
        guard()
        package = await d.shell('dumpsys','package',bridge_package(d.config))
        guard()
        versions = set(re.findall(r'\bversionCode=(\d+)\b', package))
        if len(versions) != 1 or (version := int(next(iter(versions)))) < 8:
            raise PermissionError('无法确认已安装的主屏组件版本；不会安装或升级')
        return 'native' if version >= 10 else 'legacy'

    async def tree(self, mode, guard, *, wake=True):
        d = self.c.device
        # Never call ensure_bridge/prepare_mode. Those paths can install, wake,
        # start a stream or switch mode. Preparation here uses display 0 only.
        foreground = await self.foreground(guard, wake=wake)
        tree = await bridge(d, 'scope_tree' if mode == 'native' else 'primary_tree')
        guard()
        if tree.get('package') != foreground['package'] or not isinstance(tree.get('nodes'), list):
            raise PermissionError('前台窗口已变化或无法确认；请重新看屏')
        if mode == 'native' and (not isinstance(tree.get('snapshot'), str) or not tree['snapshot']):
            raise PermissionError('主屏组件未提供范围卡保护；不会降级到旧输入方式')
        if mode != 'native':
            window_safe = await legacy_window(d, foreground) if mode == 'legacy' else False
            if await self.foreground(guard, wake=False) != foreground:
                raise PermissionError('前台窗口已变化或无法确认；请重新看屏')
            if mode == 'legacy':
                return legacy_tree(tree, foreground, window_safe)
        return tree

    async def picture(self, guard, package, *, window=None):
        guard()
        shot = await primary_screenshot(self.c.device)
        guard()
        after = await self.foreground(guard, wake=False)
        if after.get('package') != package or (window is not None and after.get('window') != window):
            raise PermissionError('截图时前台已变化；不返回不一致的画面')
        return shot

    def response(self, tree, task_id, shot=None, **meta):
        c = self.c
        text, count = screen_text(tree['nodes'])
        package = tree['package']
        observation = c.observations.record(task_id, c.queue.generation, TREE)
        if task_id.startswith('look:'):
            # Inspection-only observations are never usable as input receipts.
            c.observations.records.pop(observation['id'], None)
        info = {'observation_id':observation['id'], 'observed_at':observation['observed_at'],
                'foreground_app':{'package':package,'label':APP_NAMES.get(package,package)},
                'readable_nodes':count, 'screen_text':text, **meta}
        return {**info, 'content':[{'type':'text','text':json.dumps(info,ensure_ascii=False)}]+([shot] if shot else [])}

    async def wait_available(self, **kw):
        # Routine device jobs hold the op lock briefly; wait instead of bouncing the agent.
        deadline = asyncio.get_running_loop().time() + LOOK_BUSY_SECONDS
        while True:
            try:
                return self.available(**kw)
            except DeviceBusy:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise
                await asyncio.sleep(min(.1, remaining))

    async def look(self, payload, actor):
        screenshot = payload.get('screenshot', False)
        if type(screenshot) is not bool:
            raise ValueError('screenshot 须为布尔值')
        await self.wait_available()
        c, q = self.c, self.c.queue
        # This short read lease authorizes screen preparation, never app input.
        lease = {'actor':actor, 'generation':q.generation, 'expires':time.monotonic()+15}
        async with c.op:
            self.read_lease = lease
            try:
                def guard():
                    c.device.check_transport()
                    if (self.read_lease is not lease or q.generation != lease['generation'] or q.owner != 'agent'
                            or not c.device.connected or q.current or q.lease or c.transition.locked()
                            or c.device.active_touch or self.device_jobs_active()
                            or time.monotonic() >= lease['expires']):
                        raise PermissionError('看屏期间控制权、连接或画面状态已变化；请在空闲后再查')
                async with asyncio.timeout(15):
                    await self.bridge_mode(guard)  # Read the installed version before any wake input.
                    tree = await self.tree('look', guard)
                    _, readable = screen_text(tree['nodes'])
                    shot = await self.picture(guard, tree['package']) if screenshot or readable < 5 else None
                    guard()
                    result = self.response(tree, 'look:'+secrets.token_hex(8), shot)
                    q.event(f'{actor}（{payload["agent"]}）查看了主屏')
                    return result
            except TimeoutError as exc:
                raise RuntimeError('看屏超时，未返回旧画面；约 5 秒后再查') from exc
            finally:
                self.read_lease = None

    async def start(self, payload, name, actor):
        c, q = self.c, self.c.queue
        card = validate_card(payload, c.device.serial, name)
        try:
            await self.wait_available(scope=True)
        except DeviceBusy:
            pass  # the authoritative check below reports who holds the phone
        # Same direct human-message source is idempotent across MCP and CLI.
        key = card['authorization_id']
        async with c.transition:
            for old in q.data['tasks']:
                saved = old.get('scope_card')
                if saved and (saved['authorization_id'] == key or
                              (saved['conversation']==name and saved['authorization_source']==card['authorization_source'])):
                    if any(saved.get(k) != v for k,v in card.items()):
                        raise PermissionError('此聊天授权已经用于不同范围；需要新的用户指令')
                    q.expire()
                    return {'duplicate':True, 'task_id':old['id'], 'scope_card':summary(saved),
                            'next_action':'仅返回原回执；失效授权不会重新启用'}
            q.expire()
            q.validate_chat_time(payload.get('authorization_issued_at'))
            generation = payload.get('expected_generation')
            if type(generation) is not int or generation != q.generation:
                raise PermissionError('控制状态已变；请检查，不自动重领')
            if any(t.get('pending_delivery') and t['agent']==name for t in q.data['tasks']):
                raise PermissionError('原任务有未核对发送；不能另领范围卡跳过')
            self.available(scope=True)
            async with c.op:
                if c.device.background_mode:
                    # Like a main-mode task: leave the idle secondary mode for display 0.
                    # available() already refused any secondary task or job in flight.
                    q.event('范围卡：切回主屏模式')
                    await c.device.prepare_mode('main')
                previous_owner = q.owner
                def start_guard():
                    c.device.check_transport()
                    if (q.generation != generation or q.owner != previous_owner or not c.device.connected
                            or c.device.background_mode or c.device.active_touch or q.current or q.lease
                            or self.device_jobs_active()):
                        raise PermissionError('范围卡签发期间手机状态已变化；不自动重试')
                try:
                    async with asyncio.timeout(20):
                        mode = await self.bridge_mode(start_guard)
                        initial = await self.tree(mode, start_guard)
                        if initial['package'] not in card['allowed_apps']:
                            # Open the card's first app instead of making the agent ask.
                            app = card['allowed_apps'][0]
                            q.event(f'范围卡：打开 {APP_NAMES.get(app, app)}')
                            await c.device.adb('-s', c.device.serial, 'shell', 'monkey', '-p', app, '-c',
                                               'android.intent.category.LAUNCHER', '1', before_dispatch=start_guard)
                            for _ in range(12):
                                await asyncio.sleep(.5)
                                initial = await self.tree(mode, start_guard)
                                if initial['package'] == app:
                                    break
                except TimeoutError as exc:
                    raise RuntimeError('未取得主屏组件的初始观察；未开范围卡') from exc
                runtime = {'calls':1, 'same':0, 'fingerprint':None, 'looked':False, 'mode':mode}
                # Establish the app journal before issuing the card, including
                # the time between issuance and the first client observation.
                if problem := self.scope_violation(initial, card, runtime):
                    raise PermissionError(problem+'；未开范围卡')
                if reached(initial, card):
                    raise PermissionError(f'到达标记「{card["arrival_text"]}」开卡前就已在当前画面上，卡会一开就结束。'
                                          '换一个只在终点页面出现的文字；未开范围卡')
                start_guard()
                expiry = time.time()+card['duration_seconds']
                card.update(state='approved', expires_at=expiry, issued_at=payload['authorization_issued_at'])
                task = q.get(q.add(card['endpoint'][:120], card['endpoint'], name, actor, authorized_new=True)['id'])
                q.prioritize(task['id'])
                task.update(scope_card=card, claim_until=time.monotonic()+120, execution_mode='main')
                self.runtime = {**runtime,'task':task['id']}
                q.owner, q.intake_open, q.intake_task = 'agent', True, task['id']
                c.device.observed_at = 0
                q.event(f'{actor} 领取导航范围卡：{task["title"]}')
                return {'task_id':task['id'], 'scope_card':summary(card),
                        'next_action':'phone_wait 领取后先用 phone_call 读屏，再用 phone_step；不自动重试'}

    def end(self, name, reason='对话已结束；旧范围卡失效'):
        q = self.c.queue
        for task in q.data['tasks']:
            if task['agent']==name and task.get('scope_card') and task['scope_card']['state'] in ('approved','active'):
                q.stop_scope(task, reason)

    def guard(self, task, name, token):
        c, q = self.c, self.c.queue
        q.check(name, token)
        c.device.check_transport()
        if not c.device.connected or c.device.background_mode or c.device.active_touch:
            raise PermissionError('主屏不再可用；范围卡停止')
        if self.device_jobs_active():
            raise PermissionError('有其他设备任务在途；范围卡不抢占')
        if task['scope_card']['state'] != 'active':
            raise PermissionError('范围卡已失效；需新卡与新观察')

    @staticmethod
    def scope_violation(tree, card, runtime):
        package = tree['package']
        if system_package(package) or package not in card['allowed_apps']:
            return f'前台 App 超出范围：{package}。回到允许的 App 后请用户重开一张卡'
        if tree.get('legacy'):
            if not tree['safe_window'] or not tree['complete']:
                return ('前台有弹窗、权限页或未知窗口，不在允许的 App 内。'
                        '可先用 BACK 关闭弹窗；系统授权需用户本人处理')
            # No native window journal on v8. Fail closed on observation gaps;
            # the package must be permitted at every fresh sample.
            now = time.monotonic()
            if now - runtime.get('sampled_at', now) > 125:
                return '前台监测已中断；请重新授权'
            runtime['sampled_at'] = now
            return None
        return ScopeNavigation.note_window(tree, card, runtime)

    @staticmethod
    def note_window(tree, card, runtime):
        package = tree['package']
        sequence, history, journal = tree.get('window_seq'), tree.get('visits'), tree.get('journal')
        if (not isinstance(journal, str) or not journal or type(sequence) is not int or not isinstance(history, list) or not history or
                history[-1] != package or any(not isinstance(app, str) for app in history)):
            return '无法确认前台 App 变化记录'
        if runtime.get('journal', journal) != journal or time.monotonic()-runtime.get('sampled_at',time.monotonic()) > 125:
            return '前台监测已中断；请重新授权'
        last = runtime.get('window_seq', sequence)
        change = sequence-last
        if not 0 <= change <= len(history):
            return '前台 App 变化记录有缺口；请重新授权'
        runtime.update(window_seq=sequence, journal=journal, sampled_at=time.monotonic())
        if change:
            outside = next((app for app in history[-change:] if app not in card['allowed_apps']), None)
            if outside:
                return '期间曾切到范围外 App：'+outside
        return None

    async def step(self, action, data, task, name, token):
        c, q = self.c, self.c.queue
        card = task['scope_card']
        if action not in ('call','step') or (action=='call' and data.get('name') not in (TREE,SHOT)):
            raise PermissionError('范围卡只允许看屏与经核验的 phone_step 导航，禁止发送或使用其他设备工具')
        if action=='call' and data.get('arguments',{}) != {}:
            raise ValueError('范围卡看屏不接受设备或屏幕选择参数')
        if getattr(self, 'step_inflight', False):
            raise PermissionError('设备操作尚未结束；先核对在途操作，不排队补发')
        # A routine device job (not a scope step) may hold the lock briefly.
        deadline = asyncio.get_running_loop().time() + LOOK_BUSY_SECONDS
        while c.op.locked():
            if asyncio.get_running_loop().time() >= deadline:
                raise PermissionError('设备操作尚未结束；先核对在途操作，不排队补发')
            await asyncio.sleep(.1)
        async with c.op:
            self.step_inflight = True
            try:
                return await self._step_locked(action, data, task, name, token)
            finally:
                self.step_inflight = False

    async def _step_locked(self, action, data, task, name, token):
        c, q = self.c, self.c.queue
        card = task['scope_card']
        def guard(): self.guard(task, name, token)
        guard()
        if self.runtime is None or self.runtime['task'] != task['id']:
            q.stop_scope(task, '范围卡现场记录已中断；需新授权')
            raise PermissionError('范围卡现场记录已中断；需新授权')
        runtime = self.runtime
        def charge():
            guard()
            if runtime['calls'] >= DEVICE_FUSE:
                raise PermissionError('设备调用安全上限触发；未派发新动作')
            runtime['calls'] += 1
        async def read(*, wake=True):
            charge()
            return await self.tree(runtime['mode'], guard, wake=wake)
        attempted = False
        dispatched = False
        reason = None
        shot = None
        arrived = False
        refusal = {}
        def refuse(exc, tree):
            guard()
            runtime['refused'] = runtime.get('refused', 0) + 1
            key = json.dumps([data.get('name'), data.get('arguments'), data.get('target')],
                             sort_keys=True, ensure_ascii=False, default=str)
            seen = runtime.setdefault('refused_keys', {})
            seen[key] = repeats = seen.get(key, 0) + 1
            feedback = str(exc)
            if repeats > 1:
                feedback += f'（同一请求已被拒 {repeats} 次，照原样重试不会成功。）'
            left = REFUSE_FUSE - runtime['refused']
            refusal.update(feedback=feedback, card_open=left > 0, refusals_left=left)
            if left == 0:
                raise PermissionError(f'连续 {REFUSE_FUSE} 次请求被拒，范围卡已停止。最后一次原因：{exc}'
                                      ' 请把卡住的地方告诉用户，不要开新卡重试同一操作。') from None
            result = self.response(tree, task['id'], None, action_dispatched=False,
                                   reason=str(exc), stopped=False, next_action=NEXT, **refusal)
            result['isError'] = True
            return result

        try:
            async with asyncio.timeout(32):
                tree = await read()
                reason = self.scope_violation(tree, card, runtime)
                arrived = not reason and bool(reached(tree, card))
                if not reason and not arrived and action == 'step':
                    if not runtime['looked']:
                        raise PermissionError('范围卡首次输入前须用 phone_call 看本卡新画面')
                    try:
                        native = checked_action(tree, card, data, runtime.get('shot_tree'))
                    except (PermissionError, ValueError) as exc:
                        return refuse(exc, tree)
                    obs = data.get('observation_id')
                    if obs is not None:
                        c.observations.receipt(task['id'], q.generation,[{'criterion':'输入来源','observed':'主屏',
                            'observation_id':obs,'passed':False}],[])
                    if tree.get('legacy'):
                        if native['verb'] == 'tap' and native['node'] == -1:
                            charge()
                            current_shot = await self.picture(guard, tree['package'], window=tree['window'])
                            if not same_pixels(runtime['shot'], current_shot, tree, native['value']):
                                return refuse('截图后的目标位置已变化或无法确认；先看新截图。', tree)
                        fresh = await read(wake=False)
                        if problem := self.scope_violation(fresh, card, runtime):
                            raise PermissionError(problem)
                        # Re-run every check on the fresh tree and require the same
                        # control (class, id, bounds, text, label, state) in the same window.
                        try:
                            again = checked_action(fresh, card, data, runtime.get('shot_tree'))
                        except (PermissionError, ValueError) as exc:
                            return refuse(f'动作前重读发现画面变了：{exc}', fresh)
                        if not same_action(again, native):
                            return refuse('目标控件在动作前变了，未执行。重新看屏后再操作。', fresh)
                        native = again
                        try:
                            command = legacy_command(fresh, native)
                        except PermissionError as exc:
                            return refuse(exc, fresh)
                        charge()
                        c.observations.invalidate(task['id'])
                        def before_dispatch():
                            nonlocal attempted
                            guard()
                            attempted = True
                        if command is None:
                            result = await bridge(c.device, 'primary_text', {'text':native['value']},
                                                  before_dispatch=before_dispatch)
                            dispatched = result.get('dispatched') is True
                        else:
                            out = await c.device.adb('-s',c.device.serial,'shell',*command,
                                                     before_dispatch=before_dispatch)
                            dispatched = not re.search(r'(?im)^\s*(error|exception|unknown command|usage:)',out)
                    else:
                        charge()
                        c.observations.invalidate(task['id'])
                        def before_dispatch():
                            nonlocal attempted
                            guard()
                            attempted = True
                        result = await bridge(c.device, 'scope_action', native, before_dispatch=before_dispatch)
                        dispatched = result.get('dispatched') is True
                        if result.get('dispatched') is False:
                            attempted = False
                            return refuse('手机端拒绝执行：'+str(result.get('reason','现场变化或不支持')), tree)
                    if not dispatched:
                        raise RuntimeError('手机未确认导航动作；核对现场，不重放')
                    runtime['refused'] = 0
                    guard()
                    await asyncio.sleep(.4)
                    tree = await read()
                    reason = self.scope_violation(tree, card, runtime)
                    arrived = not reason and bool(reached(tree, card))
                if arrived:
                    reason = '已看到到达标记：'+card['arrival_text']
                if not reason:
                    _, readable = screen_text(tree['nodes'])
                    focus = tree['snapshot']
                    runtime['same'] = runtime['same']+1 if focus == runtime['fingerprint'] else 1
                    runtime['fingerprint'] = focus
                    if runtime['same'] >= STUCK_FUSE:
                        reason = '连续读到相同画面，未见进展；范围卡已停止'
                    elif data.get('name')==SHOT or data.get('observe')=='screenshot' or readable<5:
                        charge()
                        shot = await self.picture(guard, tree['package'], window=tree.get('window'))
                        runtime.update(shot_tree=tree, shot=shot)
                guard()
                runtime['looked'] = True
        except asyncio.CancelledError:
            q.stop_scope(task, '导航请求中断；核对最后动作，不得重放')
            raise
        except (TimeoutError, PermissionError, RuntimeError, ValueError) as exc:
            reason = str(exc) or '设备操作超时；核对现场，不重放'
        if reason:
            # At most one diagnostic sample after stop, even at the fuse.
            # Never cross takeover or return an old pre-input image.
            try:
                async with asyncio.timeout(12):
                    guard()
                    tree = await self.tree('look', guard, wake=False)
                    shot = await self.picture(guard, tree['package'])
            except (TimeoutError, PermissionError, RuntimeError, ValueError):
                tree, shot = None, None
            q.stop_scope(task, reason, reached=arrived)
            details = {'stopped':True, 'reached':arrived, 'reason':reason,
                       'action_dispatched':True if dispatched else None if attempted else False,
                       'next_action':('已到终点，无需继续。' if arrived else
                                      '告诉用户被拒原因，不要开新卡重试同一动作。' if refusal else
                                      '检查新画面；不要重放。需要继续时请使用新的范围卡。'), **refusal}
            if tree is not None:
                result = self.response(tree, task['id'], shot, **details)
                if not arrived:
                    result['isError'] = True
                return result
            details['observation_unavailable'] = True
            return {**details, 'isError':True, 'content':[{'type':'text','text':json.dumps(details,ensure_ascii=False)}]}
        q.checkpoint(name, token, data.get('progress') or task.get('checkpoint') or task['instruction'],
                     data.get('next_action') or '检查本次新观察')
        return self.response(tree, task['id'], shot, action_dispatched=dispatched)
