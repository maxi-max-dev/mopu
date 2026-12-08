"""Record witnessed navigation on display 0. Persist selectors, never screen dumps."""
import asyncio
import json
import re
import secrets
import time
from pathlib import Path

from .targets import elements, resolve_target
from .tasks import atomic

TREE = 'mobile_list_elements_on_screen'
FOREGROUND = 'mobile_get_foreground_app'
TAP = 'mobile_click_on_screen_at_coordinates'
TYPE = 'mobile_type_keys'
BACK = 'mobile_press_button'
PARAM = '${keyword}'
LIMIT = 12
SETTINGS_SEARCH = Path(__file__).parent / 'presets' / 'settings-search.json'


def checked(result):
    if result.get('isError'):
        raise RuntimeError('手机工具未成功，请检查现场')
    return result['content']


def unique(content, target):
    point, reason = resolve_target(content, target)
    if point is None:
        raise ValueError('控件无法唯一定位：' + reason)
    return point


def choices(content):
    """Prefer stable ids for actions. Verification can additionally bind exact text."""
    rows = list(elements(content))
    items = []
    for fields, bounds, enabled in rows:
        if not enabled or fields.get('text') == '[redacted]':
            continue
        keys = {k: fields[k] for k in ('type', 'id', 'label', 'text') if fields.get(k)}
        locators = [{'type': keys['type'], kind: keys[kind]} for kind in ('id', 'label', 'text') if kind in keys]
        if 'id' in keys:
            locators.insert(1, keys)
        for locator in [*locators, keys]:
            if len(locator) < 2 or any(len(v) > 500 for v in locator.values()):
                continue
            if sum(all(f.get(k) == v for k, v in locator.items()) for f, _, _ in rows) == 1:
                items.append({'target': locator, 'text': fields.get('text', ''), 'bounds': bounds})
                break
    return items


def substitute(target, old, new):
    return {k: v.replace(old, new) if old and k in ('label', 'text') else v for k, v in target.items()}


class PhoneScripts:
    def __init__(self, directory):
        self.directory = Path(directory) / 'scripts'
        self.draft = None
        self.busy = False
        self.stop_requested = False

    def file(self, ident):
        if not isinstance(ident, str) or not re.fullmatch('[0-9a-f]{24}', ident):
            raise ValueError('无效脚本 ID')
        return self.directory / (ident + '.json')

    def catalog(self):
        records = [json.loads(p.read_text()) for p in [SETTINGS_SEARCH, *sorted(self.directory.glob('*.json'))]]
        return [{'id': r['id'], 'name': r['name'], 'steps': len(r['steps'])} for r in records]

    async def handle(self, request, port, owner):
        if self.busy:
            raise ValueError('上一次脚本操作仍在执行')
        self.busy = True
        self.stop_requested = False
        try:
            return await self._handle(request, port, owner)
        finally:
            self.busy = False

    async def _handle(self, req, port, owner):
        op = req['operation']
        if self.draft and self.draft['owner'] != owner:
            self.draft = None
        if op == 'status':
            d = self.draft
            return {'recording': bool(d), 'pending': bool(d and d['pending']),
                    'confirmed': len(d['steps']) if d else 0, 'failed': bool(d and d['failed'])}
        if op == 'list':
            return {'scripts': self.catalog()}
        if op == 'cancel':
            self.draft = None
            return {'cancelled': True}
        if op == 'begin':
            name = req.get('name', '')
            if self.draft or not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
                raise ValueError('请输入脚本名称或先结束当前录制')
            self.draft = {'owner': owner, 'name': name.strip(), 'steps': [], 'pending': None,
                          'keyword': self.keyword(req), 'failed': False}
            return {'recording': True}
        if op == 'run':
            if self.draft:
                raise ValueError('先结束当前录制')
            path = self.file(req.get('id'))
            preset = json.loads(SETTINGS_SEARCH.read_text())
            script = preset if preset['id'] == req['id'] else json.loads(path.read_text())
            keyword = self.keyword(req)
            if not keyword and any(s['action'] == 'input' for s in script['steps']):
                raise ValueError('此脚本需要关键词')
            async with asyncio.timeout(220):
                return await self.replay(script, keyword, port)
        if op == 'observe':
            package, content = await port.screen()
            return {'package': package, 'controls': choices(content)}
        d = self.draft
        if not d or d['failed']:
            raise ValueError('请开始新的录制；遇到未确认动作时先取消并检查现场')
        if op == 'save':
            if d['pending'] or not d['steps']:
                raise ValueError('每一步都需要先选取读回条件')
            ident = secrets.token_hex(12)
            atomic(self.file(ident), {'version': 1, 'display': 0, 'id': ident,
                                      'name': d['name'], 'steps': d['steps']})
            self.draft = None
            return {'id': ident, 'name': d['name'], 'steps': len(d['steps'])}
        if op == 'confirm':
            if not d['pending']:
                raise ValueError('没有待确认的步骤')
            package, content = await port.screen()
            target = req.get('check')
            unique(content, target)
            if not self.input_matches(content, d['pending'], d['keyword']):
                raise ValueError('输入框读回文字与关键词不一致')
            d['steps'].append({**d['pending'], 'after': package,
                               'check': substitute(target, d['keyword'], PARAM)})
            d['pending'] = None
            return {'confirmed': len(d['steps'])}
        if op != 'step' or d['pending'] or len(d['steps']) >= LIMIT:
            raise ValueError('先确认上一步；每段最多 12 步')
        package, content = await port.screen()
        if req.get('package') != package:
            raise ValueError('页面应用已变化，请重新观察')
        target = req.get('target')
        unique(content, target)
        action = req.get('action_kind')
        if action not in ('tap', 'input', 'back'):
            raise ValueError('只可录制导航点击、关键词输入和返回')
        step = {'before': package, 'target': substitute(target, d['keyword'], PARAM), 'action': action}
        d['failed'] = True  # cancellation or uncertain dispatch cannot produce a runnable draft
        await self.perform(port, step, target, d['keyword'])
        d['failed'] = False
        d['pending'] = step
        return {'needs_check': True}

    @staticmethod
    def keyword(req):
        value = req.get('keyword', '')
        if not isinstance(value, str) or len(value) > 200 or any(ord(c) < 32 for c in value) or PARAM in value:
            raise ValueError('关键词必须是 200 字以内的单行文字')
        return value

    @staticmethod
    async def perform(port, step, target, keyword):
        if step['action'] == 'input':
            if not keyword or target.get('type') not in ('EditText', 'AutoCompleteTextView', 'MultiAutoCompleteTextView'):
                raise ValueError('输入关键词需要选定可编辑的文本框')
            await port.input(step['before'], target, keyword)
        elif step['action'] == 'tap':
            await port.tap(step['before'], target)
        elif step['action'] == 'back':
            await port.back(step['before'], target)
        else:
            raise ValueError('未知脚本动作')

    @staticmethod
    def input_matches(content, step, keyword):
        if step['action'] != 'input':
            return True
        editor = {k:v for k,v in step['target'].items() if k in ('type','id','label')}
        editor['text'] = keyword
        return resolve_target(content, editor)[0] is not None

    async def replay(self, script, keyword, port):
        if script.get('version') != 1 or script.get('display') != 0 or not 1 <= len(script['steps']) <= LIMIT:
            raise ValueError('不支持的脚本格式')
        started = time.monotonic()
        for index, step in enumerate(script['steps'], 1):
            try:
                package, content = await port.screen()
                target = substitute(step['target'], PARAM, keyword)
                if package != step['before']:
                    raise ValueError('前台应用与录制时不同')
                unique(content, target)
                await self.perform(port, step, target, keyword)
                check = substitute(step['check'], PARAM, keyword)
                for attempt in range(3):
                    package, content = await port.screen()
                    if (package == step['after'] and resolve_target(content, check)[0] is not None
                            and self.input_matches(content, step, keyword)):
                        break
                    if attempt == 2:
                        raise ValueError('动作已发出，读回条件未满足')
                    await asyncio.sleep(.45)
            except (ValueError, PermissionError, RuntimeError, OSError) as exc:
                return {'verified': False, 'completed': index-1, 'stopped_at': index,
                        'reason': str(exc), 'instruction': '观察当前页面后决定，未重放输入'}
        return {'verified': True, 'completed': index, 'package': package, 'matched': check,
                'observation_id': port.observation, 'elapsed_ms': round((time.monotonic()-started)*1000)}


