"""Typed publish screens: central display coordination for the publish channels.

This module adds exactly one channel family (小红书 / 抖音 publishing) to the
existing lease-scoped virtual-display machinery. It deliberately does NOT
generalise the recruitment manual mode from two displays to six, and it does
NOT add a second controller:

* the broker (``Console.agent_request``) remains the only executor;
* the parent task lease, generation, budget, receipts and the delivery ledger
  are unchanged and still authoritative;
* the existing 招聘平台 A/招聘平台 B manual mode keeps its own two-display contract.

What is new:

1. ``DisplayCoordinator`` - one process-wide registry of owned displays plus
   the global Android bridge registry. It answers "which display ids are ours
   right now", so a single-screen reclaim closes only that screen and never
   writes the shared registry from a stale snapshot.
2. ``PublishGrants`` - independent, job/route bound publish authorizations.
   A grant binds job_id + route + platform + account + manuscript hash + the
   id set of the materials selected for THIS batch, and it can only be minted
   by the broker for a task that already holds a live lease.
3. ``PublishScreen`` / ``PublishBackend`` - one owned display per channel, with
   its own scrcpy transport, decoded frame, accessibility snapshot and its own
   per-display reclaim.

Honest limits live in ``LIMITS``; nothing here
claims a real-device pass.
"""
import asyncio
import contextlib
import hashlib
import json
import re
import secrets
import shlex
import time
from pathlib import Path

from .multiscreen_backend import Screen, bind_callback, remove_display_rows
from .public_config import bridge_authority, device_config, publish_account_label
from .tasks import atomic
from . import xhs_editor

ROUTES = {
    'xhs': {
        'label': '小红书',
        'package': 'com.xingin.xhs',
        'components': (
            'com.xingin.xhs/.index.v2.IndexActivityV2',
            'com.xingin.xhs/.activity.SplashActivity',
        ),
    },
    'douyin': {
        'label': '抖音',
        'package': 'com.ss.android.ugc.aweme',
        'components': (
            'com.ss.android.ugc.aweme/.splash.SplashActivity',
            'com.ss.android.ugc.aweme/.main.MainActivity',
        ),
    },
}

PUBLISH_SCREEN_MAX = 2
PUBLISH_SCREEN_TOTAL_MAX = 6
MATERIAL_MAX = 18
BODY_MAX = 20000
TITLE_MAX = 200
HASH_RE = re.compile(r'^[0-9a-f]{64}$')

PUBLISH_SEND_LABELS = {
    'xhs': xhs_editor.NOTE_SUBMIT_LABELS,
    'douyin': ('发布视频', '发布图文', '发作品', '发布'),
}
PUBLISH_NAV_LABELS = {
    'xhs': ('我', '我的', '创作中心', '草稿箱', '写笔记', '存草稿', '保存草稿',
            '返回', '下一步', '相册', '图片', '文字', '添加图片', '选择更多照片'),
    'douyin': ('我', '我的', '草稿箱', '发布视频', '发布图文', '返回', '下一步', '相册',
               '图片', '添加图片'),
}
PUBLISH_RISK = re.compile(r'验证码|安全验证|滑块验证|身份验证|操作频繁|账号异常|风险验证|请先登录|重新登录|设备异常')
PUBLISH_FORBIDDEN = re.compile(r'切换账号|退出登录|注销|支付|付款|购买|充值|会员|删除|清空|举报|拉黑|接受|同意|授权|登录|注册|密码', re.I)

