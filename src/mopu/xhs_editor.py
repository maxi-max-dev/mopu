"""Recognition and readback for Xiaohongshu's capaLCB note editor."""
import re

from .publish_recipes import control, rules

from .publish_gallery import XHS, XHS_ID, inside

NOTE_SUBMIT_LABELS = ('发布笔记', '发笔记', '发布')
RESUME_POPUP = 'xhs_resume_draft'
RESUME_EXIT_ID = XHS_ID + 'btn_unfinished_draft_dialog_exit'


def resume_popup(nodes):
    """Recognize the device-a 9.52.0 resume sheet; never authorize save-draft or edit."""
    own = [n for n in nodes if n.get('package') == XHS and n.get('visible')]
    heading_id = XHS_ID + 'tv_unfinished_draft_dialog_remind'
    heading = '继续编辑图文笔记吗'
    headings = [n for n in own if n.get('view') == heading_id
                or str(n.get('text') or '').rstrip('？?') == heading]
    if not headings:
        return None, None
    signatures = (
        ('tv_unfinished_draft_dialog_save_draft', '存草稿'),
        ('tv_unfinished_draft_dialog_edit', '去编辑'),
    )
    if (len(headings) == 1 and headings[0].get('view') == heading_id
            and str(headings[0].get('text') or '').rstrip('？?') == heading
            and all(sum(n.get('view') == XHS_ID + view and n.get('text') == label
                        and n.get('enabled') and n.get('clickable') for n in own) == 1
                    for view, label in signatures)):
        return RESUME_POPUP, headings[0]
    return RESUME_POPUP, None


def resume_exit_button(nodes):
    """Return the unique top-right close button on the verified resume sheet, if present."""
    kind, heading = resume_popup(nodes)
    if kind != RESUME_POPUP or heading is None:
        return None
    own = controls(nodes)
    exits = [
        n for n in own
        if n.get('view') == RESUME_EXIT_ID and n.get('clickable')
        and not n.get('editable') and str(n.get('text') or '').strip() in ('', 'null')
        and isinstance(n.get('bounds'), (list, tuple)) and len(n['bounds']) == 4
        and all(type(v) is int for v in n['bounds'])
        and n['bounds'][0] < n['bounds'][2] and n['bounds'][1] < n['bounds'][3]
    ]
    return exits[0] if len(exits) == 1 else None


def image_editor(nodes):
    own = controls(nodes)
    views = {n.get('view') for n in own}
    return (XHS_ID + 'imageEditRoot' in views
            and any(n.get('view') == XHS_ID + 'imageCloseIcon' and n.get('clickable')
                    and n.get('description') == '返回' for n in own)
            and any(n.get('view') == XHS_ID + 'capa_light_edit_next' and n.get('clickable')
                    and n.get('text') == '下一步' for n in own))


def controls(nodes):
    return [n for n in nodes if n.get('package') == XHS and n.get('visible')
            and n.get('enabled') and not n.get('password')]


def identified(nodes, view):
    matches = [n for n in controls(nodes) if n.get('view') == control('xhs',view)]
    return matches[0] if len(matches) == 1 else None


def capa_layout(nodes):
    # Treat a partial frame with a new editor marker as new, too. It must not
    # silently fall through to legacy's less specific text readback.
    markers = {control('xhs',name) for name in ('capaLCBPostRoot', 'capaLCBScrollView', 'capaBigPostBtn')}
    return any(n.get('view') in markers or (n.get('text') or '').strip() == '发笔记'
               for n in controls(nodes))


def daily_target(node, labels=()):
    return (str(node.get('view') or '').startswith(XHS_ID + 'capaDailyMoment')
            or any(label.startswith('发日常') for label in labels))


def submit_target(nodes):
    own = controls(nodes)
    if capa_layout(own):
        target = identified(own, 'capaBigPostBtn')
        return target if target and target.get('clickable') and (
            (target.get('text') or '').strip() in NOTE_SUBMIT_LABELS[:2]) else None
    from .publish_recipes import locate
    return locate([n for n in own if n.get('clickable') and not n.get('editable') and not daily_target(n, (n.get('text') or '', n.get('description') or ''))],
                  {'label': NOTE_SUBMIT_LABELS[0], 'fallbacks': NOTE_SUBMIT_LABELS[1:]})


