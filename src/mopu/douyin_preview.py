"""Read a Douyin photo editor observation without issuing phone input."""
from .targets import elements
from .publish_recipes import rules
from .publish_recovery import douyin_own_search_match

PLUGIN = 'm.l.plugin.tools_plugin:id/'
RESUME_POPUP = 'douyin_resume_editor'
DOUYIN = 'com.ss.android.ugc.aweme'


def resume_popup(nodes):
    """Identify the 31.7.1 continuation prompt, even if no safe close exists."""
    from .publish_gallery import inside

    own = [n for n in nodes if n.get('package') == DOUYIN and n.get('visible')]
    heading = [n for n in own if n.get('text') in ('继续编辑作品吗？', '继续编辑作品吗?')]
    save = [n for n in own if '存草稿' in (n.get('text'), n.get('description'))]
    edit = [n for n in own if '去编辑' in (n.get('text'), n.get('description'))]
    if not heading and not (save and edit):
        return None, None
    for matches, view, cls in ((heading, 'title', 'TextView'), (save, 'cv', 'Button'),
                               (edit, 'cx', 'Button')):
        if (len(matches) != 1 or matches[0].get('view') != DOUYIN + ':id/' + view
                or matches[0].get('class') != 'android.widget.' + cls):
            return RESUME_POPUP, None
    cancel = [n for n in own if n.get('description') == '取消']
    if len(cancel) != 1:
        return RESUME_POPUP, None

    def box(node):
        b = node.get('bounds')
        if (isinstance(b, (list, tuple)) and len(b) == 4
                and all(type(x) is int for x in b) and b[0] < b[2] and b[1] < b[3]):
            return b

    prohibited = [box(n) for n in (save[0], edit[0])]
    if not box(cancel[0]) or not all(prohibited):
        return RESUME_POPUP, None

    possible = [cancel[0]] if cancel[0].get('clickable') else [
        n for n in own if box(n) and inside(cancel[0], box(n))]
    targets = [n for n in possible if n.get('clickable')
               and not any(inside(button, box(n)) for button in (save[0], edit[0]))]
    if len(targets) != 1:
        return RESUME_POPUP, None
    target = targets[0]
    x, y, right, bottom = box(target)
    if (not target.get('enabled') or target.get('editable') or target.get('password')
            or any(target.get(k) not in (None, '', 'null', '取消') for k in ('text', 'description'))
            or any(x < r and l < right and y < b and t < bottom for l, t, r, b in prohibited)):
        return RESUME_POPUP, None
    return RESUME_POPUP, target


def check_work(content, title, account):
    package = 'com.ss.android.ugc.aweme'
    namespaces = (package + ':id/', package + '.search_lite_plugin:id/')
    nodes = [dict(visible=True, package=package, view=f['id'], text=f.get('text'))
             for f, _, enabled in elements(content)
             if enabled and f.get('id', '').startswith(namespaces)]
    found = douyin_own_search_match(nodes, title, account)
    return {'status': 'found' if found else 'unverified'}


def check_preview(content, review):
    if not isinstance(review, dict) or not all(
            isinstance(review.get(key), str) and review[key].strip() for key in ('title', 'body')):
        raise ValueError('需要定稿标题和正文')
    images = review.get('images')
    if not isinstance(images, list) or not 1 <= len(images) <= 18:
        raise ValueError('需要定稿的有序配图列表')
    rows = list(elements(content))

    def controls(resource, kind, label=None):
        return [(fields, bounds) for fields, bounds, enabled in rows if enabled
                and fields.get('id') == rules('douyin')['controls'].get(resource, PLUGIN + resource) and fields['type'] == kind
                and (label is None or fields.get('label') == label)]

    def matches(field, value):
        return [f.get('text') for f, _ in controls(field, 'EditText')] == [value]

    # The large cover has the same resource id as the photo strip. Count
    # only distinct thumbnail bounds in the row anchored by the photo picker.
    boxes = photo_strip(content)
    count = len(boxes) if boxes is not None else None
    checks = dict(title=matches('et_title_editor', review['title']),
                  body=matches('edt_content_editor', review['body']),
                  photos=count == len(images),
                  # Douyin has labelled this button 发布 and, since late 2026, 发作品.
                  editor=len(controls('publish_container', 'FrameLayout', '发布')
                             + controls('publish_container', 'FrameLayout', '发作品')) == 1)
    return {'status': 'preview' if all(checks.values()) else 'unverified',
            'checks': checks, 'visible_photos': count}

def photo_strip(content):
    rows = [(f, box) for f, box, enabled in elements(content)
            if enabled and f['type'] == 'ImageView']
    anchors = [box for f, box in rows if f.get('id') == PLUGIN + 'open_photo_select_page'
               and f.get('label') == '重新选择照片']
    if len(anchors) != 1:
        return None
    return sorted({box for f, box in rows if f.get('id') == PLUGIN + 'images_thumbnail'
                   and f.get('label') == '图片' and box[1:] == anchors[0][1:]})
