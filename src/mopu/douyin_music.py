"""Read Douyin's music state without opening the music picker."""

import re

from .douyin_preview import PLUGIN

PACKAGE = 'com.ss.android.ugc.aweme'
DELETE = PLUGIN + 'v_delete_music'
CHOOSE = PLUGIN + 'tv_choose_music'
PICKER = PLUGIN + 'rl_music_container'
EDITOR = PLUGIN + 'edit_page_container'
NEXT = PLUGIN + 'fl_next_step'
QUICK = PLUGIN + 'infini_quick_publish'
UNCONFIRMED = 'douyin_music_removal_unconfirmed'
AMBIGUOUS = 'douyin_music_control_ambiguous'


def _controls(nodes, view):
    return [n for n in nodes if n.get('visible') and n.get('package') == PACKAGE
            and n.get('view') == view]


def _title(node):
    text = str(node.get('text') or '').strip()
    return '' if text == 'null' else text


def edit_music(nodes):
    """Classify a recognized Infini editor and identify its only delete target."""
    from .publish_recipes import douyin_edit_next
    own = [n for n in nodes if n.get('package') == PACKAGE and n.get('visible') and n.get('enabled')]
    if douyin_edit_next(own) is None:
        return 'unverified', None
    deletes, titles = _controls(nodes, DELETE), _controls(nodes, CHOOSE)
    if len(deletes) > 1 or len(titles) > 1:
        return 'ambiguous', None
    title = _title(titles[0]) if titles else ''
    if title == '选择音乐':
        return 'absent', None
    if not deletes:
        return ('unverified' if title else 'absent'), None
    button = deletes[0]
    bounds = button.get('bounds')
    if (not button.get('enabled') or not button.get('clickable') or button.get('editable')
            or button.get('password') or button.get('description') != '删除'
            or _title(button) not in ('', '删除')
            or not isinstance(bounds, (list, tuple)) or len(bounds) != 4
            or not all(type(v) is int for v in bounds) or not (bounds[0] < bounds[2] and bounds[1] < bounds[3])):
        return 'unverified', None
    return 'present', button


def is_image_editor(nodes):
    return bool(_controls(nodes, EDITOR))


def _is_slide_indicator(node):
    return (node.get('package') == PACKAGE and node.get('class') == 'android.widget.Button'
            and bool(re.fullmatch(r'图片\d+', str(node.get('text') or '').strip())))


def only_slide_indicator_changed(before, after):
    """True when a multi-image carousel only toggled slide-indicator checked/selected state."""
    if len(before) != len(after):
        return False
    slides = 0
    for old, new in zip(before, after):
        if _is_slide_indicator(old):
            slides += 1
        if old == new:
            continue
        if not (_is_slide_indicator(old) and _is_slide_indicator(new)):
            return False
        if ({k: v for k, v in old.items() if k not in ('checked', 'selected')}
                != {k: v for k, v in new.items() if k not in ('checked', 'selected')}):
            return False
    return slides >= 2


def caption_music(nodes):
    """No music nodes on the caption page means unverified, not absent."""
    deletes, titles = _controls(nodes, DELETE), _controls(nodes, CHOOSE)
    if len(titles) == 1:
        title = _title(titles[0])
        if title and title != '选择音乐':
            return 'present'
        if title == '选择音乐' and not deletes:
            return 'absent'
    return 'present' if deletes else 'unverified'