def editor_fields(nodes, observed_title_view=None):
    if not capa_layout(nodes):
        return None, None
    outer = identified(nodes, 'capaLCBScrollView')
    title_ids = next(s for s in rules('xhs')['steps'] if s['key'] == 'title').get('resource_ids', ())
    titles = [n for n in controls(nodes) if n.get('editable')
              and outer and outer.get('bounds') and n.get('bounds') and inside(n, outer['bounds'])
              and n.get('view') != control('xhs','postNoteEditContentView')
              and ((observed_title_view and n.get('view') == observed_title_view)
                   or n.get('view') in title_ids
                   or n.get('description') in ('标题', '添加标题')
                   or n.get('text') in ('标题', '添加标题'))]
    body = identified(nodes, 'postNoteEditContentView')
    return (titles[0] if len(titles) == 1 else None,
            body if body and body.get('editable') else None)



def legacy_photo_count(nodes, anchor):
    """Prove a full numbered image row in a legacy editor, never from picks alone."""
    if not anchor or not anchor.get('bounds'):
        return None
    own = controls(nodes)
    rows = [n for n in own if n.get('bounds') and n['bounds'][3] <= anchor['bounds'][1]
            and str(n.get('class') or '').endswith(('RecyclerView', 'HorizontalScrollView'))]
    counts = []
    for row in rows:
        thumbs = []
        for n in own:
            if (n.get('class') != 'android.widget.ImageView' or not n.get('bounds')
                    or not inside(n, row['bounds'])):
                continue
            match = re.fullmatch(r'(?:图片|照片)\s*([1-9][0-9]*)\s*[/／]\s*([1-9][0-9]*)',
                                 str(n.get('description') or '').strip())
            if match:
                thumbs.append((n['bounds'], int(match[1]), int(match[2])))
        if thumbs:
            thumbs.sort()
            if ([number for _,number,_ in thumbs] != list(range(1, len(thumbs)+1))
                    or any(total != len(thumbs) or box[1::2] != thumbs[0][0][1::2] for box,_,total in thumbs)
                    or any(a[0][2] > b[0][0] for a,b in zip(thumbs, thumbs[1:]))):
                return None
            counts.append(len(thumbs))
    return counts[0] if len(counts) == 1 else None

def outer_scroll(nodes):
    if not capa_layout(nodes) or not identified(nodes, 'capaLCBPostRoot'):
        return None
    outer = identified(nodes, 'capaLCBScrollView')
    return outer if outer and outer.get('scrollable') else None


def photo_count(nodes, anchor):
    """Count one horizontal row of explicitly numbered thumbnail nodes.

    The supplied collapsed frame contains no strip. Never use the picker
    ledger as the count or infer that an unlabeled image is a thumbnail.
    A scrollable/virtualized strip must also expose the total on each item.
    """
    outer = identified(nodes, 'capaLCBScrollView')
    if not anchor or not anchor.get('bounds') or not outer or not outer.get('bounds'):
        return None
    own = controls(nodes)
    rows = [n for n in own if str(n.get('class') or '').endswith(('RecyclerView', 'HorizontalScrollView'))
            and n.get('bounds') and inside(n, outer['bounds'])
            and n['bounds'][3] <= anchor['bounds'][1]]
    counts = []
    for row in rows:
        thumbs = []
        for n in own:
            if n.get('class') != 'android.widget.ImageView' or not n.get('bounds') or not inside(n, row['bounds']):
                continue
            match = re.fullmatch(r'(?:图片|照片)\s*([1-9][0-9]*)(?:\s*[/／]\s*([1-9][0-9]*))?',
                                 str(n.get('description') or '').strip())
            if match:
                thumbs.append((n['bounds'], int(match[1]), int(match[2]) if match[2] else None))
        if not thumbs:
            numbered = numbered_strip(own, row)
            if numbered is None:
                return None
            counts.append(numbered)
            continue
        thumbs.sort()
        count = len(thumbs)
        bounds = [box for box, _, _ in thumbs]
        if ([number for _, number, _ in thumbs] == list(range(1, count + 1))
                and all(total == count or (total is None and row.get('scrollable') is False)
                        for _, _, total in thumbs)
                and all(box[1::2] == bounds[0][1::2] for box in bounds)
                and all(a[2] <= b[0] for a, b in zip(bounds, bounds[1:]))):
            counts.append(count)
        else:
            return None
    return counts[0] if len(counts) == 1 else None