class ScriptPort:
    """Both front ends resolve actions from the current broker's physical-display tree."""
    def __init__(self, call, step):
        self.call = call
        self.step = step
        self.observation = None

    async def screen(self):
        package, result = await scoped_screen(self.call)
        content = checked(result)
        self.observation = None
        for block in content:
            if block.get('text', '').startswith('{"phone_harness_observation"'):
                self.observation = json.loads(block['text'])['phone_harness_observation']['id']
        return package, content

    async def dispatch(self, package, target, name, arguments):
        payload = {'name': name, 'input_kind': 'navigation',
                   'script_scope': {'package': package, 'target': target}}
        if name == TAP:
            payload['target'] = target
        else:
            payload['arguments'] = arguments
        checked(await self.step(payload))

    async def tap(self, package, target):
        await self.dispatch(package, target, TAP, {})

    async def input(self, package, target, keyword):
        # Explicitly focus the witnessed field. A replay never types into an arbitrary editor.
        await self.tap(package, target)
        await self.dispatch(package, target, TYPE, {'text': keyword})

    async def back(self, package, target):
        await self.dispatch(package, target, BACK, {'button': 'BACK'})


async def scoped_screen(call):
    result = await call(TREE, {})
    tree = checked(result)
    if not any(b.get('text', '').startswith('Display 0 · primary\n') for b in tree):
        raise ValueError('需要绑定到主屏的控件树')
    identity = result.get('screen', {})
    if identity.get('display') == 0 and identity.get('package'):
        return identity['package'], result
    info = checked(await call(FOREGROUND, {}))
    package = next((s['text'].removeprefix('Foreground app: ') for s in info
                    if s.get('text', '').startswith('Foreground app: ')), None)
    if not package:
        raise ValueError('无法确认主屏应用')
    return package, result


async def verify_scope(call, scope):
    package, result = await scoped_screen(call)
    if package != scope['package']:
        raise ValueError('操作前主屏应用已变化')
    return unique(result['content'], scope['target']), result