LIMITS = {
    'real_device_verified': False,
    'tested_channels': (),
    'unsupported': (
        '小红书与抖音已在真机取到部分发前页面，未验证端到端提交与回查。',
        '渠道的“发布”按钮文案、草稿箱入口、审核状态页结构会随版本变化；未匹配到已知标签时按渠道失败，不猜坐标。',
        '不跑主屏文件选择器、不读剪贴板、不跨屏搬运素材；素材只允许来自本批 selected_materials。',
        '输入法候选词/联想输入未验证；正文按整段设置文本处理，控件不支持 SET_TEXT 时按渠道失败。',
        '图文多图选择顺序未在真机确认；哈希只能核对“选中的是本批素材”，不能证明平台侧排序。',
        '账号只按配置项 publish_account_label 是否出现在本屏可访问性文本中核对，不是平台侧身份认证。未配置时拒绝发布。',
    ),
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def text_digest(text):
    return hashlib.sha256(str(text).encode()).hexdigest()


def camera_once_target(route, nodes):
    """Recognize only the Android one-time camera request naming Douyin."""
    if route != 'douyin':
        return None
    controllers = {'com.android.permissioncontroller', 'com.google.android.permissioncontroller'}
    for package in controllers:
        dialog = [n for n in nodes if n.get('visible') and n.get('package') == package]
        prompt = [str(n.get('text') or '') for n in dialog if n.get('view') == package + ':id/permission_message']
        if not any('抖音' in s and ('摄像头' in s or '相机' in s) for s in prompt):
            continue
        buttons = [n for n in dialog if n.get('enabled') and
                   n.get('view') == package + ':id/permission_allow_one_time_button' and n.get('text') == '仅限这一次']
        if len(buttons) == 1:
            return buttons[0]
    return None


def profile_header_matches(nodes, route, account, expected, plan=None):
    """Resolve the two identity fields in the profile header, away from work titles."""
    from .publish_recipes import recipe
    nick, handle, label = (plan or recipe(route))['profile_header']
    prefix = ROUTES[route]['package'] + ':id/'
    def field(view):
        matches = [n for n in nodes if n.get('view') == prefix + view]
        return str(matches[0].get('text') or '').strip() if len(matches) == 1 else ''
    found = re.fullmatch(label + r'\s*[:：]\s*([A-Za-z0-9_.-]+)', field(handle))
    return bool(found and field(nick) == account and found[1] == expected)


class DisplayCoordinator:
    """Central authority over owned displays and the shared Android registry."""

    def __init__(self, console):
        self.c = console
        self.owned = {}
        self.registry = {}
        self.screens = {}
        self.reservations = {}  # package -> (job ID, logical screen number)
        # One lock for the shared bridge registry. Every writer (publish and
        # the legacy manual backend) merges inside it, so two writers cannot
        # interleave a read and a write and lose each other's rows.
        self.lock = asyncio.Lock()

    def capacity(self, kind):
        return PUBLISH_SCREEN_MAX if kind == 'publish' else PUBLISH_SCREEN_TOTAL_MAX

    def free_slots(self):
        return sorted(set(range(1, PUBLISH_SCREEN_TOTAL_MAX + 1)) - {v[1] for v in self.reservations.values()})

    def try_reserve(self, job, packages):
        # No await between checking and assigning the whole group. A waiting
        # group owns nothing, so two opposite-order requests cannot deadlock.
        names = tuple(dict.fromkeys(packages))
        if not names or len(names) > PUBLISH_SCREEN_TOTAL_MAX:
            raise ValueError('任务需要一至六个不同应用')
        owners = self.reservations
        if any(p in owners and owners[p][0] != job['id'] for p in names):
            return False
        free = self.free_slots()
        preferred = job.get('preferred_slots', [])
        if not isinstance(preferred, list) or any(type(s) is not int or not 1<=s<=PUBLISH_SCREEN_TOTAL_MAX for s in preferred):
            raise ValueError('可选副屏编号是 1 至 6')
        free = list(dict.fromkeys([s for s in preferred if s in free] + free))
        missing = [p for p in names if p not in owners]
        if len(missing) > len(free):
            return False
        for package, slot in zip(missing, free):
            owners[package] = (job['id'], slot)
        job['assignments'] = {p:owners[p][1] for p in names}
        return True

    async def reserve(self, job, packages, guard):
        packages = tuple(packages)
        while True:
            guard()
            occupied = await self.primary_uses(packages)
            guard()
            if occupied:
                raise PermissionError('主屏已打开作业中的应用；拒绝投屏')
            if self.try_reserve(job, packages):
                job['phase'] = 'display_slots_assigned'
                self.c.multiscreen_jobs.save(job)
                return
            if job.get('phase') != 'waiting_for_app_or_display':
                job['phase'] = 'waiting_for_app_or_display'
                self.c.multiscreen_jobs.save(job)
            await asyncio.sleep(2)

    async def primary_uses(self, packages):
        if not self.c.device.config.get('primary_display_bridge'):
            return False
        from .primary_display import bridge
        try:
            foreground = (await bridge(self.c.device, 'primary_info')).get('package')
            if foreground:
                self.primary_source = '显示 0 的无障碍前台窗口'
                return foreground in packages
        except RuntimeError:
            # Android may temporarily remove accessibility windows for display 0
            # when focus moves to another display. Consult display 0 only.
            pass
        activities = await self.c.device.shell('dumpsys', 'activity', 'activities')
        sections = re.split(r'(?m)^\s*Display #(\d+)[^\n]*', activities)
        primary = next((body for display,body in zip(sections[1::2],sections[2::2])
                        if display == '0'), None)
        if primary is None:
            raise RuntimeError('无法核对主屏应用，已停止分配或操作')
        resumed = re.findall(r'(?m)^\s*(?:mResumedActivity|topResumedActivity|ResumedActivity)\s*[:=][^\n]*?\s([\w.]+)/', primary)
        if resumed:
            self.primary_source = '活动列表中显示 0 的恢复记录'
            return any(package in resumed for package in packages)
        self.primary_source = '显示 0 查不到恢复记录，活动历史中包含此应用'
        return any(package + '/' in primary for package in packages)

    async def check_primary(self, package):
        if package and await self.primary_uses([package]):
            # Report only the package of the focused window on display 0. This read
            # explains the hold and cannot authorize an input or change its verdict.
            focus = '未读到'
            try:
                windows = await self.c.device.shell('dumpsys', 'window', 'displays')
                sections = re.split(r'(?m)^\s*Display: mDisplayId=(\d+)\b[^\n]*', windows)
                primary = next((part for ident,part in zip(sections[1::2], sections[2::2]) if ident == '0'), '')
                match = re.search(r'(?m)^\s*mCurrentFocus=Window\{[^\n}]*?\bu\d+ ([\w.]+)/', primary)
                if match:
                    focus = match[1]
            except RuntimeError:
                pass
            raise PermissionError(f'主屏占用保护：{self.primary_source}；显示 0 窗口焦点 {focus}，副屏已停止操作')

    def unreserve(self, job, packages=None):
        for package, (owner, _) in list(self.reservations.items()):
            if owner == job['id'] and (packages is None or package in packages):
                del self.reservations[package]
                job.get('assignments', {}).pop(package, None)


    def total(self):
        return len(self.owned)

    def owners(self, display):
        return self.owned.get(display)

    async def claim(self, job, kind, display, screen=None):
        if type(display) is not int or display <= 0:
            raise PermissionError('副屏作业不能分配主屏')
        limit = self.capacity(kind)
        mine = [d for d, owner in self.owned.items() if owner == job['id']]
        if len(mine) >= limit:
            raise PermissionError(f'本作业的{kind}副屏已达上限{limit}；先回收再开新屏')
        if display in self.owned and self.owned[display] != job['id']:
            raise PermissionError(f'副屏{display}已由其他作业占用；不抢占')
        if display not in self.owned and self.total() >= PUBLISH_SCREEN_TOTAL_MAX:
            raise PermissionError(f'副屏总数已达上限{PUBLISH_SCREEN_TOTAL_MAX}')
        self.owned[display] = job['id']
        self.registry.setdefault(job['id'], {})[display] = None
        if screen is not None:
            self.screens[display] = screen
        return display

    async def adopt(self, job, display, row):
        if self.owned.get(display) != job['id']:
            raise PermissionError('不能登记不属于本作业的副屏')
        screen = self.screens.get(display)
        package = getattr(screen, 'assigned_package', None)
        if not package and isinstance(getattr(screen, 'spec', None), dict):
            package = screen.spec.get('package')
        if package in job.get('assignments', {}):
            row.update(package=package, slot=job['assignments'][package])
        self.registry.setdefault(job['id'], {})[display] = row
        return row

    async def release(self, job, display, *, close=True):
        if self.owned.get(display) != job['id']:
            raise PermissionError('只能回收本作业占用的副屏')
        screen = self.screens.pop(display, None)
        self.owned.pop(display, None)
        rows = self.registry.get(job['id'], {})
        row = rows.pop(display, None)
        result = {'display': display, 'closed': False}
        if screen is not None and close:
            result = {'display': display, **(await screen.close() or {'closed': getattr(screen, 'closed_processes', False)})}
        result['registry_row'] = row
        result['remaining_owned'] = sorted(d for d, o in self.owned.items() if o == job['id'])
        return result

    async def release_all(self, job, *, close=True):
        results = []
        for display in sorted(d for d, o in self.owned.items() if o == job['id']):
            with contextlib.suppress(Exception):
                results.append(await self.release(job, display, close=close))
        return results

    def rows_for(self, job):
        return [row for row in self.registry.get(job['id'], {}).values() if row]

    def all_rows(self):
        return [row for job in self.registry.values() for row in job.values() if row]


class PublishGrants:
    """Independent publish authorization bound to one job, route, manuscript
    and account. Never shared between assistants, never transferred to another
    job, never usable as a fallback on the primary screen."""

    def __init__(self, console):
        self.c = console
        self.grants = {}

    def _validate(self, job, route, request):
        if route not in ROUTES:
            raise ValueError('platform 必须为 xhs 或 douyin')
        if not isinstance(job, dict) or not job.get('id'):
            raise PermissionError('发布授权必须绑定服务端已确认的副屏作业')
        if request.get('job_id') != job['id']:
            raise PermissionError('发布授权与作业ID不一致')
        if request.get('platform') != route:
            raise ValueError('发布授权与渠道不一致')
        account = request.get('account')
        if not isinstance(account, str) or not account.strip() or len(account) > 80:
            raise ValueError('account 必须为1至80字的账号标识')
        label = publish_account_label(device_config(self.c))
        if not label:
            raise PermissionError('未配置 publish_account_label；拒绝发布')
        if account.strip() != label:
            raise PermissionError('本渠道只授权已配置的发布账号；不切换账号')
        title = request.get('title', '')
        body = request.get('body')
        if not isinstance(title, str) or len(title) > TITLE_MAX:
            raise ValueError(f'title 最多{TITLE_MAX}字')
        if not isinstance(body, str) or not body.strip() or len(body) > BODY_MAX:
            raise ValueError(f'body 必须为1至{BODY_MAX}字')
        if not HASH_RE.match(str(request.get('manuscript_sha256', ''))):
            raise ValueError('manuscript_sha256 必须是正文/标题的 sha256 十六进制')
        expected = text_digest(json.dumps({'title': title, 'body': body}, sort_keys=True, ensure_ascii=False))
        if request['manuscript_sha256'] != expected:
            raise PermissionError('稿件哈希与本次正文/标题不一致；拒绝发布')
        materials = request.get('selected_materials')
        if not isinstance(materials, list) or not 1 <= len(materials) <= MATERIAL_MAX:
            raise ValueError(f'selected_materials 必须为1至{MATERIAL_MAX}项')
        seen = set()
        for item in materials:
            if not isinstance(item, dict) or set(item) - {'name', 'sha256', 'bytes'}:
                raise ValueError('selected_materials 每项只允许 name/sha256/bytes')
            name = item.get('name')
            if not isinstance(name, str) or not name.strip() or len(name) > 160 or '/' in name or '\\' in name:
                raise ValueError('素材名必须是本批文件名，不能是路径')
            if not HASH_RE.match(str(item.get('sha256', ''))):
                raise ValueError('素材必须提供 sha256')
            if item['sha256'] in seen:
                raise ValueError('本批素材重复；不静默去重')
            seen.add(item['sha256'])
            if 'bytes' in item and (type(item['bytes']) is not int or item['bytes'] <= 0):
                raise ValueError('素材 bytes 必须是正整数')
        actions = request.get('actions')
        if not isinstance(actions, list) or not 1 <= len(actions) <= 40:
            raise ValueError('actions 必须为1至40步')
        for step in actions:
            if not isinstance(step, dict) or step.get('action') not in ('click', 'text', 'wait'):
                raise ValueError('actions 只支持 click/text/wait')
        mode = request.get('mode', 'publish')
        if mode not in ('publish', 'draft'):
            raise ValueError('mode 必须为 publish 或 draft')
        return {'account': account.strip(), 'title': title, 'body': body,
                'materials': materials, 'actions': actions, 'mode': mode}

    def bind(self, job, task, agent, route, request, token):
        """Broker-only. The caller must already hold this task's live lease, so
        a grant cannot be minted by an unprivileged or forged caller."""
        checked = self._validate(job, route, request)
        if job.get('scope') != 'display' and self.c.queue.generation != job['generation']:
            raise PermissionError('副屏租约代际已变化；拒绝发布授权')
        if task['id'] != job['task_id'] or job.get('agent') != agent:
            raise PermissionError('发布授权必须属于当前租约任务')
        if self.c.queue.lease is None and job.get('scope') != 'display':
            raise PermissionError('没有有效租约；不能创建发布授权')
        key = request.get('grant_key')
        if not isinstance(key, str) or not 8 <= len(key) <= 100:
            raise ValueError('grant_key 必须为8至100字的唯一标识')
        material_ids = [f"{m['sha256']}:{m['name']}" for m in checked['materials']]
        record = {
            'id': secrets.token_hex(12),
            'grant_key': key,
            'job_id': job['id'],
            'task_id': task['id'],
            'agent': agent,
            'route': route,
            'platform': ROUTES[route]['package'],
            'account': checked['account'],
            'mode': checked['mode'],
            'manuscript_sha256': request['manuscript_sha256'],
            'body_sha256': text_digest(checked['body']),
            'title_sha256': text_digest(checked['title']),
            'material_set_sha256': digest(material_ids),
            'selected_materials': checked['materials'],
            'material_ids': material_ids,
            'actions_sha256': digest(checked['actions']),
            'display': None,
            'generation': job['generation'],
            'created_at': time.time(),
            'revoked_at': None,
            'used_send_key': None,
            'body': checked['body'],
            'title': checked['title'],
            'actions': checked['actions'],
        }
        existing = self.grants.get(key)
        if existing:
            comparable = ('job_id', 'route', 'account', 'manuscript_sha256',
                          'material_set_sha256', 'actions_sha256', 'mode')
            if any(existing[k] != record[k] for k in comparable):
                raise PermissionError('grant_key 已用于不同发布请求')
            return existing
        if any(g['job_id'] == job['id'] and g['route'] == route and not g['revoked_at']
               for g in self.grants.values()):
            raise PermissionError('本作业此渠道已有未撤销的发布授权；先撤销或复用它')
        self.grants[key] = record
        return record

    def get(self, key):
        grant = self.grants.get(key)
        if not grant or grant.get('revoked_at'):
            raise PermissionError('发布授权不存在或已撤销')
        return grant

    def attach(self, grant, job, display):
        if grant['job_id'] != job['id']:
            raise PermissionError('发布授权不属于本作业')
        if grant['display'] is not None and grant['display'] != display:
            raise PermissionError('发布授权已绑定其他副屏；不借用旧投递租约')
        if type(display) is not int or display <= 0:
            raise PermissionError('主屏不能作为发布后备屏')
        if self.c.multiscreen_jobs.displays.owners(display) != job['id']:
            raise PermissionError('目标副屏不属于本作业')
        grant['display'] = display
        return grant

    def revoke(self, key, reason):
        grant = self.grants.get(key)
        if not grant:
            raise PermissionError('发布授权不存在')
        grant['revoked_at'] = time.time()
        grant['revoke_reason'] = str(reason)[:200]
        return grant

    def revoke_for_job(self, job, reason):
        for grant in self.grants.values():
            if grant['job_id'] == job['id'] and not grant['revoked_at']:
                self.revoke(grant['grant_key'], reason)

    def revoke_route(self, job, route, reason):
        for grant in self.grants.values():
            if grant['job_id'] == job['id'] and grant['route'] == route and not grant['revoked_at']:
                self.revoke(grant['grant_key'], reason)

    def public(self, grant):
        return {k: v for k, v in grant.items()
                if k not in ('body', 'title', 'actions', 'selected_materials')}


class UnconfirmedAction(RuntimeError):
    pass


class PrimaryFence(PermissionError):
    pass


class PublishScreen:
    """One publish channel on one owned virtual display.

    Owns only its own resources: one scrcpy server process, one forward
    mapping, one decoder and one frame path. Reclaiming it never touches a
    sibling screen or another job's registry rows.
    """

    def __init__(self, backend, route, index):
        self.b = backend
        self.c = backend.c
        self.route = route
        self.index = index
        self.spec = ROUTES[route]
        self.transport = None
        self.display = None
        self.size = None
        self.framepath = None
        self.closed = False

    async def start(self):
        job = self.b.job
        self.transport = Screen(self.b, f'publish-{self.route}')
        try:
            await self.transport.start(primary_fence=self.check_primary_unchanged)
        except BaseException:
            await self.transport.close()
            raise
        self.display = self.transport.display
        self.size = getattr(self.transport, 'size', None)
        self.framepath = self.transport.framepath
        await self.c.multiscreen_jobs.displays.claim(job, 'publish', self.display, self)
        self.b.job.setdefault('displays', {})[self.route] = self.display
        row = {'id': self.display, 'route': self.route, 'app': self.spec['label'],
               'account': publish_account_label(device_config(self.c)) or '', 'step': '等待发布授权', 'status': '就绪'}
        callback = f"http://127.0.0.1:{self.b.reverse_port}/ms/{job['_viewer_token']}"
        row.update(viewer=f"{callback}/frame/{self.display}", human_url=f"{callback}/human/{self.display}")
        await self.c.multiscreen_jobs.displays.adopt(job, self.display, row)
        return row

    async def bridge(self, method, arg=None, **options):
        return await self.b.bridge(method, arg, display=self.display, **options)

    async def close(self):
        if self.closed:
            return {'display': self.display, 'closed': True, 'already': True}
        self.closed = True
        closed = False
        error = None
        try:
            if self.transport is not None:
                await self.transport.close()
            closed = bool(getattr(self.transport, 'closed_processes', False))
        except Exception as exc:
            error = str(exc)[:200]
        return {'display': self.display, 'closed': closed and error is None, 'error': error}

    async def status(self):
        state = await self.bridge('status')
        row = next((x for x in state.get('screens', []) if x.get('id') == self.display), None)
        if row is None:
            raise PermissionError('副屏已撤销；停止本屏输入')
        return state, row

    async def check_primary_unchanged(self, before=None):
        """Escapes are fenced throughout; unrelated foreground changes only at start/launch."""
        from .display_safety import foreground, primary_activities
        from .publish_gallery import ANDROID_PICKER_PACKAGES
        job = self.b.job
        packages = {self.spec['package'], *ANDROID_PICKER_PACKAGES,
                    *(ROUTES[r]['package'] for r in job.get('publish_routes', ()))}
        current = None
        stack_failure = None
        for _ in range(1 if before is not None else 3):
            try:
                stack = await primary_activities(self.c.device)
            except (RuntimeError, ValueError, OSError):
                stack_failure = '无法核对主屏活动栈'
                break
            if stack.packages & packages:
                stack_failure = '主屏活动栈存在发布应用或选图器'
                break
            try:
                current = await foreground(self.c.device, activities=stack)
                break
            except (RuntimeError, ValueError, OSError):
                if before is None:
                    await asyncio.sleep(.1)
        if current and current not in packages and (before is None or before == current):
            return current
        # A post-send fence holds all further input, without overwriting the
        # delivery ledger or invalidating a receipt already read on this display.
        if job.get('_pending_send') or job.get('_checked_work'):
            job['_post_send_primary_fence'] = True
        elif stack_failure or current is not None or before is not None:
            job['_primary_fence_failed'] = True
            job.setdefault('_held', set()).add(self.display)
        reason = stack_failure or '主屏前台出现发布应用/选图器，或启动窗口内变化、无法核对'
        raise PrimaryFence(reason + '；已停止副屏输入')

    async def ensure_live(self, job):
        self.b.guard()
        if not job.get('_pending_send'):
            await self.check_primary_unchanged()
        state, row = await self.status()
        if row.get('paused'):
            raise PermissionError('此副屏已被人工接管或手机端暂停；不推进')
        return state, row

    async def tree(self):
        tree = await self.bridge('tree', {'display': self.display})
        if not isinstance(tree.get('nodes'), list) or not tree.get('snapshot'):
            raise RuntimeError('缺少可访问性快照')
        return tree

    async def visible_text(self, tree):
        return ' '.join(str(n.get(k, '')) for n in tree['nodes'] if n.get('visible')
                        for k in ('text', 'description'))

    def scope_ok(self, node):
        package = node.get('package')
        return package == self.spec['package'] or package in self.b.launcher_packages

    async def launch(self, component):
        self.b.guard(display=self.display)
        await self.check_primary_unchanged()
        activities = await self.b.adb('shell', 'dumpsys', 'activity', 'activities')
        sections = re.split(r'(?m)^\s*Display #(\d+)[^\n]*', activities)
        package = component.split('/')[0]
        displays = {int(display): block for display, block in zip(sections[1::2], sections[2::2])}
        if self.display not in displays or any(package + '/' in block
                for display, block in displays.items() if display != self.display):
            raise PermissionError('此应用可能已在另一块屏运行，保留现有任务')
        if self.route == 'douyin' and package + '/' in displays[self.display]:
            tree = await self.tree()
            if any(n.get('visible') and n.get('package') == package for n in tree['nodes']):
                return '复用当前抖音窗口'
            raise PermissionError('此屏已有抖音任务，当前窗口无法确认；保留原编辑器')
        self.b.guard(1, display=self.display)
        primary = await self.check_primary_unchanged()
        flags = '0x10000000' if self.route == 'douyin' else '0x18000000'
        out = await self.b.adb('shell', 'am', 'start', '--display', str(self.display),
                               '-f', flags, '-n', component)
        atomic(self.b.folder / f'launch-{self.route}.json',
               {'at': time.time(), 'display': self.display, 'component': component, 'output': out})
        await asyncio.sleep(1.2)
        await self.check_primary_unchanged(primary)
        return out

    async def dispatch(self, action, node, value='', *, snapshot=None, before_dispatch=None):
        await self.check_primary_unchanged()
        self.b.guard(1, display=self.display)
        target = ({'node': node['node'], 'snapshot': snapshot} if snapshot else
                  {'target': {k: v for k, v in node.items() if k != 'node'}})
        options = {'before_dispatch': before_dispatch} if before_dispatch else {}
        ack = await self.bridge('action', {'display': self.display, **target,
                                           'action': action, 'value': value}, **options)
        if not ack.get('dispatched'):
            raise UnconfirmedAction('动作未被确认；先观察结果，不重放')
        return ack


class PublishBackend:
    """Lease-scoped backend for one publish job, under the same broker, the same
    parent lease and the same budget as every other multiscreen job."""

    def __init__(self, console, job, guard):
        self.c = console
        self.job = job
        self.guard = guard
        self.folder = console.state_dir / 'multiscreen' / job['id']
        self.folder.mkdir(parents=True, exist_ok=True)
        self.screens = []
        self.manifest = []
        self.routes = {}
        self.launcher_packages = set()
        self.launcher_components = {}
        from .publish_materials import MaterialImport
        self.materials = MaterialImport(self)
        self.entered = False
        self.reverse_port = None
        self.events = []
        job['_backend'] = self
        job['_viewer_token'] = secrets.token_urlsafe(32)
        job['displays'] = {}

    async def adb(self, *args, **options):
        self.guard()
        result = await self.c.device.adb('-s', self.c.device.serial, *args, **options)
        self.guard()
        return result

    async def bridge(self, method, arg=None, display=None, *, before_dispatch=None):
        if display is not None:
            owner = self.c.multiscreen_jobs.displays.owners(display)
            if owner != self.job['id']:
                raise PermissionError('该副屏不属于本作业；拒绝跨屏操作')
        argv = ['shell', 'content', 'call', '--uri', bridge_authority(device_config(self.c)),
                '--method', method]
        if arg is not None:
            argv += ['--arg', shlex.quote(json.dumps(arg, ensure_ascii=False))]
        argv += ['2>&1']
        options = {'before_dispatch': before_dispatch} if before_dispatch else {}
        raw = await self.adb(*argv, **options)
        prefix = 'Result: Bundle[{result='
        if not raw.startswith(prefix):
            if method == 'action' and raw.startswith('Result: Bundle[{error='):
                raise UnconfirmedAction(raw[:200])
            raise RuntimeError(raw[:200])
        return json.loads(raw[len(prefix):-2])

    async def publish_rows(self):
        """Merge-and-write the shared bridge registry inside the coordinator lock.

        Rules, identical for every writer (publish and the existing legacy
        manual backend):

        * the device registry is re-read inside the same lock that guards the
          write, so two writers cannot interleave a read and a write;
        * rows owned by another job, or by no known job at all (a legacy or
          primary-owned row), are copied through untouched;
        * if that read fails, this writer refuses to publish rather than
          replacing the whole table with only its own rows;
        * only this job's own rows are replaced, by display id.
        """
        job = self.job
        mine = {row['id']: row for row in self.c.multiscreen_jobs.displays.rows_for(job)}
        async with self.c.multiscreen_jobs.displays.lock:
            try:
                state = await self.bridge('status')
            except Exception as exc:
                raise RuntimeError(
                    '无法读取共享桥接注册表，已放弃本次登记以免覆盖其他作业的副屏行；稍后重试') from exc
            if not isinstance(state.get('screens'), list):
                raise RuntimeError('共享桥接注册表返回异常结构，已放弃本次登记')
            preserved = []
            for row in state['screens']:
                if row.get('id') in mine:
                    continue
                owner = self.c.multiscreen_jobs.displays.owners(row.get('id'))
                if owner == job['id']:
                    continue
                preserved.append(row)
            payload = preserved + [mine[key] for key in sorted(mine)]
            await self.bridge('publish', payload)
            job['screens'] = [{k: v for k, v in row.items() if k not in ('viewer', 'human_url')}
                              for row in mine.values()]
            self.c.multiscreen_jobs.save(job)
        return {'published': [row['id'] for row in payload],
                'preserved_foreign_rows': [row.get('id') for row in preserved]}

    async def set_row(self, screen, **fields):
        row = self.c.multiscreen_jobs.displays.registry.get(self.job['id'], {}).get(screen.display)
        if row:
            row.update(fields)
        await self.publish_rows()

    async def enter(self):
        job = self.job
        job['phase'] = 'enter_background'
        self.c.multiscreen_jobs.save(job)
        async with self.c.op:
            self.guard()
            device = self.c.device
            if not device.connected:
                raise PermissionError('手机未连接；请等待副屏恢复')
            if not device.config.get('primary_display_bridge'):
                raise PermissionError('启动发布副屏前须先配置主屏隔离组件')
            from .primary_display import ensure_bridge
            from .display_safety import wake_for_publish
            stop = await wake_for_publish(device, self.guard)
            if stop:
                if stop == 'phone_locked':
                    self.c.queue.event('发布暂停：手机已锁，请解锁后重新授权')
                    await self.c.activity.send('mopu-locked-' + str(int(time.time()) // 300), 'Mopu 发布暂停',
                                               '发布手机已锁屏，请解锁后重新授权。未点发布。')
                raise PermissionError(stop)
            await ensure_bridge(device, self.guard)
            self.entered = True
        job['phase'] = 'accessibility_ready'
        self.c.multiscreen_jobs.save(job)

    async def _catalog(self):
        catalog = await self.adb('shell', 'cmd', 'package', 'query-activities', '--brief',
                                 '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.LAUNCHER')
        installed = set(re.findall(r'^\s*([\w.$]+/[\w.$]+)\s*$', catalog, re.M))
        home = await self.adb('shell', 'cmd', 'package', 'resolve-activity', '--brief',
                              '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.HOME')
        self.launcher_packages = {line.strip().split('/')[0] for line in home.splitlines()
                                  if '/' in line and re.match(r'^[\w.]+/', line.strip())}
        self.launcher_components['home'] = re.findall(r'^\s*([\w.$]+/[\w.$]+)\s*$', home, re.M)
        all_apps = await self.adb('shell', 'cmd', 'package', 'query-activities', '--brief',
                                  '-a', 'android.intent.action.ALL_APPS')
        self.launcher_components['apps'] = re.findall(r'^\s*([\w.$]+/[\w.$]+)\s*$', all_apps, re.M)
        self.launcher_packages.update(c.split('/')[0] for c in self.launcher_components['apps'])
        return installed

    async def run(self):
        job = self.job
        routes = job['publish_routes']
        installed = await self._catalog()
        await self.enter()
        from .display_safety import foreground
        primary = await foreground(self.c.device)
        if primary in {ROUTES[r]['package'] for r in routes}:
            raise PermissionError('主屏已打开本渠道；拒绝分配发布副屏')
        await self.c.multiscreen_jobs.displays.reserve(job, [ROUTES[r]['package'] for r in routes], self.guard)
        await bind_callback(self)
        for index, route in enumerate(routes):
            component = next((c for c in ROUTES[route]['components'] if c in installed), None)
            if component is None:
                raise ValueError(f"{ROUTES[route]['label']} 的启动组件不在设备实际安装清单中；按渠道失败")
            screen = PublishScreen(self, route, index)
            self.screens.append(screen)
            self.routes[route] = {'screen': screen, 'component': component}
            await screen.start()
        await self.publish_rows()
        job['phase'] = 'ready'
        self.c.multiscreen_jobs.save(job)
        while True:
            self.guard()
            if job.get('_primary_fence_failed'):
                raise PermissionError('主屏前台变化；回收作业的全部副屏')
            for screen in self.screens:
                if screen.transport and screen.transport.video.done():
                    screen.transport.video.result()
            await asyncio.sleep(.5)

    def screen_for(self, route):
        if route not in self.routes:
            raise ValueError('本作业没有此渠道的副屏')
        return self.routes[route]['screen']

    async def open_route(self, route, mode):
        screen = self.screen_for(route)
        spec = ROUTES[route]
        proof = self.job.get('_approved_review', {})
        if self.job.get('_pending_send') or (proof.get('review_document_id')
                and mode != ('draft' if proof.get('intent') == 'preview' else 'publish')):
            raise PermissionError('已递交，或启动模式与发布证明不一致')
        if mode == 'publish':
            self.job.setdefault('_clean_start', set()).discard(route)
        await screen.ensure_live(self.job)
        app_version = await self.read_app_version(route)
        from .publish_recipes import recipe, popup, recipe_scope
        selected = recipe(route, app_version, self.c.state_dir / 'recipes')
        self.job.setdefault('_recipes', {})[route] = selected
        self.job.setdefault('_app_versions', {})[route] = app_version
        version_info = {'app_version':app_version, 'pairing_required':selected['app_version'] != app_version}
        try:
            await screen.launch(self.routes[route]['component'])
        except (RuntimeError, OSError, ValueError) as exc:
            return {'route':route, 'display':screen.display, 'blocked':str(exc)[:220], **version_info}
        tree = await screen.tree()
        if route == 'douyin':
            from .douyin_preview import RESUME_POPUP
            kind, target = popup(tree['nodes'], route)
            if kind == RESUME_POPUP:
                tree, stop, _ = await self.dismiss_douyin_resume(screen, tree, target)
                if stop:
                    return {'route':route, 'display':screen.display, 'blocked':stop,
                            **version_info, **xhs_editor.diagnostics(tree['nodes'])}
        if route == 'xhs':
            with recipe_scope(selected):
                kind, target = popup(tree['nodes'], route)
                if kind == xhs_editor.RESUME_POPUP:
                    tree, stop, _ = await self.dismiss_xhs_resume(screen, tree, target)
                    if stop:
                        return {'route':route, 'display':screen.display, 'blocked':stop,
                                **version_info, **xhs_editor.diagnostics(tree['nodes'])}
        if mode == 'publish':
            with recipe_scope(selected):
                tree, stop = await self.clean_previous_preview(screen, tree)
            if stop:
                return {'route':route, 'display':screen.display, 'blocked':stop,
                        **version_info, **xhs_editor.diagnostics(tree['nodes'])}
        text = await screen.visible_text(tree)
        if popup(tree['nodes'], route)[0] == 'unknown':
            return {'route':route, 'display':screen.display, 'blocked':'unknown_popup',
                    **version_info, **xhs_editor.diagnostics(tree['nodes'])}
        if PUBLISH_RISK.search(text):
            return {'route': route, 'display': screen.display, 'opened': True,
                    'blocked': 'captcha_or_risk', 'account_confirmed': False, **version_info}
        if mode == 'publish':
            self.job['_clean_start'].add(route)
        label = publish_account_label(device_config(self.c))
        account_confirmed = bool(label) and label in text
        return {'route': route, 'display': screen.display, 'opened': True,
                'account_confirmed': account_confirmed,
                'account_label': label or '', 'mode': mode, **version_info, 'tree_digest': tree['snapshot']}

    async def read_app_version(self, route):
        from .publish_recipes import version_name
        return version_name(await self.adb('shell', 'dumpsys', 'package', ROUTES[route]['package']))

    async def dismiss_douyin_resume(self, screen, tree, target):
        from .douyin_preview import RESUME_POPUP, resume_popup
        if target is None:
            return tree, 'douyin_resume_close_unconfirmed', False
        if self.job.get('_douyin_resume_close_attempted'):
            return tree, 'douyin_resume_dialog_persisted', False
        if PUBLISH_RISK.search(await screen.visible_text(tree)):
            return tree, 'captcha_or_risk', False
        # Consume the attempt before dispatch, including a lost acknowledgement.
        self.job['_douyin_resume_close_attempted'] = True
        try:
            await screen.dispatch('click', target, snapshot=tree['snapshot'])
        except UnconfirmedAction:
            return await screen.tree(), 'douyin_resume_close_unconfirmed', False
        await asyncio.sleep(.6)
        after = await screen.tree()
        stop = 'douyin_resume_dialog_persisted' if resume_popup(after['nodes'])[0] == RESUME_POPUP else None
        return after, stop, True

    async def _preview_back(self, screen):
        from .multiscreen_touch import dispatch

        await screen.check_primary_unchanged()
        self.guard(1, display=screen.display)
        await dispatch(self.c.multiscreen_jobs, self.job, screen.transport, 'back')

    @staticmethod
    def _own_nodes(screen, tree):
        return [n for n in tree['nodes'] if n.get('visible') and n.get('package') == screen.spec['package']]

    async def dismiss_xhs_resume(self, screen, tree, target):
        from .publish_recipes import popup, preview_home

        reason = 'xhs_resume_back_unconfirmed'
        if (screen.route != 'xhs' or target is None
                or popup(tree['nodes'], 'xhs') != (xhs_editor.RESUME_POPUP, target)):
            return tree, reason, False
        if self.job.get('_xhs_resume_back_attempted'):
            return tree, 'xhs_resume_dialog_persisted', False
        if self.job.get('_profile_grant') or self.job.get('_picked_media') or self.job.get('_compose'):
            return tree, 'xhs_resume_outside_startup', False
        if PUBLISH_RISK.search(await screen.visible_text(tree)):
            return tree, 'captcha_or_risk', False
        self.job['_xhs_resume_back_attempted'] = True
        exit_btn = xhs_editor.resume_exit_button(tree['nodes'])
        dispatched = False
        try:
            if exit_btn is not None:
                await screen.check_primary_unchanged()
                self.guard(1, display=screen.display)
                await screen.dispatch('click', exit_btn, snapshot=tree.get('snapshot'))
            else:
                await self._preview_back(screen)
            dispatched = True
        except (RuntimeError, OSError):
            pass  # Read before reporting even if the dismissal acknowledgement was lost.
        await asyncio.sleep(.8)
        after = await screen.tree()
        self.guard(display=screen.display)
        if not dispatched or after.get('control_epoch', 0) != tree.get('control_epoch', 0):
            return after, reason, dispatched
        kind, _ = popup(after['nodes'], 'xhs')
        if kind == xhs_editor.RESUME_POPUP:
            return after, 'xhs_resume_dialog_persisted', True
        if kind or not preview_home(after['nodes'], 'xhs') or PUBLISH_RISK.search(await screen.visible_text(after)):
            return after, 'xhs_resume_back_home_unconfirmed', True
        return after, None, True

    async def clean_previous_preview(self, screen, tree, *, require_home=False):
        """Only discard an unsaved preview we can identify. Never open/delete saved drafts."""
        from .publish_recipes import douyin_edit_next, douyin_submit, editor_surface, popup, preview_home

        route = screen.route
        marker = self.c.state_dir / f'last-preview-{route}.json'
        unconfirmed = 'previous_editor_cleanup_unconfirmed'
        nodes = self._own_nodes(screen, tree)
        submit = xhs_editor.submit_target(nodes) if route == 'xhs' else douyin_submit(nodes)
        caption_editor = (submit or route == 'xhs' and xhs_editor.capa_layout(nodes)) and any(
            n.get('editable') for n in nodes)
        modal, _ = popup(tree['nodes'], route)
        if modal:
            return tree, unconfirmed if require_home or caption_editor or modal in (
                'unknown', xhs_editor.RESUME_POPUP) else None
        if PUBLISH_RISK.search(await screen.visible_text(tree)):
            return tree, unconfirmed if caption_editor or require_home else None
        if preview_home(tree['nodes'], route):
            if marker.exists():
                atomic(marker, {})
            return tree, None
        if not caption_editor:
            if (require_home or editor_surface(tree['nodes'], route)
                    or any(str(n.get('text') or '').strip() in
                           ('继续编辑', '继续编辑作品吗？', '继续编辑作品吗?', '恢复草稿', '继续创作') for n in nodes)):
                return tree, unconfirmed
            return tree, None
        try:
            prior = json.loads(marker.read_text())
        except (OSError, ValueError):
            prior = {}
        fields = {text_digest(n['text']) for n in nodes if n.get('editable') and isinstance(n.get('text'), str)}
        if (not isinstance(prior, dict) or prior.get('app_version') != self.job['_app_versions'][route]
                or not prior.get('title_sha256') or not prior.get('body_sha256')
                or not {prior['title_sha256'], prior['body_sha256']}.issubset(fields)):
            return tree, unconfirmed

        def image_editor(frame):
            own = self._own_nodes(screen, frame)
            if route == 'xhs':
                return xhs_editor.image_editor(own)
            return (douyin_edit_next([n for n in own if n.get('enabled')]) is not None
                    and any(n.get('view') == ROUTES['douyin']['package'] + ':id/9_'
                            and n.get('description') == '返回' and n.get('enabled') and n.get('clickable')
                            for n in own))

        epoch = tree.get('control_epoch', 0)
        backed_from_images = discarded = False
        target = None
        # At most one Back from each identified editor and one explicit discard.
        # Transitional/unchanged frames get read again, never another input.
        for _ in range(3):
            try:
                if target is None:
                    await self._preview_back(screen)
                else:
                    await screen.dispatch('click', target, snapshot=tree['snapshot'])
            except (RuntimeError, OSError):
                return await screen.tree(), unconfirmed
            for _ in range(6):
                await asyncio.sleep(.35)
                tree = await screen.tree()
                self.guard(display=screen.display)
                if (tree.get('control_epoch', 0) != epoch
                        or PUBLISH_RISK.search(await screen.visible_text(tree))):
                    return tree, unconfirmed
                modal, target = popup(tree['nodes'], route, preview_cleanup=True)
                if modal:
                    if modal != 'preview_discard' or discarded:
                        return tree, unconfirmed
                    discarded = True
                    break
                if preview_home(tree['nodes'], route):
                    atomic(marker, {})
                    return tree, None
                if image_editor(tree) and not backed_from_images and not discarded:
                    backed_from_images = True
                    break
            else:
                return tree, unconfirmed
        return tree, unconfirmed

    async def reclaim(self, route):
        screen = self.screen_for(route)
        result = await self.c.multiscreen_jobs.displays.release(self.job, screen.display)
        await remove_display_rows(self, {screen.display})
        self.c.multiscreen_jobs.displays.unreserve(self.job, [ROUTES[route]['package']])
        self.routes.pop(route, None)
        self.screens = [s for s in self.screens if s is not screen]
        self.job.get('displays', {}).pop(route, None)
        with contextlib.suppress(Exception):
            await self.publish_rows()
        self.c.observations.invalidate(self.job['task_id'], screen.display)
        return result

    async def close(self):
        rows = []
        ids = {s.display for s in self.screens if self.c.multiscreen_jobs.displays.owners(s.display) == self.job['id']}
        for screen in list(self.screens):
            try:
                result = (await self.c.multiscreen_jobs.displays.release(self.job, screen.display)
                          if screen.display in ids else await screen.close())
                rows.append(result)
            except Exception as exc:
                rows.append({'display':screen.display,'closed':False,'error':str(exc)[:160]})
        self.screens = []
        errors = []
        try:
            await remove_display_rows(self, ids)
        except Exception as exc:
            errors.append('registry: ' + str(exc)[:120])
        try:
            cleanup = await self.materials.cleanup()
        except Exception as exc:
            cleanup = {'error':str(exc)[:160]}
        # Remove only the mapping this job created, and only after confirming it
        # is still listed; a sibling job's reverse port is never touched.
        if self.reverse_port and self.job.get('reverse_port') == self.reverse_port:
            with contextlib.suppress(Exception):
                owned = await self.c.device.adb('-s', self.c.device.serial, 'reverse', '--list')
                if f'tcp:{self.reverse_port}' in owned:
                    await self.c.device.adb('-s', self.c.device.serial, 'reverse', '--remove',
                                            f'tcp:{self.reverse_port}')
        remaining = None
        with contextlib.suppress(Exception):
            for _ in range(5):
                raw = await self.c.device.adb('-s', self.c.device.serial, 'shell', 'dumpsys', 'display')
                remaining = [int(x) for x in re.findall(r'^  Display (\d+):', raw, re.M)]
                if not any(r.get('display') in remaining for r in rows):
                    break
                await asyncio.sleep(.2)
        return {'closed_owned_transports': all(r.get('closed') for r in rows) if rows else True,
                'resources': rows, 'remaining_displays': remaining, 'registry_errors':errors, 'materials':cleanup,
                'display_absence_readback': bool(remaining) and 0 in remaining and not errors and not any(r.get('display') in remaining for r in rows),
                'background_mode': self.entered}

class PublishOps:
    """Typed operations for a publish job, dispatched by the broker only."""

    def __init__(self, manager):
        self.m = manager
        self.c = manager.c

    def job(self, job_id, task, agent):
        job = self.m.jobs.get(job_id)
        if not job or job.get('kind') != 'publish':
            raise ValueError('不是发布副屏作业')
        if job['task_id'] != task['id'] or job['agent'] != agent:
            raise PermissionError('不是当前任务的发布副屏作业')
        return job

    def grant_for(self, job, key):
        grant = self.m.grants.get(key)
        if grant['job_id'] != job['id'] or grant['task_id'] != job['task_id']:
            raise PermissionError('发布授权与作业不一致')
        return grant

    def _fresh_observation(self, screen, route, job, task, tool='publish_observe'):
        obs = self.c.observations.record(task['id'], self.c.queue.generation, tool)
        record = self.c.observations.records[obs['id']]
        record['display'] = screen.display
        record['route'] = route
        record['display_epoch'] = job.get('_display_epochs', {}).get(screen.display, 0)
        return obs, record

    async def open(self, payload, task, agent, token):
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        if route not in job['publish_routes']:
            raise ValueError('本作业没有此渠道的副屏')
        self.m.guard(job)
        result = await job['_backend'].open_route(route, payload.get('mode', 'publish'))
        if not job.get('_primary_fence_failed') and not result.get('blocked'):
            await job['_backend'].set_row(job['_backend'].screen_for(route), step='已打开渠道App', status='运行中')
        return result

    async def observe(self, payload, task, agent, token):
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        screen = job['_backend'].screen_for(route)
        self.m.guard(job)
        await screen.ensure_live(job)
        tree = await screen.tree()
        self.m.guard(job)
        obs, record = self._fresh_observation(screen, route, job, task)
        record['snapshot'] = tree['snapshot']
        record['phone_epoch'] = tree.get('control_epoch', 0)
        record['nodes'] = tree['nodes']
        from .publish_gallery import android_picker_package
        picker = android_picker_package(tree['nodes']) if job.get('_photo_picker_expected') else None
        return {'route': route, 'display': screen.display, 'observation': obs,
                'photo_picker': picker,
                'snapshot': tree['snapshot'], 'nodes': tree['nodes'],
                'frame_path': str(screen.framepath) if getattr(screen, 'framepath', None) else None,
                'visible_text': (await screen.visible_text(tree))[:2000]}

    async def step(self, payload, task, agent, token):
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        screen = job['_backend'].screen_for(route)
        mode = payload.get('mode', 'publish')
        self.m.guard(job)
        await screen.ensure_live(job)
        tree = await screen.tree()
        text = await screen.visible_text(tree)
        if PUBLISH_RISK.search(text):
            job.setdefault('_held', set()).add(screen.display)
            job['_human_epoch'] = job.get('_human_epoch', 0) + 1
            return {'route': route, 'display': screen.display, 'blocked': 'captcha_or_risk',
                    'dispatched': False}
        from .douyin_preview import RESUME_POPUP
        from .publish_recipes import popup
        popup_kind, popup_target = popup(tree['nodes'], route)
        action = payload.get('publish_action', payload.get('action'))
        if job.get('_pending_send'):
            raise PermissionError('已递交，仅允许按本次稿件核验结果')
        if action == 'launch':
            result = await job['_backend'].open_route(route, mode)
            return {**result, 'dispatched': True}
        if action == 'wait':
            return {'route': route, 'display': screen.display, 'dispatched': False, 'waited': True}
        if action == 'xhs_resume_back' or popup_kind == xhs_editor.RESUME_POPUP:
            if (action != 'xhs_resume_back' or popup_kind != xhs_editor.RESUME_POPUP
                    or popup_target is None or payload.get('send_key')
                    or payload.get('node') != popup_target['node']
                    or payload.get('observed_target') != popup_target
                    or payload.get('snapshot') != tree['snapshot']):
                raise PermissionError('小红书续编弹窗只允许对当前已确认的弹窗按系统返回')
            self.grant_for(job, payload.get('grant_key'))
            after, stop, dispatched = await job['_backend'].dismiss_xhs_resume(screen, tree, popup_target)
            return {'route': route, 'display': screen.display, 'snapshot': after['snapshot'],
                    'dispatched': dispatched, 'blocked': stop,
                    **(xhs_editor.diagnostics(after['nodes']) if stop else {})}
        if action not in ('click','text','scroll_forward','scroll_backward'):
            raise ValueError('未知副屏操作')
        index = payload.get('node')
        node = next((n for n in tree['nodes'] if n.get('node') == index), None)
        if not node or not node.get('visible') or not node.get('enabled') or node.get('password'):
            raise ValueError('目标不可操作；重新观察')
        if 'observed_target' in payload and payload['observed_target'] != node:
            raise ValueError('控件已经变化；请重新观察本副屏')
        if popup_kind == RESUME_POPUP:
            # Dedicated navigation allowlist entry, never an editor or send.
            if (action != 'click' or payload.get('send_key') or node != popup_target
                    or payload.get('observed_target') != node):
                raise PermissionError('抖音续编弹窗只允许关闭当前已确认的取消控件')
            self.grant_for(job, payload.get('grant_key'))
            after, stop, dispatched = await job['_backend'].dismiss_douyin_resume(screen, tree, node)
            return {'route':route, 'display':screen.display, 'snapshot':after['snapshot'],
                    'dispatched':dispatched, 'blocked':stop,
                    **(xhs_editor.diagnostics(after['nodes']) if stop else {})}
        if popup_kind == 'unknown' or (popup_kind and (action != 'click' or node != popup_target)):
            raise PermissionError('未知弹窗或未选中已知拒绝按钮；副屏停止输入')
        if node.get('package') != ROUTES[route]['package']:
            from .publish_session import approved_session
            ticket = approved_session(self.c.state_dir, job['_approved_review']) or {}
            if (action == 'click' and ticket.get('camera_once') is True
                    and payload.get('observed_target') == node and node == camera_once_target(route, tree['nodes'])):
                ack = await screen.dispatch('click', node)
                return {'route': route, 'display': screen.display, 'ack': ack, 'dispatched': True}
            from .publish_gallery import android_picker_package
            if (action == 'click' and job.get('_photo_picker_expected') and ticket.get('selected_photos') is True
                    and payload.get('observed_target') == node and node.get('package') == android_picker_package(tree['nodes'])):
                grant = self.grant_for(job,payload.get('grant_key'))
                names = [i['name'] for i in grant['selected_materials']]
                label = str(node.get('text') or node.get('description') or '').strip()
                if (job.get('_access_picked') == names and
                        re.fullmatch(r'(?:添加|完成|允许|确认)(?:\s*[（(]?\s*' + str(len(names)) + r'\s*[）)]?)?',label)):
                    ack = await screen.dispatch('click',node)
                    job.pop('_photo_picker_expected',None)
                    return {'route':route,'display':screen.display,'ack':ack,'dispatched':True}
            raise PermissionError('目标不属于本渠道App或本机启动器')
        label = ' '.join(str(node.get(k, '')) for k in ('text', 'description', 'view'))
        if route == 'douyin':
            from . import douyin_music as music
            view = node.get('view')
            if view in (music.PICKER, music.CHOOSE, music.QUICK):
                raise PermissionError('未识别的导航控件；不打开选音乐或快速发布')
            if view == music.DELETE or (view == music.NEXT and not PUBLISH_FORBIDDEN.search(label)):
                return await self._douyin_image_edit(job, screen, tree, node, payload, action)
            if (action == 'click' and music.is_image_editor(tree['nodes'])
                    and '下一步' in (node.get('text'), node.get('description'))):
                raise PermissionError('只允许当前图文编辑页的下一步容器')
        if PUBLISH_FORBIDDEN.search(label):
            raise PermissionError('目标超出发布渠道范围；不派发')
        if action in ('scroll_forward','scroll_backward'):
            grant = self.grant_for(job,payload.get('grant_key'))
            if (job.get('_profile_grant') != grant['grant_key'] or not node.get('scrollable')
                    or node.get('package') != screen.spec['package'] or payload.get('observed_target') != node):
                raise PermissionError('只滚动当前已核账号副屏上可见的列表')
            if route == 'xhs' and action == 'scroll_backward' and xhs_editor.capa_layout(tree['nodes']):
                return await self._reveal_xhs_editor(job, screen, grant, tree, node)
        field = payload.get('field')
        snapshot_bound = False
        if action == 'text':
            if route == 'xhs' and xhs_editor.capa_layout(tree['nodes']):
                grant = self.grant_for(job, payload.get('grant_key'))
                title, body = xhs_editor.editor_fields(tree['nodes'], self._xhs_title_view(job, screen, grant, tree))
                target = {'title': title, 'body': body}.get(field)
                if target != node or job.get('_profile_grant') != grant['grant_key']:
                    raise PermissionError('只填写已核账号的新版小红书标题或正文框')
                if field == 'title' and not str(node.get('view') or '').startswith(xhs_editor.XHS_ID):
                    return {'route': route, 'display': screen.display, 'dispatched': False,
                            'reason': 'xhs_editor_title_resource_unconfirmed',
                            **xhs_editor.diagnostics(tree['nodes'])}
                snapshot_bound = True
            elif route == 'douyin' and field in ('title','body'):
                from .publish_recipes import control
                editors = {'title': control(route,'et_title_editor'), 'body': control(route,'edt_content_editor')}
                if (field not in editors or node.get('view') != editors[field]
                        or not job.get('_profile_grant') or job['_profile_grant'] != payload.get('grant_key')):
                    raise PermissionError('只填写已核对账号的抖音图文标题和作品描述')
            if not node.get('editable'):
                raise ValueError('不是编辑框')
            value = payload.get('value')
            if not isinstance(value, str) or not value or len(value) > BODY_MAX:
                raise ValueError(f'value 必须为1至{BODY_MAX}字')
            if field == 'search':
                from .publish_recovery import owner_query
                names = {n.get(k) for n in tree['nodes'] if n.get('visible') and n.get('package') == screen.spec['package'] for k in ('text','description')}
                grant = self.grant_for(job, payload.get('grant_key'))
                if (not task.get('publish_reconciliation') or job.get('_profile_grant') != grant['grant_key']
                        or not owner_query(names) or value != grant['title']
                        or not re.search(r'搜索|search', label, re.I)):
                    raise PermissionError('只能在已核账号的作品管理搜索框查询定稿标题')
            elif field == 'body':
                grant = self.grant_for(job, payload.get('grant_key'))
                if text_digest(value) != grant['body_sha256']:
                    raise PermissionError('正文与发布授权中的稿件不一致；拒绝输入')
                if job.get('_pending_send'):
                    raise PermissionError('存在未核验的发布；先读回，不继续输入')
            elif field == 'title':
                grant = self.grant_for(job, payload.get('grant_key'))
                if text_digest(value) != grant['title_sha256']:
                    raise PermissionError('标题与发布授权中的稿件不一致；拒绝输入')
            else:
                raise ValueError('仅接受已审定的标题或正文')
        if route == 'xhs' and action == 'text' and field == 'body':
            from . import xhs_topics
            if xhs_topics.parts(value)[1]:
                if (node.get('view') != xhs_editor.XHS_ID + 'postNoteEditContentView' or node.get('package') != screen.spec['package']
                        or payload.get('observed_target') != node or job.get('_profile_grant') != grant['grant_key']):
                    raise PermissionError('请先核对小红书账号和正文框')
                epoch = tree.get('control_epoch', 0)
                async def topic_frame():
                    self.m.guard(job)
                    self.grant_for(job, grant['grant_key'])
                    await screen.ensure_live(job)
                    fresh = await screen.tree()
                    if (fresh.get('control_epoch', 0) != epoch or job.get('_pending_send')
                            or popup(fresh['nodes'], route)[0] or PUBLISH_RISK.search(await screen.visible_text(fresh))):
                        raise PermissionError('小红书话题选择中断，草稿待核')
                    return fresh
                async def topic_action(fresh, target, command, entry):
                    self.m.guard(job, 1, display=screen.display)
                    self.grant_for(job, grant['grant_key'])
                    await screen.dispatch(command, target, entry, snapshot=fresh['snapshot'])
                return await xhs_topics.select_topics(value, node, topic_frame, topic_action)
        scope_point = None
        if action == 'click':
            grant = self.grant_for(job, payload.get('grant_key'))
            labels={str(node.get(k) or '').strip() for k in ('text','description','view')}
            # Android may append the accessibility role to a control's name.
            # Normalize for submit detection as well as navigation.
            labels.add(re.sub(r'[，,]\s*按钮$', '', str(node.get('description') or '').strip()))
            if route == 'douyin' and labels.intersection({'我', '我的'}):
                from .publish_recipes import locate_profile_tab
                profile, reason = locate_profile_tab(tree['nodes'], route)
                if profile != node:
                    raise ValueError(reason or 'profile_tab_changed')
            from .publish_recipes import xhs_create_tab
            creator_tab = (route == 'xhs' and not payload.get('send_key')
                           and job.get('_profile_grant') == grant['grant_key']
                           and xhs_create_tab(tree['nodes']) == node)
            new_xhs = route == 'xhs' and xhs_editor.capa_layout(tree['nodes'])
            if route == 'xhs' and xhs_editor.daily_target(node, labels):
                raise PermissionError('发日常不属于图文发布；不派发')
            submit_label = bool(labels.intersection(PUBLISH_SEND_LABELS[route]))
            if payload.get('send_key') and not submit_label:
                raise ValueError('所选控件不是图文提交按钮')
            if not creator_tab and (submit_label or
                                    (new_xhs and node == xhs_editor.submit_target(tree['nodes']))):
                if mode == 'draft' or grant['mode'] == 'draft' or job.get('_approved_review', {}).get('intent') == 'preview':
                    raise PermissionError('草稿或预览任务不允许点击发布控件')
                if route == 'xhs' and xhs_editor.submit_target(tree['nodes']) != node:
                    raise ValueError('未确认小红书发笔记按钮；不派发')
                if route == 'douyin':
                    from .publish_recipes import douyin_submit
                    if douyin_submit(tree['nodes']) != node:
                        raise ValueError('只允许已确认的抖音图文提交控件')
                current = self._compose_from_tree(job, screen, route, grant, task, tree)
                if not current['preview_verified']:
                    raise PermissionError('本次提交前未能核对完整图文和图片条数量；禁止提交')
                return await self._send(job, screen, route, node, task, grant, payload,
                                        snapshot=tree['snapshot'])
            from .publish_recipes import recipe
            navigation=set(PUBLISH_NAV_LABELS[route])
            if route == 'xhs' and any(re.fullmatch(r'完成|下一步(?:\s*[（(]\s*[0-9]+\s*[）)])?', s) for s in labels):
                from .publish_gallery import xhs_album_header
                album_title, dropdown = xhs_album_header(tree['nodes'])
                if dropdown:
                    names = [item['name'] for item in grant['selected_materials']]
                    expected_album = (grant['grant_key'], screen.display, tree.get('control_epoch', 0), album_title)
                    if (payload.get('observed_target') != node or job.get('_profile_grant') != grant['grant_key']
                            or job.get('_xhs_album') != expected_album or job.get('_picked_media') != names
                            or job.get('_uncertain_photo_selection') or xhs_editor.album_next(tree['nodes'], len(names)) != node):
                        raise PermissionError('未核对本次小红书相册和选图顺序；不进入下一步')
                    navigation.update(labels - {''})
                    snapshot_bound = True
            if route == 'douyin' and payload.get('observed_target') == node:
                from .publish_gallery import douyin_album_next
                album = job.get('_douyin_album')
                if album and album[:3] == (grant['grant_key'], screen.display, tree.get('control_epoch', 0)):
                    names = [item['name'] for item in grant['selected_materials']]
                    if (job.get('_picked_media') == names and not job.get('_uncertain_photo_selection')
                            and douyin_album_next(tree['nodes'], album[3], len(names)) == node):
                        navigation.add(node['text'].strip())
                        job.pop('_douyin_music_editor', None)
            # Xiaohongshu's photo-location consent sheet: only its own refuse
            # button may be pressed, so the note proceeds without sharing location.
            known_refusal = bool(popup_kind and popup_target == node)
            if known_refusal:
                if payload.get('observed_target') != node:
                    raise PermissionError('已知弹窗关闭必须绑定当前控件')
                snapshot_bound = True
            selected_recipe = job.get('_recipes', {}).get(route) or recipe(route)
            for step in selected_recipe['steps']:
                if step['kind'] in ('click','pick','verify'):
                    navigation.update([step['label'],*step.get('fallbacks',())])
                if (step['key'] in ('profile','create','pick_images') and node.get('clickable')
                        and not node.get('editable') and payload.get('observed_target') == node
                        and node.get('view') in step.get('resource_ids', ())):
                    navigation.add(node['view'])

            recovery = task.get('publish_reconciliation')
            if recovery:
                from .publish_recovery import MANAGERS, PANES, PROFILE_MENU, author_history_target, own_work_thumbnail, tab_label
                labels.update(tab_label(label)[0] for label in tuple(labels))
                audit_navigation = {'我', '我的'}
                if job.get('_profile_grant') == grant['grant_key']:
                    names = {n.get(k) for n in tree['nodes'] if n.get('visible') and n.get('package') == screen.spec['package']
                             for k in ('text','description')}
                    thumbnail = (route == 'douyin' and payload.get('observed_target') == node
                                 and own_work_thumbnail(node, names, grant['account']))
                    if route == 'douyin' and payload.get('observed_target') == node:
                        from .publish_recovery import work_scope_point
                        scope_point = work_scope_point(node,names,screen.size)
                    if thumbnail or author_history_target(labels, names, grant['account']):
                        audit_navigation.update(labels - {''})
                    audit_navigation |= MANAGERS | PANES['works'] | PANES['review'] | PROFILE_MENU | {grant['title']}
                if payload.get('profile_menu'):
                    from .publish_recovery import owner_menu_target
                    if (job.get('_profile_grant') != grant['grant_key'] or payload.get('observed_target') != node
                            or not owner_menu_target(route,node,tree['nodes'],screen.size,screen.spec['package'],grant['account'])):
                        raise PermissionError('请从当前本人主页选择菜单图标')
                    audit_navigation.update(labels)
                navigation.update(audit_navigation)
                if (self.c.queue.stage(task)['max_deliveries'] == 0 or recovery['found']) and not labels.intersection(audit_navigation):
                    raise PermissionError(f'作品核对页未识别该入口 {label.strip()[:80]!r}')
            if not creator_tab and not known_refusal and not labels.intersection(navigation):
                raise PermissionError(f'未识别的导航控件 {label.strip()[:60]!r}；按渠道失败，不猜坐标')
        self.m.guard(job, 1, display=screen.display)
        if scope_point:
            # An Android virtual button may expose its name and bounds while
            # offering no accessibility click. Dispatch once on its own display.
            from .multiscreen_touch import dispatch
            await screen.check_primary_unchanged()
            ack = await dispatch(self.m, job, screen.transport, 'tap', scope_point)
        else:
            binding = {'snapshot': tree['snapshot']} if snapshot_bound else {}
            ack = await screen.dispatch(action, node, payload.get('value', '') if action == 'text' else '', **binding)
            if snapshot_bound and action == 'text' and field == 'title':
                job['_xhs_title_control'] = (grant['grant_key'], screen.display, tree.get('control_epoch', 0), node['view'])
        if (action == 'click' and task.get('publish_reconciliation', {}).get('found')
                and grant['title'] in labels and job.get('_profile_grant') == grant['grant_key']):
            job['_work_candidate'] = (screen.display, grant['grant_key'])
        if action == 'click' and '选择更多照片' in labels:
            job['_photo_picker_expected'] = True
            job['_access_picked'] = []
        await asyncio.sleep(.6)
        after = await screen.tree()
        if action == 'text' and field == 'search':
            from .publish_recovery import filled_search_target
            target = filled_search_target(node, after['nodes'], screen.spec['package'], grant['title'])
            if target is None:
                raise ValueError('已输入定稿标题，搜索框已变化；请观察结果')
            await screen.dispatch('ime_enter', target)
            job['_owner_query'] = (screen.display, grant['grant_key'], grant['title'])
            after = await screen.tree()
        self.m.guard(job)
        obs, record = self._fresh_observation(screen, route, job, task)
        record['snapshot'] = after['snapshot']
        record['phone_epoch'] = after.get('control_epoch', 0)
        record['nodes'] = after['nodes']
        return {'route': route, 'display': screen.display, 'dispatched': True, 'ack': ack,
                'observation': obs, 'snapshot': after['snapshot'],
                'visible_text': (await screen.visible_text(after))[:2000]}

    @staticmethod
    def _douyin_music_scope(screen, grant, tree):
        return grant['grant_key'], screen.display, tree.get('control_epoch', 0)

    async def _douyin_image_edit(self, job, screen, tree, node, payload, action):
        from . import douyin_music as music
        from .publish_recipes import douyin_edit_next, popup
        grant = self.grant_for(job, payload.get('grant_key'))
        names = [item['name'] for item in grant['selected_materials']]
        if (action != 'click' or payload.get('send_key') or payload.get('observed_target') != node
                or job.get('_profile_grant') != grant['grant_key'] or not names
                or job.get('_picked_media') != names or job.get('_uncertain_photo_selection')):
            raise PermissionError('未识别的导航控件；需要当前抖音图文编辑页目标和已核选图')

        result = {'route': 'douyin', 'display': screen.display, 'dispatched': False}
        scope = self._douyin_music_scope(screen, grant, tree)
        status, target = music.edit_music(tree['nodes'])
        if node.get('view') == music.DELETE:
            if job.get('_douyin_music_attempted'):
                return {**result, 'blocked': music.UNCONFIRMED}
            if status != 'present' or target != node:
                return {**result, 'blocked': music.AMBIGUOUS if status == 'ambiguous' else music.UNCONFIRMED}
            job.pop('_douyin_music_editor', None)
            self.m.guard(job, 1, display=screen.display)
            # A lost acknowledgement or readback must never authorize a second deletion.
            job['_douyin_music_attempted'] = True
            try:
                try:
                    await screen.dispatch('click', target, snapshot=tree['snapshot'])
                except UnconfirmedAction as exc:
                    # Bridge.java throws 'stale observation' strictly before performAction.
                    # On multi-image carousels, slide buttons (`图片1..N`) toggle checked
                    # faster than one ADB roundtrip; allow one target-matched click only if
                    # every other node in the editor stayed identical and no popup appeared.
                    if 'stale observation' not in str(exc):
                        raise
                    fresh = await screen.tree()
                    self.m.guard(job)
                    fresh_status, fresh_target = music.edit_music(fresh['nodes'])
                    if (self._douyin_music_scope(screen, grant, fresh) != scope
                            or popup(fresh['nodes'], 'douyin')[0]
                            or PUBLISH_RISK.search(await screen.visible_text(fresh))
                            or fresh_status != 'present' or fresh_target != target
                            or not music.only_slide_indicator_changed(tree['nodes'], fresh['nodes'])):
                        raise
                    await screen.dispatch('click', fresh_target)
                result['dispatched'] = True
                # The device-a needs more than 0.6 s (and up to ~5 s on 6-image decks)
                # to swap the delete control for "选择音乐". Re-read only; never click twice.
                for _ in range(12):
                    await asyncio.sleep(.5)
                    after = await screen.tree()
                    self.m.guard(job)
                    if music.edit_music(after['nodes'])[0] == 'absent':
                        break
            except (RuntimeError, OSError):
                return {**result, 'blocked': music.UNCONFIRMED}
            if (self._douyin_music_scope(screen, grant, after) != scope
                    or popup(after['nodes'], 'douyin')[0]
                    or PUBLISH_RISK.search(await screen.visible_text(after))
                    or music.edit_music(after['nodes'])[0] != 'absent'):
                return {**result, 'blocked': music.UNCONFIRMED}
            job['_douyin_music_removed'] = scope
            return {**result, 'music_removed': True}

        own = [n for n in tree['nodes'] if n.get('package') == screen.spec['package']
               and n.get('visible') and n.get('enabled')]
        if douyin_edit_next(own) != node:
            raise PermissionError('未识别的导航控件；只允许当前图文编辑页的下一步')
        if (status != 'absent' or job.get('_douyin_music_attempted')
                and job.get('_douyin_music_removed') != scope):
            return {**result, 'blocked': music.AMBIGUOUS if status == 'ambiguous' else music.UNCONFIRMED}
        self.m.guard(job, 1, display=screen.display)
        try:
            ack = await screen.dispatch('click', node, snapshot=tree['snapshot'])
        except UnconfirmedAction as exc:
            if 'stale observation' not in str(exc):
                raise
            fresh = await screen.tree()
            self.m.guard(job)
            fresh_own = [n for n in fresh['nodes'] if n.get('package') == screen.spec['package']
                         and n.get('visible') and n.get('enabled')]
            fresh_status, _ = music.edit_music(fresh['nodes'])
            if (self._douyin_music_scope(screen, grant, fresh) != scope
                    or popup(fresh['nodes'], 'douyin')[0]
                    or PUBLISH_RISK.search(await screen.visible_text(fresh))
                    or fresh_status != 'absent'
                    or douyin_edit_next(fresh_own) != node
                    or not music.only_slide_indicator_changed(tree['nodes'], fresh['nodes'])):
                raise
            ack = await screen.dispatch('click', node)
        job['_douyin_music_editor'] = scope
        await asyncio.sleep(.6)
        return {**result, 'dispatched': True, 'ack': ack}

    @staticmethod
    def _xhs_title_view(job, screen, grant, tree):
        state = job.get('_xhs_title_control')
        if state and state[:3] == (grant['grant_key'], screen.display, tree.get('control_epoch', 0)):
            return state[3]
        return None

    async def _reveal_xhs_editor(self, job, screen, grant, tree, node):
        from .publish_gallery import UNCONFIRMED_ACTION
        nodes = tree['nodes']
        route = {'route': 'xhs', 'display': screen.display}
        if xhs_editor.outer_scroll(nodes) != node:
            return {**route, 'dispatched': False, 'verified': False,
                    'reason': 'xhs_editor_outer_scroll_required', **xhs_editor.diagnostics(nodes)}
        before = xhs_editor.reveal_evidence(nodes, self._xhs_title_view(job, screen, grant, tree))
        if all(before):
            return {**route, 'dispatched': False, 'verified': True}
        self.m.guard(job, 1, display=screen.display)
        ack = None
        try:
            ack = await screen.dispatch('scroll_backward', node, snapshot=tree['snapshot'])
        except RuntimeError as exc:
            if str(exc) != UNCONFIRMED_ACTION:
                raise
        # One input only, even on a negative ACK. The editor controls, not an
        # arbitrary tree change or the accessibility action's ACK, are proof.
        for _ in range(3):
            await asyncio.sleep(.2)
            self.m.guard(job)
            new_tree = await screen.tree()
            nodes = new_tree['nodes']
            if new_tree.get('control_epoch', 0) != tree.get('control_epoch', 0):
                break
            after = xhs_editor.reveal_evidence(nodes, self._xhs_title_view(job, screen, grant, new_tree))
            if any(new and not old for old, new in zip(before, after)):
                return {**route, 'dispatched': ack is not None, 'verified': True,
                        'title_control_visible': after[0], 'photo_strip_visible': after[1]}
        return {**route, 'dispatched': ack is not None, 'verified': False,
                'reason': 'xhs_editor_scroll_did_not_reveal_controls', **xhs_editor.diagnostics(nodes)}

    async def _send(self, job, screen, route, node, task, grant, payload, *, snapshot=None):
        """The single outgoing action: one grant, one key, one dispatch, ever."""
        if grant['mode'] == 'draft' or job.get('_approved_review', {}).get('intent') == 'preview':
            raise PermissionError('草稿或预览任务不允许点击发布控件')
        if grant.get('revoked_at'):
            raise PermissionError('发布授权已撤销')
        if grant['display'] != screen.display:
            raise PermissionError('发布授权未绑定此副屏')
        if job.get('_pending_send'):
            raise PermissionError('存在未核验的发布；先读回确认，不重复发送')
        # A grant is not proof the manuscript reached the app. Submitting
        # requires a verified import ledger for this exact material set and a
        # body/title readback matching the authorized manuscript.
        importer = job['_backend'].materials
        ledger = list(importer.data.get('imports', {}).get(route, {}).values())
        importer.verify_set(route, grant, ledger)
        compose = job.get('_compose') or {}
        if compose.get('route') != route or compose.get('grant_key') != grant['grant_key']:
            raise PermissionError('尚未确认本屏正文与标题；先写入并读回后再提交')
        if compose.get('body_sha256') != grant['body_sha256']:
            raise PermissionError('正文读回与授权稿件不一致；禁止提交')
        if grant['title'] and compose.get('title_sha256') != grant['title_sha256']:
            raise PermissionError('标题读回与授权稿件不一致；禁止提交')
        key = payload.get('send_key')
        if not isinstance(key, str) or not 8 <= len(key) <= 100:
            raise ValueError('send_key 必须为8至100字的稳定键')
        if job.get('_profile_grant') != grant['grant_key']:
            raise PermissionError('未核对本次发布帐号')
        proof = job.get('_approved_review', {})
        expected_key = f"{route}-{proof.get('version_id')}-{proof.get('job_id')}"[:100]
        if key != expected_key or grant.get('used_send_key'):
            raise PermissionError('本次确认只允许提交一次')
        if not compose.get('preview_verified'):
            raise PermissionError('发布前必须核对完整图文预览')
        if proof.get('expires_at') is not None and proof['expires_at'] <= time.time():
            raise PermissionError('本次发布授权已到期')
        from .publish_policy import authorized_to_send
        if not authorized_to_send(self.c.state_dir, getattr(getattr(self.c, 'device', None), 'config', {}), route, proof, job.get('_profile_account_id')):
            raise PermissionError('此稿不在本次允许发送的任务中')
        recovery = task.get('publish_reconciliation')
        if recovery:
            stage = self.c.queue.stage(task)
            if (recovery['stage'] != stage['id'] or recovery['found']
                    or recovery.get('verified_job') != job['id']
                    or recovery.get('verified_display') != screen.display
                    or set(recovery['panes']) != {'works','review'}
                    or task.get('pending_delivery') or task.get('deliveries')):
                raise PermissionError('先在本副屏核对本人作品及审核中两栏')
        if proof.get('review_document_id') and route not in job.get('_clean_start', set()):
            raise PermissionError('正式发布未通过编辑页残留检查')
        from .publish_recipes import recipe
        expected_version = job.get('_app_versions', {}).get(route)
        if not expected_version or job.get('_recipes', {}).get(route, {}).get('app_version') != expected_version:
            raise PermissionError('此 App 版本尚未通过零发送预览配对')
        actual = await job['_backend'].read_app_version(route)
        if actual != expected_version or recipe(route, actual, self.c.state_dir / 'recipes')['app_version'] != actual:
            raise PermissionError('App 版本已变化；禁止发送')
        def begin_dispatch():
            # Runs under the device's ADB lock, after preflight and immediately
            # before process creation. Once issued, a lost ack is not retried.
            self.m.guard(job, display=screen.display)
            if grant.get('revoked_at') or grant.get('used_send_key'):
                raise PermissionError('发布授权已撤销或已使用')
            self.c.queue.begin_delivery(task, key, screen.display)
            job['_pending_send'] = {'key': key, 'route': route, 'display': screen.display,
                                    'grant_key': grant['grant_key'], 'at': time.time()}
            grant['used_send_key'] = key

        self.m.guard(job, 1, display=screen.display)
        ack = await screen.dispatch('click', node, '', snapshot=snapshot, before_dispatch=begin_dispatch)
        state = task.get('deliveries', [])[-1]
        await asyncio.sleep(.6)
        return {'route': route, 'display': screen.display, 'dispatched': True, 'ack': ack,
                'pending_delivery': key, 'delivery': state}

    async def verify_work(self, payload, task, agent, token):
        from .publish_worker import _own_work_url
        from .publish_recipes import locate, locate_profile_tab
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        screen = job['_backend'].screen_for(route)
        grant = self.grant_for(job, payload.get('grant_key'))
        pending = job.get('_pending_send') or {}
        if pending.get('display') != screen.display or pending.get('grant_key') != grant['grant_key']:
            recovery = task.get('publish_reconciliation') or {}
            if (not recovery.get('found') or recovery.get('verified_job') != job['id']
                    or job.get('_profile_grant') != grant['grant_key']):
                raise PermissionError('只能核验本屏已查到或刚提交的作品')
        self.m.guard(job)
        await screen.ensure_live(job)
        from .publish_recipes import popup, recipe, douyin_submit
        fenced = job.get('_post_send_primary_fence')
        if pending and not fenced:
            try:
                await screen.check_primary_unchanged()
            except PrimaryFence:
                fenced = True
        tree = await screen.tree()
        kind, refusal = popup(tree['nodes'], route, post_send=bool(pending))
        if kind:
            if fenced:
                return {'status': 'post_send_blocked_by_primary_fence'}
            dismissed = job.setdefault('_post_send_dismissed', set())
            if not pending or not refusal or kind in dismissed or len(dismissed) >= 3:
                return {'status': 'post_send_blocked_by_popup', 'popup': kind}
            dismissed.add(kind)
            try:
                await screen.dispatch('click', refusal, snapshot=tree['snapshot'])
            except PrimaryFence:
                return {'status': 'post_send_blocked_by_primary_fence'}
            except UnconfirmedAction:
                return {'status': 'post_send_blocked_by_popup', 'popup': kind}
            return {'status': 'post_send_popup_dismissed'}

        nodes = [n for n in tree['nodes'] if n.get('visible') and n.get('package') == ROUTES[route]['package']]
        labels = {str(n.get(k) or '').strip() for n in nodes for k in ('text','description')}
        title = grant['title']
        plan = job.get('_recipes', {}).get(route) or recipe(route)
        work_step = plan['steps'][-1]
        managers = (work_step['label'], *work_step.get('fallbacks', ())) + ('内容管理',)
        expected = job.get('_profile_account_id')
        profile = (grant['account'] in labels and
                   bool(labels.intersection({'编辑资料', '编辑主页', '编辑个人资料'})) and
                   (not expected or profile_header_matches(nodes, route, grant['account'], expected, plan)))
        states = labels.intersection({'审核中','已发布','审核通过','审核不通过','仅自己可见','发布失败','已公开'})
        state = next(iter(states)) if len(states) == 1 else None
        detail = (job.get('_work_candidate') == (screen.display, grant['grant_key'])
                  and title in labels and grant['account'] in labels and not profile
                  and not labels.intersection(managers))
        if detail and state:
            if state not in ('已公开','已发布','审核通过'):
                observation, record = self._fresh_observation(screen, route, job, task, 'publish_readback')
                record['snapshot'] = tree['snapshot']
                return {'review_state':state, 'observation_id':observation['id'], 'display':screen.display}
            url = _own_work_url(' '.join(labels), route)
            if url:
                job['_checked_work'] = [title, grant['account'], state, url]
                if not pending:
                    observation, record = self._fresh_observation(screen, route, job, task, 'publish_readback')
                    record['snapshot'] = tree['snapshot']
                    return {'url':url, 'display':screen.display, 'observation_id':observation['id']}
                result = await self.readback({**payload, 'verdict':'published', 'evidence':job['_checked_work']},
                                             task, agent, token)
                return {'url':url, 'display':screen.display, 'observation_id':result['observation']['id']}
        if fenced:
            return {'status': 'post_send_blocked_by_primary_fence'}
        # Choose a fresh step every poll. The candidate proves lineage of a
        # possible detail page; it never advances navigation on an input ack.
        is_work = False
        if profile:
            job['_verify_profile_seen'] = (screen.display, grant['grant_key'])
            target = locate(nodes, {'label':managers[0],'fallbacks':managers[1:]})
        elif (job.get('_verify_profile_seen') == (screen.display, grant['grant_key'])
                and labels.intersection(managers)):
            target = locate(nodes, {'label':title})
            is_work = True
        else:
            target, _ = locate_profile_tab(nodes, route)
        submit = xhs_editor.submit_target(nodes) if route == 'xhs' else douyin_submit(nodes)
        if target is not None and target != submit:
            target_labels = {str(target.get(k) or '').strip() for k in ('text','description')}
            if (target_labels.intersection(PUBLISH_SEND_LABELS[route]) or
                    PUBLISH_FORBIDDEN.search(' '.join(target_labels)) or target.get('editable')):
                return {}
            if is_work:
                job['_work_candidate'] = (screen.display, grant['grant_key'])
            try:
                await screen.dispatch('click', target, snapshot=tree['snapshot'])
            except PrimaryFence:
                return {'status': 'post_send_blocked_by_primary_fence'}
            except UnconfirmedAction:
                pass  # The next read decides whether this navigation landed.
        return {}

    async def readback(self, payload, task, agent, token):
        """Fresh post-send readback from the sending display only."""
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        screen = job['_backend'].screen_for(route)
        pending = job.get('_pending_send') or {}
        if pending.get('display') != screen.display:
            raise PermissionError('读回必须来自发送所用的同一副屏')
        self.m.guard(job)
        tree = await screen.tree()
        text = await screen.visible_text(tree)
        verdict = payload.get('verdict')
        if verdict not in ('published', 'unknown'):
            raise ValueError('verdict 必须为 published/unknown')
        evidence = payload.get('evidence')
        if not isinstance(evidence, list) or not evidence or len(evidence) > 10 or any(
                not isinstance(e, str) or not e.strip() or len(e) > 500 for e in evidence):
            raise ValueError('evidence 必须为1至10条本屏可见文字')
        if verdict == 'published' and (not job.get('_checked_work') or evidence != job['_checked_work']):
            raise PermissionError('需从本人作品管理核实本稿和链接')
        if verdict == 'published' and any(e not in text for e in evidence):
            raise ValueError('证据未在本屏可访问性文本中出现；拒绝标记已发布')
        obs, record = self._fresh_observation(screen, route, job, task, 'publish_readback')
        record['snapshot'] = tree['snapshot']
        record['phone_epoch'] = tree.get('control_epoch', 0)
        record['nodes'] = tree['nodes']
        checks = [{'criterion': f'publish readback {route}', 'observed': ' | '.join(evidence)[:2000],
                   'observation_id': obs['id'], 'passed': verdict == 'published'}]
        receipt = self.c.observations.receipt(task['id'], self.c.queue.generation, checks, [])
        if verdict == 'published' and pending.get('key'):
            self.c.queue.confirm_delivery(task, pending['key'], 'delivered', receipt, publish_readback=True)
            job.pop('_pending_send', None)
        return {'route': route, 'display': screen.display, 'verdict': verdict,
                'evidence': evidence, 'observation': obs, 'receipt': receipt,
                'visible_text': text[:2000]}

    async def reclaim(self, payload, task, agent, token):
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        self.m.guard(job)
        if job.get('_pending_send') and payload.get('force') is not True:
            raise PermissionError('存在未核验的发布；先读回，或明确 force=true 回收')
        result = await job['_backend'].reclaim(route)
        self.m.grants.revoke_route(job, route, '单屏已回收')
        return result

    async def close(self, payload, task, agent, token):
        job = self.job(payload.get('job_id'), task, agent)
        self.m.guard(job)
        job['status'] = 'stopping'
        self.m.grants.revoke_for_job(job, '会话已结束；当前批准立即失效')
        stage = self.c.queue.stage(task)
        if stage and stage.get('state') in ('active','approved'):
            if task.get('pending_delivery') or not (task.get('preview_receipt') or task.get('deliveries')):
                self.c.queue.stop_for_review(task, '发布会话已离开；旧审批阶段立即失效')
            else:
                stage.update(state='closed', closed_at=time.time())
            self.c.queue.save()
        if job.get('_worker'):
            job['_worker'].cancel()
            await asyncio.gather(job['_worker'], return_exceptions=True)
        return self.m.public(job)

    async def cleanup_preview(self, payload, task, agent, token):
        from .publish_recipes import recipe_scope
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        receipt = task.get('preview_receipt') or {}
        if (job.get('_approved_review', {}).get('intent') != 'preview' or not receipt.get('preview_verified')
                or job.get('_pending_send') or task.get('pending_delivery') or task.get('deliveries')):
            raise PermissionError('仅清理本次零发送预览的未保存编辑页')
        backend = job['_backend']
        screen = backend.screen_for(route)
        if (receipt.get('route') != route or receipt.get('display') != screen.display
                or receipt.get('grant_key') != payload.get('grant_key') or not receipt.get('observation_id')
                or receipt['observation_id'] != (job.get('_compose') or {}).get('observation_id')):
            raise PermissionError('清理必须使用本次预览读回的副屏和授权')
        previous = job.setdefault('_preview_cleanup', {})
        if route in previous:
            return previous[route]
        previous[route] = {'cleaned': False, 'reason': 'previous_editor_cleanup_unconfirmed'}
        await screen.ensure_live(job)
        tree = await screen.tree()
        if tree.get('control_epoch', 0) != receipt.get('control_epoch', 0):
            return previous[route]
        with recipe_scope(job.get('_recipes', {}).get(route)):
            tree, stop = await backend.clean_previous_preview(screen, tree, require_home=True)
        previous[route] = {'cleaned':not stop, 'reason':stop,
                           **(xhs_editor.diagnostics(tree['nodes']) if stop else {})}
        return previous[route]

    async def import_materials(self, payload, task, agent, token):
        """Actually move this batch's images into the target app's picker.

        A grant records intent; this performs the import and verifies every
        material by size and SHA256 on the phone before anything may submit.
        """
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        screen = job['_backend'].screen_for(route)
        grant = self.grant_for(job, payload.get('grant_key'))
        if job.get('_pending_send'):
            raise PermissionError('已递交，仅允许核验，不导入素材')
        self.m.grants.attach(grant, job, screen.display)
        self.m.guard(job)
        ledger = await job['_backend'].materials.ensure_set(route, grant)
        await job['_backend'].set_row(screen, step=f"已导入{ledger['imported']}个素材", status='运行中')
        return ledger

    async def review_back(self, payload, task, agent, token):
        from .multiscreen_touch import dispatch
        job = self.job(payload.get('job_id'), task, agent)
        grant = self.grant_for(job, payload.get('grant_key'))
        screen = job['_backend'].screen_for(grant['route'])
        if (not task.get('publish_reconciliation') or job.get('_profile_grant') != grant['grant_key']
                or job.get('_pending_send') or task.get('pending_delivery')):
            raise PermissionError('只有核对本账号作品时可以返回')
        await screen.ensure_live(job)
        await screen.check_primary_unchanged()
        self.m.guard(job, 1, display=screen.display)
        return await dispatch(self.m, job, screen.transport, 'back')

    async def inspect_works(self, payload, task, agent, token):
        from .publish_recovery import classify_list
        job = self.job(payload.get('job_id'), task, agent)
        grant = self.grant_for(job, payload.get('grant_key'))
        screen = job['_backend'].screen_for(grant['route'])
        recovery = task.get('publish_reconciliation')
        stage = self.c.queue.stage(task)
        if not recovery or recovery['stage'] != stage['id'] or job.get('_profile_grant') != grant['grant_key']:
            raise PermissionError('请先在本次续接副屏核对本人账号')
        self.m.guard(job, display=screen.display)
        await screen.ensure_live(job)
        tree = await screen.tree()
        self.m.guard(job, display=screen.display)
        nodes = [n for n in tree['nodes'] if n.get('package') == screen.spec['package']]
        query = (screen.display, grant['grant_key'], grant['title'])
        pane, result = classify_list(nodes, grant['title'], grant['account'],
                                     submitted_owner_query=grant['route'] == 'xhs' and job.get('_owner_query') == query)
        if recovery.get('verified_job') != job['id']:
            recovery.update(panes={}, verified_job=job['id'], verified_display=screen.display)
        if result == 'found':
            recovery['found'] = True
            recovery['match'] = {'pane':pane, 'snapshot':tree['snapshot'], 'time':time.time()}
        if pane:
            recovery['panes'].pop(pane, None)
            if result == 'absent':
                recovery['panes'][pane] = {'snapshot':tree['snapshot'], 'time':time.time()}
        clear = (set(recovery['panes']) == {'works','review'} and not recovery['found']
                 and not task.get('deliveries') and not task.get('pending_delivery'))
        stage['max_deliveries'] = 1 if clear else 0
        self.c.queue.save()
        return {'pane':pane,'result':result,'may_submit':clear,'display':screen.display}

    async def check_profile(self, payload, task, agent, token):
        job=self.job(payload.get('job_id'),task,agent)
        route=payload.get('platform')
        grant=self.grant_for(job,payload.get('grant_key'))
        screen=job['_backend'].screen_for(route)
        job.pop('_profile_grant', None)
        job.pop('_profile_account_id', None)
        self.m.guard(job, display=screen.display)
        await screen.ensure_live(job)
        tree=await screen.tree()
        self.m.guard(job, display=screen.display)
        nodes = [n for n in tree['nodes'] if n.get('visible') and n.get('package') == screen.spec['package']]
        labels = {n.get(k) for n in nodes for k in ('text','description')}
        confirmed=grant['account'] in labels and bool(labels.intersection({'编辑资料','编辑主页','编辑个人资料'}))
        proof = job.get('_approved_review', {})
        if proof.get('review_document_id'):
            expected = proof.get('review_account_id')
            if confirmed and not profile_header_matches(nodes, route, grant['account'], expected, job.get('_recipes', {}).get(route)):
                return {'confirmed': False, 'reason': 'profile_header_unconfirmed'}
            if confirmed:
                job['_profile_account_id'] = expected
        if confirmed: job['_profile_grant']=grant['grant_key']
        return {'confirmed':confirmed}

    async def pick_material(self,payload,task,agent,token):
        job=self.job(payload.get('job_id'),task,agent)
        grant=self.grant_for(job,payload.get('grant_key'))
        screen=job['_backend'].screen_for(grant['route'])
        if job.get('_pending_send'):
            raise PermissionError('存在未核验的发布；先读回，不继续选图')
        await screen.ensure_live(job)
        from .publish_gallery import android_picker_package, pick_visible_image, select_douyin_album, select_xhs_album
        tree = await screen.tree()
        picker = android_picker_package(tree['nodes']) if job.get('_photo_picker_expected') else None
        from .publish_recipes import popup
        if popup(tree['nodes'], grant['route'])[0] and not picker:
            return {'verified':False,'reason':'popup_requires_handling'}
        if picker:
            from .publish_session import approved_session
            ticket=approved_session(self.c.state_dir,job['_approved_review']) or {}
            if ticket.get('selected_photos') is not True:
                raise PermissionError('本任务没有向系统选择器开放定稿图片的授权')
        order=job.setdefault('_access_picked' if picker else '_picked_media',[])
        if job.get('_uncertain_photo_selection'):
            return {'verified':False,'reason':'上次选图的结果未核实，已保留原状态'}
        if job.get('_profile_grant')!=grant['grant_key'] or len(order)>=len(grant['selected_materials']):
            raise PermissionError('尚未核对账号或超出稿件配图')
        name=grant['selected_materials'][len(order)]['name']
        if payload.get('name')!=name: raise PermissionError('配图顺序已变化')
        def matches(tree):
            return [n for n in tree['nodes'] if n.get('visible') and n.get('package')==screen.spec['package']
                    and any(name in str(n.get(k) or '') for k in ('text','description'))]
        route = grant['route']
        scoped = not picker and route in ('douyin', 'xhs')
        rows = [] if scoped else matches(tree)
        if not rows or picker:
            material=grant['selected_materials'][len(order)]
            importer=job['_backend'].materials
            record=importer.record(grant['route'],material['sha256']+':'+name)
            if (not record or not record.get('verified')
                    or (scoped and route == 'xhs' and record.get('remote') != f"{importer.directory(route)}/{name}")):
                return {'verified':False,'reason':'请先导入并校验本批素材'}
            reference=importer._local_path(material)
            if hashlib.sha256(reference.read_bytes()).hexdigest()!=material['sha256']:
                raise PermissionError('本地配图与定稿不一致')
            album_kwargs = {}
            if scoped:
                folder = importer.directory(route).rsplit('/', 1)[-1]
                scope = (grant['grant_key'], screen.display, tree.get('control_epoch', 0), folder)
                album_key = f'_{route}_album'
                if not order:
                    if job.get(album_key) != scope:
                        guard = lambda: self.m.guard(job, display=screen.display)
                        count = len(grant['selected_materials'])
                        if route == 'xhs':
                            failure = await select_xhs_album(screen, tree, folder, count, guard)
                            if failure:
                                return failure
                        else:
                            reason = await select_douyin_album(screen, tree, folder, count, guard)
                            if reason:
                                return {'verified':False,'reason':reason}
                        job[album_key] = scope
                elif job.get(album_key) != scope:
                    return {'verified':False,'reason':'副屏控制状态已变化，已停止选图'}
                album_kwargs['album_scope'] = (folder, scope[2])
            def note_attempt():
                if job.get('_uncertain_photo_selection') or len(order) != material_order:
                    raise PermissionError('选图状态已变化，请先核对原选择')
                job['_uncertain_photo_selection'] = name
            material_order = len(order)
            album_kwargs['note_attempt'] = note_attempt
            result=await pick_visible_image(screen,picker or screen.spec['package'],name,
                                            reference,len(order)+1,lambda: self.m.guard(job), **album_kwargs)
            if result.get('verified'):
                order.append(name)
                if 'note_attempt' in album_kwargs:
                    job.pop('_uncertain_photo_selection', None)
            elif result.get('selection_uncertain'):
                job['_uncertain_photo_selection']=name
            return {**result,'selection':'系统照片授权' if picker else '本篇配图'}
        if len(rows)!=1:return {'verified':False}
        await screen.dispatch('click',rows[0])
        after=matches(await screen.tree())
        if len(after)!=1:return {'verified':False}
        selected=after[0]
        if not (selected.get('selected') or selected.get('checked') or '已选' in str(selected.get('description') or '')):
            return {'verified':False}
        order.append(name)
        return {'verified':True,'count':len(order)}

    async def compose(self, payload, task, agent, token):
        """Read back the body/title actually present on this owned display.

        Only a readback that matches the authorized manuscript unlocks submit.
        An editor page showing the title is NOT treated as a publish receipt.
        """
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        screen = job['_backend'].screen_for(route)
        grant = self.grant_for(job, payload.get('grant_key'))
        self.m.guard(job)
        await screen.ensure_live(job)
        tree = await screen.tree()
        self.m.guard(job)
        result = self._compose_from_tree(job, screen, route, grant, task, tree)
        version = job.get('_app_versions', {}).get(route)
        if (result['preview_verified'] and version and job.get('_profile_grant') == grant['grant_key']
                and not task.get('pending_delivery') and not task.get('deliveries')):
            plan = job['_recipes'][route]
            # Only a zero-send preview may pair a new app version; a real publish on an
            # unpaired version must stop at _send instead of pairing itself mid-run.
            if (plan['app_version'] != version
                    and job.get('_approved_review', {}).get('intent') == 'preview'):
                from .publish_recipes import record_pairing
                if version != await job['_backend'].read_app_version(route):
                    return {**result, 'preview_verified':False, 'reason':'app_version_changed_during_preview'}
                self.m.guard(job, display=screen.display)
                await screen.check_primary_unchanged()
                self.m.guard(job, display=screen.display)
                obs, record = self._fresh_observation(screen, route, job, task, 'publish_preview')
                record['snapshot'] = tree['snapshot']
                task['version_preview_receipt'] = {**result, 'app_version':version, 'observation_id':obs['id']}
                self.c.queue.save()
                job['_recipes'][route] = record_pairing(self.c.state_dir/'recipes', route, version, plan)
                result['version_paired'] = version
            if job.get('_approved_review', {}).get('intent') == 'preview':
                atomic(self.c.state_dir/f'last-preview-{route}.json',
                       {k: result[k] for k in ('title_sha256', 'body_sha256')} | {'app_version':version})
        return result

    def _compose_from_tree(self, job, screen, route, grant, task, tree):
        nodes = tree['nodes']
        from .publish_recipes import popup
        if popup(nodes, route)[0]:
            job.pop('_compose', None)
            return {'preview_verified':False, 'reason':'popup_requires_handling'}
        new_xhs = route == 'xhs' and xhs_editor.capa_layout(nodes)
        media = grant['selected_materials']
        picks_ok = (job.get('_picked_media') == [i['name'] for i in media]
                    and not job.get('_uncertain_photo_selection'))
        if new_xhs:
            title, body = xhs_editor.editor_fields(nodes, self._xhs_title_view(job, screen, grant, tree))
            # The bridge returns getText() in full. ReviewSession.observe's
            # 240-character display cap is not a trusted readback source.
            title_ok = title is not None and title.get('text') == grant['title']
            body_ok = body is not None and body.get('text') == grant['body']
        elif route == 'xhs':
            editable = [n for n in xhs_editor.controls(nodes) if n.get('editable')]
            titles = [n for n in editable if n.get('text') == grant['title']]
            from . import xhs_topics
            bodies = [n for n in editable if n.get('text') == grant['body']
                      or (xhs_topics.proof(n, grant['body']) or {}).get('verified')]
            title, body = (titles[0] if len(titles) == 1 else None, bodies[0] if len(bodies) == 1 else None)
            title_ok = title is not None and title != body
            body_ok = body is not None and title != body
        else:
            fields = {n.get('text') for n in nodes
                      if n.get('visible') and n.get('package') == screen.spec['package']}
            body_ok = grant['body'] in fields
            title_ok = grant['title'] in fields
        topic_check = None
        if route == 'xhs':
            from . import xhs_topics
            topic_check = xhs_topics.proof(body, grant['body'])
            if topic_check:
                body_ok = topic_check['verified']
        if not picks_ok:
            body_ok = title_ok = False
        state = {'route': route, 'grant_key': grant['grant_key'], 'display': screen.display,
                 'control_epoch': tree.get('control_epoch', 0),
                 'body_sha256': grant['body_sha256'] if body_ok else None,
                 'title_sha256': grant['title_sha256'] if title_ok else None,
                 'body_visible': body_ok, 'title_visible': title_ok,
                 'snapshot': tree['snapshot']}
        if new_xhs:
            count = xhs_editor.photo_count(nodes, title or body)
            editor = xhs_editor.submit_target(nodes) is not None
            verified = title_ok and body_ok and editor and count == len(media)
            state.update(preview_verified=verified, visible_photos=count)
            if not verified:
                reasons = []
                if not editor:
                    reasons.append('xhs_editor_submit_control_unconfirmed')
                if not title_ok:
                    reasons.append('xhs_editor_title_unconfirmed')
                if not body_ok:
                    reasons.append('xhs_editor_body_unconfirmed')
                if not picks_ok:
                    reasons.append('xhs_editor_material_order_unconfirmed')
                if count is None:
                    reasons.append('xhs_editor_photo_strip_unrecognized')
                elif count != len(media):
                    reasons.append('xhs_editor_photo_count_mismatch')
                state.update(reason=reasons[0], reasons=reasons, **xhs_editor.diagnostics(nodes))
        if route == 'douyin':
            from . import douyin_music as music
            from .publish_recipes import douyin_submit
            from .douyin_preview import check_preview
            from .primary_display import element_lines
            own = [n for n in nodes if n.get('package') == screen.spec['package']]
            try:
                result = check_preview([{'type':'text', 'text':element_lines(own)}],
                                       {**grant, 'images':media})
            except (RuntimeError, ValueError):
                result = {'status': 'unverified', 'visible_photos': None}
            editor = job.get('_douyin_music_editor') == self._douyin_music_scope(screen, grant, tree)
            caption = music.caption_music(own)
            # This version has a known automatic soundtrack on the image editor.
            # The caption fixture exposes no music controls, so use the editor proof.
            needs_music_check = job.get('_app_versions', {}).get(route) == '31.7.1'
            music_ok = (caption != 'present' and
                        (not needs_music_check or editor or caption == 'absent'))
            state.update(preview_verified=body_ok and title_ok and result['status'] == 'preview'
                         and douyin_submit(own) is not None and music_ok,
                         visible_photos=result['visible_photos'],
                         music_check={'editor': 'absent' if editor else 'unverified', 'publish_page': caption})
            if not music_ok:
                state['reason'] = ('douyin_publish_page_music_present' if caption == 'present'
                                   else music.UNCONFIRMED)
        elif not new_xhs:
            count = xhs_editor.legacy_photo_count(nodes, title or body)
            verified = title_ok and body_ok and count == len(media) and xhs_editor.submit_target(nodes) is not None
            state.update(preview_verified=verified, visible_photos=count)
            if not verified:
                state.update(reason='xhs_legacy_editor_unconfirmed', **xhs_editor.diagnostics(nodes))
        if topic_check:
            state['topic_check'] = topic_check
            if not topic_check['verified']:
                state['preview_verified'] = False
                state['reason'] = '小红书定稿话题尚未全部关联，请在草稿中点选并核对'
        if job.get('_approved_review', {}).get('intent') == 'preview':
            if state['preview_verified']:
                obs, _ = self._fresh_observation(screen, route, job, task, 'publish_preview')
                state['observation_id'] = obs['id']
                task['preview_receipt'] = dict(state)
            else:
                task.pop('preview_receipt', None)
            self.c.queue.save()
        if state['preview_verified']:
            job['_compose'] = state
        else:
            job.pop('_compose', None)
        return state

    async def grant(self, payload, task, agent, token):
        """Mint or reuse one publish authorization for an existing job."""
        job = self.job(payload.get('job_id'), task, agent)
        route = payload.get('platform')
        if route not in job['publish_routes']:
            raise ValueError('本作业没有此渠道的副屏')
        self.m.guard(job)
        screen = job['_backend'].screen_for(route)
        grant = self.m.grants.bind(job, task, agent, route, payload, token)
        self.m.grants.attach(grant, job, screen.display)
        return self.m.grants.public(grant)

    async def revoke(self, payload, task, agent, token):
        job = self.job(payload.get('job_id'), task, agent)
        self.m.guard(job)
        grant = self.m.grants.revoke(payload.get('grant_key'), payload.get('reason') or '调用方撤销')
        return self.m.grants.public(grant)

