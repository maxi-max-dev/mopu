"""Versioned publishing steps. Recipes narrow selectors, never broker authority."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import json
import re
from pathlib import Path

ROOT = Path(__file__).with_name('recipes')
PLATFORMS = {'xhs', 'douyin'}
VERSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,79}')
STEPS = dict(profile='click', create='click', pick_images='pick', next='click',
             title='text', body='text', preview_check='check', publish='submit',
             work_check='verify')


def version_name(package_dump):
    names = set(re.findall(r'(?m)^\s*versionName=([^\s]+)\s*$', package_dump))
    if len(names) != 1 or not VERSION.fullmatch(next(iter(names))):
        raise RuntimeError('读不到唯一的 Android versionName')
    return names.pop()


def recipe(platform, version=None, directory=None):
    if platform not in PLATFORMS:
        raise ValueError('没有此渠道的发布配方')
    if version is not None and (not isinstance(version, str) or not VERSION.fullmatch(version)):
        raise ValueError('无法识别 Android versionName')
    baseline = ROOT / platform / 'device-a-1202.json'
    files = [Path(directory) / platform / (version + '.json')] if version and directory else []
    if version:
        files.append(ROOT / platform / (version + '.json'))
    file = next((p for p in files if p.is_file()), baseline)
    data = json.loads(file.read_text())
    steps = data.get('steps', [])
    if (data.get('schema') != 1 or data.get('platform') != platform
            or data.get('app_version') != (None if file == baseline else version)
            or [step.get('key') for step in steps] != list(STEPS)
            or any(step.get('kind') != STEPS[step['key']] for step in steps)
            or any(step.get('field') != step['key'] for step in steps if step['kind'] == 'text')):
        raise ValueError('发布配方步骤或 App 版本不符')
    bounds = data.get('readback', {})
    for key, low, high in [('frames', 1, 3), ('settle_ms', 100, 1000),
                           ('outer_scrolls', 0, 1), ('end_scrolls', 0, 3)]:
        if type(bounds.get(key)) is not int or not low <= bounds[key] <= high:
            raise ValueError('发布配方读回次数越界')
    if file != baseline:
        reference = _baseline(platform)
        for key in ('controls','profile_header','popup_rules','album_root'):
            if type(data.get(key)) is not type(reference[key]):
                raise ValueError('发布配方缺少控制规则')
        if (set(data['controls']) != set(reference['controls'])
                or any(not isinstance(value, str) or ':id/' not in value for value in data['controls'].values())
                or len(data['profile_header']) != 3
                or any(not isinstance(value,str) or not value for value in data['profile_header'])
                or data['popup_rules'] != reference['popup_rules']):
            raise ValueError('发布配方控制或弹窗规则不完整')
    return data



def record_pairing(directory, platform, version, plan):
    from .tasks import atomic
    if not isinstance(version, str) or not VERSION.fullmatch(version) or platform not in PLATFORMS:
        raise ValueError('无法登记 Android 版本')
    exact = Path(directory) / platform / (version + '.json')
    exact.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic(exact, {**plan, 'app_version': version, 'source': 'broker-verified zero-send preview'})
    return recipe(platform, version, directory)

@lru_cache(maxsize=2)
def _baseline(platform):
    return recipe(platform)


_active = ContextVar('publishing_recipe', default=None)


@contextmanager
def recipe_scope(plan):
    token = _active.set(plan)
    try:
        yield
    finally:
        _active.reset(token)


def rules(platform):
    plan = _active.get()
    return plan if plan and plan['platform'] == platform else _baseline(platform)


def control(platform, name):
    return rules(platform)['controls'][name]


def popup(nodes, platform, *, post_send=False, preview_cleanup=False):
    """Return a known refusal, or hold when a modal cannot be identified."""
    if any(n.get('visible') and n.get('password') for n in nodes):
        return 'unknown', None
    visible = [n for n in nodes if n.get('visible')]
    foreign = [n for n in visible if n.get('package') in {
        'com.android.permissioncontroller', 'com.google.android.permissioncontroller'}]
    if foreign:
        return 'unknown', None
    if platform == 'xhs':
        from .xhs_editor import resume_popup
    else:
        from .douyin_preview import resume_popup
    kind, target = resume_popup(nodes)
    if kind:
        if platform == 'xhs' and (sum(str(n.get('view') or '').endswith('/real_dialog_view')
                                      for n in visible) > 1
                                  or any(str(n.get('class') or '').endswith(('Dialog', 'PopupWindow'))
                                         for n in visible)):
            return 'unknown', None
        return ('unknown', None) if post_send else (kind, target)
    for rule in rules(platform)['popup_rules']:
        own = [n for n in visible if n.get('package') == rule['package']]
        prefix = rule['package'] + ':id/'
        targets = [n for n in own if n.get('view') == prefix + rule['button_view']
                   and rule['button_text'] in (n.get('text'), n.get('description')) and n.get('enabled') and n.get('clickable')]
        # The first observed device-a sheet also has the unique refusal resource.
        # Granting labels cannot enter this path, even with a custom recipe.
        if (rule['button_text'] in {'取消', '关闭', '拒绝', '不允许'} and len(targets) == 1
                and (rule['id'] == 'xhs_photo_location' and rule['button_view'] == 'text_refuse'
                     or any(token in str(n.get('text') or '') for token in rule['prompt_tokens'] for n in own))):
            return rule['id'], targets[0]
    from .multiscreen_publish import ROUTES
    own = [n for n in visible if n.get('package') == ROUTES[platform]['package']]
    labels = {str(n.get('text') or '').strip() for n in own}
    # App-owned prompts only. No system permission UI, share action,
    # publish control, guessed coordinates or generic dismiss are allowed.
    prompts = [('notification', {'开启消息通知', '开启通知'}, {'暂不开启', '暂不', '以后再说'}, {'立即开启', '去开启'}),
               # Douyin 31.7.1 on device-a, 2026-12-03: in-app update sheet. Only the
               # decline is ever tapped; the upgrade button is never a target.
               ('app_update', {'检测到更新', '发现新版本'}, {'以后再说', '暂不更新', '暂不升级'}, {'立即升级', '立即更新'})]
    if post_send:
        prompts.append(('share', {'分享给好友', '分享作品', '分享笔记'},
                        {'取消分享', '关闭分享', '关闭'}, {'复制链接', '微信好友'}))
    for kind, headings, decline, alternatives in prompts:
        modal = any(str(n.get('class') or '').endswith(('Dialog', 'PopupWindow')) for n in own)
        modal |= bool(labels.intersection(alternatives))
        targets = [n for n in own if n.get('enabled') and n.get('clickable') and not n.get('editable')
                   and decline.intersection(str(n.get(k) or '').strip() for k in ('text','description'))]
        if modal and labels.intersection(headings) and len(targets) == 1:
            return kind, targets[0]
        if modal and labels.intersection(headings):
            return 'unknown', None
    discard = {'不保存', '放弃编辑', '直接退出', '不保留'}
    labels = {str(n.get('text') or '').strip() for n in own if not n.get('editable')}
    explicit_leave = bool(labels & {'是否保存草稿', '要保存草稿吗？', '退出后，已编辑内容将丢失',
                                    '是否放弃编辑？'})
    leave = explicit_leave or '保存草稿' in labels
    # device-a 31.7.1 exposes this menu as linear layouts, not as a Dialog.
    dy_menu = (platform == 'douyin'
               and any(n.get('view') == 'com.ss.android.ugc.aweme:id/isy' for n in own))
    dy_button = 'com.ss.android.ugc.aweme:id/f7a'
    if dy_menu:
        discard = {'不保存返回'}
        leave = any(n.get('view') == dy_button and n.get('description') == '存草稿'
                    and n.get('clickable') and n.get('enabled') for n in own)
        if any(str(n.get('class') or '').endswith(('Dialog', 'PopupWindow')) for n in visible):
            return 'unknown', None
    labels |= {str(n.get('description') or '').strip() for n in own}
    if dy_menu or explicit_leave or (leave and labels.intersection(discard | {'不保存返回'})):
        targets = [n for n in own if n.get('enabled') and n.get('clickable') and not n.get('editable')
                   and (not dy_menu or n.get('view') == dy_button)
                   and set(n.get(k) for k in ('text', 'description')) & discard
                   and all(n.get(k) in (None, '', 'null') or n.get(k) in discard
                           for k in ('text', 'description'))]
        if preview_cleanup and leave and len(targets) == 1:
            return 'preview_discard', targets[0]
        return 'unknown', None
    if any(str(n.get('class') or '').endswith(('Dialog', 'AlertDialog', 'PopupWindow'))
           or (str(n.get('view') or '').endswith(('/text_refuse', '/real_dialog_view')))
           or (n.get('clickable') and str(n.get('text') or '').strip() in {'允许', '始终允许', '同意', '仅限这一次'})
           for n in visible):
        return 'unknown', None
    return None, None


def locate(nodes, step):
    """Find the single node a step names, or None.

    Matching is exact on a resource-id or a label; it never falls back to a
    coordinate guess. Ambiguity is a failure, not a coin flip.
    """
    resource_ids = step.get('resource_ids', ())
    wanted = [step.get('label')] + list(step.get('fallbacks') or ())
    wanted = [w for w in wanted if w]
    if not wanted and not resource_ids:
        return None
    matches = []
    for node in nodes:
        if not node.get('visible') or not node.get('enabled') or node.get('password'):
            continue
        view = str(node.get('view') or '').split('/')[-1]
        text = str(node.get('text') or '').strip()
        desc = str(node.get('description') or '').strip()
        if node.get('view') in resource_ids or view in wanted or text in wanted or desc in wanted:
            matches.append(node)
    if len(matches) != 1:
        return None
    return matches[0]


def douyin_submit(nodes):
    """The device-a exposes both a clickable container and a passive label."""
    labels = {'发布视频','发布图文','发作品','发布'}
    matches = [n for n in nodes if n.get('package') == 'com.ss.android.ugc.aweme'
               and n.get('view') == control('douyin','publish_container')
               and n.get('visible') and n.get('enabled') and n.get('clickable')
               and not n.get('password') and labels.intersection((n.get('text'),n.get('description')))]
    return matches[0] if len(matches) == 1 else None


def douyin_photo_next(nodes, count):
    """Some Douyin versions interpose a numbered photo editor before the caption."""
    own = [n for n in nodes if n.get('package') == 'com.ss.android.ugc.aweme'
           and n.get('visible') and n.get('enabled')]
    if any(n.get('view') == 'm.l.plugin.tools_plugin:id/edit_page_container' for n in own):
        return douyin_edit_next(own)
    photos = [n['text'] for n in own if str(n.get('text') or '').startswith('图片')
              and str(n['text'])[2:].isdigit()]
    if count >= 1 and sorted(photos) == sorted(f'图片{i}' for i in range(1, count + 1)):
        return locate(own, {'label': '下一步'})
    return None


def douyin_edit_next(own):
    """Douyin 31.7.1 (device-a, 2026-12-03) image-edit page: no per-photo labels.

    The only target is the unique clickable fl_next_step that contains the
    '下一步' label. The neighbouring quick-publish control is never a target;
    the photo count was read back in the album and is read again on the caption
    page before any send.
    """
    from .publish_gallery import inside
    pkg = 'm.l.plugin.tools_plugin:id/'  # Douyin's editor plugin namespace
    if not any(n.get('view') == pkg + 'edit_page_container' for n in own):
        return None
    buttons = [n for n in own if n.get('view') == pkg + 'fl_next_step' and n.get('clickable')
               and n.get('bounds') and not n.get('password')]
    if len(buttons) != 1:
        return None
    button = buttons[0]
    labels = [n for n in own if n.get('bounds') and inside(n, button['bounds'])
              and str(n.get('text') or '').strip() == '下一步']
    quick = [n for n in own if n.get('view') == pkg + 'infini_quick_publish' and n.get('bounds')]
    if len(labels) != 1 or any(inside(q, button['bounds']) or inside(button, q['bounds']) for q in quick):
        return None
    return button


def locate_profile_tab(nodes, platform):
    """Prefer the identified tab with its label; never select an unrelated app."""
    from .multiscreen_publish import ROUTES
    from .publish_gallery import inside

    package = ROUTES[platform]['package']
    own = [
        node for node in nodes
        if node.get('package') == package and node.get('visible')
        and node.get('enabled') and not node.get('password')
    ]
    learned = rules(platform)['steps'][0].get('resource_ids', ())
    if learned:
        matches = [n for n in own if n.get('view') in learned and n.get('clickable') and not n.get('editable')]
        if len(matches) > 1:
            return None, 'profile_tab_ambiguous'
        if matches:
            return matches[0], None
    labels = ('我', '我的')
    if platform == 'douyin':
        # The bridge returns a flat tree. Keep the labelled child as the target:
        # ACTION_CLICK climbs its actual accessibility parents, not its bounds.
        buttons = [n for n in own if n.get('clickable') and n.get('bounds')
                   and all(n.get(k) in (None, '', 'null') for k in ('text', 'description', 'view'))]
        candidates = []
        for node in own:
            text = str(node.get('text') or '').strip()
            desc = str(node.get('description') or '').strip()
            label, _, role = desc.replace('，', ',').partition(',')
            if (text in labels or desc in labels or (role.strip() == '按钮' and label.strip() in labels)) and (
                    node.get('clickable') is not False
                    or (node.get('bounds') and any(inside(node, b['bounds']) for b in buttons))):
                candidates.append(node)
    else:
        candidates = [node for node in own
                      if any(str(node.get(k) or '').strip() in labels for k in ('text', 'description'))]
    if platform == 'xhs':
        tabs = [node for node in candidates if node.get('clickable')
                and str(node.get('view') or '').split('/')[-1] == control('xhs', 'index_me').split('/')[-1]]
        if tabs:
            candidates = tabs
    if len(candidates) == 1:
        return candidates[0], None
    return None, 'profile_tab_ambiguous' if candidates else 'profile_tab_missing'


def editor_surface(nodes, platform):
    """Composition and picker markers disqualify a frame even with a tab behind it."""
    from . import xhs_editor
    from .douyin_music import is_image_editor
    from .publish_gallery import android_picker_package, douyin_album_header, xhs_album_header

    if android_picker_package(nodes):
        return True
    if platform == 'xhs':
        # The real home bar's creation tab is also labelled 发布.
        note_nodes = [n for n in nodes if n.get('view') != control('xhs', 'index_post')]
        return bool(xhs_editor.capa_layout(note_nodes) or xhs_editor.submit_target(note_nodes)
                    or xhs_album_header(nodes)[1]
                    or any(n.get('visible') and n.get('package') == xhs_editor.XHS
                           and n.get('view') == xhs_editor.XHS_ID + 'imageEditRoot' for n in nodes))
    return bool(douyin_submit(nodes) or is_image_editor(nodes) or douyin_album_header(nodes)[1])


def preview_home(nodes, platform):
    if popup(nodes, platform)[0] or editor_surface(nodes, platform):
        return False
    tab, _ = locate_profile_tab(nodes, platform)
    if tab is None:
        return False
    if platform == 'xhs':
        known_ids = (control('xhs', 'index_me'), *rules('xhs')['steps'][0].get('resource_ids', ()))
        return tab.get('clickable') and not tab.get('editable') and tab.get('view') in known_ids
    return True


def xhs_create_tab(nodes):
    """Identify the creator tab by its full resource ID and its own tab bar."""
    tabs = [n for n in nodes if n.get('package') == 'com.xingin.xhs'
            and n.get('visible') and n.get('enabled') and n.get('clickable')
            and not n.get('password')]
    controls = {n.get('view') for n in tabs}
    if not {control('xhs','index_home'), control('xhs','index_me')}.issubset(controls):
        return None
    matches = [n for n in tabs if n.get('view') == control('xhs','index_post')
               and n.get('description') == '发布']
    return matches[0] if len(matches) == 1 else None


def locate_image_grid(nodes, package, count):
    """Locate a picker grid that already shows exactly ``count`` selections.

    The number of selected tiles is what a preview check compares; the system
    gallery containing the files is not evidence that this post has them.
    """
    selected = [n for n in nodes
                if n.get('visible') and str(n.get('package')) == package
                and str(n.get('description') or '').strip().isdigit()]
    if not selected:
        return None
    return {'selected_count': len(selected), 'matches_expected': len(selected) == count}