def strip_rows(nodes, anchor):
    outer = identified(nodes, 'capaLCBScrollView')
    if not anchor or not anchor.get('bounds') or not outer or not outer.get('bounds'):
        return []
    return [n for n in controls(nodes) if str(n.get('class') or '').endswith(('RecyclerView', 'HorizontalScrollView'))
            and n.get('bounds') and inside(n, outer['bounds']) and n['bounds'][3] <= anchor['bounds'][1]]


def numbered_strip(own, row):
    """device-a 1202 strip: each tile carries an ordinal TextView ('1'..'n') and the
    row ends with an add-image control. The last ordinal before that control is
    the total; the add control proves no tile is hidden to its right."""
    labels = sorted((n for n in own if str(n.get('class') or '').endswith('TextView') and n.get('bounds')
                     and inside(n, row['bounds']) and re.fullmatch(r'[1-9][0-9]*', str(n.get('text') or '').strip())),
                    key=lambda n: n['bounds'][0])
    tiles = [n for n in own if n.get('clickable') and n.get('bounds') and inside(n, row['bounds'])
             and str(n.get('view') or '').endswith(control('xhs','capaItemImage').split('/')[-1])]
    adds = [n for n in own if n.get('clickable') and n.get('bounds') and inside(n, row['bounds'])
            and str(n.get('view') or '').endswith(control('xhs','add_image').split('/')[-1])]
    if len(adds) != 1:
        return None
    if not labels:
        # 9.52.0 drops the ordinal when only one image is attached: accept exactly
        # one tile directly followed by the add control in a non-scrolling row.
        add = adds[0]
        if (len(tiles) == 1 and row.get('scrollable') is False
                and add['bounds'][1::2] == tiles[0]['bounds'][1::2]
                and tiles[0]['bounds'][2] <= add['bounds'][0]):
            return 1
        return None
    numbers = [int(n['text'].strip()) for n in labels]
    if numbers != list(range(numbers[0], numbers[0] + len(numbers))):
        return None
    homes = []
    for label in labels:
        own_tiles = [t for t in tiles if inside(label, t['bounds'])]
        if len(own_tiles) != 1 or own_tiles[0]['node'] in homes:
            return None
        homes.append(own_tiles[0]['node'])
    last = next(t for t in tiles if t['node'] == homes[-1])
    add = adds[0]
    if add['bounds'][0] < last['bounds'][2] or any(
            t['bounds'][0] >= last['bounds'][2] and t['bounds'][2] <= add['bounds'][0] for t in tiles):
        return None
    if add['bounds'][1::2] != last['bounds'][1::2]:
        return None
    return numbers[-1]


def strip_scroll(nodes, anchor):
    rows = strip_rows(nodes, anchor)
    return rows[0] if len(rows) == 1 and rows[0].get('scrollable') else None


def reveal_evidence(nodes, observed_title_view=None):
    title, body = editor_fields(nodes, observed_title_view)
    return (title is not None, photo_count(nodes, title or body) is not None)


def diagnostics(nodes):
    return {'visible_nodes': [{k: (str(n[k])[:240] if k in ('text', 'description') and n.get(k) else n.get(k))
                               for k in ('node', 'view', 'class', 'text', 'description', 'bounds',
                                         'clickable', 'editable', 'scrollable')}
                              for n in nodes if n.get('visible') and not n.get('password')][:120]}


def refuse_location(nodes):
    node = next((n for n in controls(nodes) if n.get('view') == XHS_ID + 'text_refuse'), None)
    return node if node and (node.get('text') or '').strip() == '取消' else None


def album_next(nodes, count):
    labels = ('下一步', f'下一步({count})', f'下一步（{count}）', '完成')
    matches = [n for n in controls(nodes) if n.get('clickable')
               and any(re.sub(r'\s+', '', str(n.get(k) or '')) in labels for k in ('text', 'description'))]
    return matches[0] if len(matches) == 1 else None
