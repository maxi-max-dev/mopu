"""Scope the live picker and identify a signed image by its rendered thumbnail."""
import asyncio
import math
import re

from .publish_recipes import control, rules

DOUYIN = 'com.ss.android.ugc.aweme'
PLUGIN = 'm.l.plugin.tools_plugin:id/'
XHS = 'com.xingin.xhs'
XHS_ID = XHS + ':id/'
UNCONFIRMED_ACTION = '动作未被确认；先观察结果，不重放'


def thumbnail_score(image, source):
    from PIL import Image, ImageChops, ImageOps, ImageStat
    # Ignore the selection badge, cell gutters and video labels.
    reduced = image.convert('RGB').resize((72,72),Image.Resampling.LANCZOS)
    sample = (5,15,66,67)
    target = reduced.crop(sample)
    scores = []
    for center in (0.5,0.0):
        ref = ImageOps.fit(source.convert('RGB'), image.size, method=Image.Resampling.LANCZOS,
                           centering=(0.5,center)).resize((72,72),Image.Resampling.LANCZOS).crop(sample)
        contrast = sum(ImageStat.Stat(ref).stddev)/3
        if contrast < 8:
            continue
        diff = ImageStat.Stat(ImageChops.difference(target,ref)).rms
        scores.append(math.sqrt(sum(x*x for x in diff)/3)/contrast)
    return min(scores,default=float('inf'))


def identify_tile(frame_path, reference_path, tiles):
    from PIL import Image
    with Image.open(frame_path) as frame, Image.open(reference_path) as reference:
        scores = []
        for node in tiles:
            x,y,r,b = node['bounds']
            if x < 0 or y < 0 or r > frame.width or b > frame.height or min(r-x,b-y)<48:
                continue
            if not 0.88 <= (r-x)/(b-y) <= 1.13:
                continue
            scores.append((thumbnail_score(frame.crop((x,y,r,b)),reference),node))
        scores.sort(key=lambda item:item[0])
        if not scores:
            return None
        best = scores[0][0]
        gap = scores[1][0] - best if len(scores) > 1 else float('inf')
        # A close match with a clear margin, or a slightly looser match that
        # every other tile misses by a wide margin (Douyin re-encodes tiles).
        if (best <= 0.28 and gap >= 0.18) or (best <= 0.40 and gap >= 0.5):
            return scores[0][1]
        return None


def inside(node, box):
    l,t,r,b = node['bounds']
    x,y,x2,y2 = box
    return x<=l<r<=x2 and y<=t<b<=y2


def _clickable(node):
    return node.get('clickable') and node.get('enabled') and not node.get('password')


def _douyin_nodes(nodes):
    return [n for n in nodes if n.get('visible') and n.get('package') == DOUYIN
            and n.get('enabled') and not n.get('password') and n.get('bounds')]


def douyin_album_entry(nodes):
    """Choose the clickable album control, not its duplicate text child."""
    labels = [n for n in _douyin_nodes(nodes)
              if any(n.get(key) == '相册' for key in ('text', 'description'))]
    buttons = [n for n in labels if _clickable(n) and not n.get('editable')]
    if len(buttons) == 1 and all(inside(n, buttons[0]['bounds']) for n in labels):
        return buttons[0]
    return None


def douyin_album_header(nodes):
    """The album title is a non-clickable child of the known dropdown."""
    own = _douyin_nodes(nodes)
    toggles = [n for n in own if n.get('view') == control('douyin', 'change_album_layout') and _clickable(n)]
    titles = [n for n in own if n.get('view') == control('douyin', 'tv_title')
              and any(inside(n, toggle['bounds']) for toggle in toggles)]
    if len(toggles) == len(titles) == 1:
        return str(titles[0].get('text') or '').strip(), toggles[0]
    return None, None


def _counted_next(nodes):
    # At zero selections the same footer can be disabled but still readable.
    own = [n for n in nodes if n.get('visible') and n.get('package') == DOUYIN
           and not n.get('password') and n.get('bounds')]
    containers = [n for n in own if n.get('view') == control('douyin', 'sure_view_container')]
    labels = [n for n in own if n.get('view') == control('douyin', 'sure_view')
              and any(inside(n, container['bounds']) for container in containers)]
    if len(containers) == len(labels) == 1:
        match = re.fullmatch(r'下一步(?:\s*[（(]\s*([0-9]+)\s*[）)])?', str(labels[0].get('text') or '').strip())
        if match:
            target = labels[0] if labels[0].get('enabled') and _clickable(containers[0]) else None
            return int(match[1] or 0), target
    return None, None


def _selected_count(nodes):
    """Selected photos in the album. Douyin numbers its 下一步 footer only for
    some counts: with nothing ticked the footer is hidden, and with one photo
    it reads a bare 下一步. Without a number, count the ticked grid badges."""
    numbers = {int(m[1]) for n in nodes
               if n.get('visible') and n.get('package') == DOUYIN and n.get('view') == control('douyin', 'sure_view')
               for m in [re.fullmatch(r'下一步\s*[（(]\s*([0-9]+)\s*[）)]', str(n.get('text') or '').strip())] if m}
    if len(numbers) > 1:
        return None
    if numbers:
        return numbers.pop()
    return sum('已选中' in str(n.get('description') or '') for n in nodes
               if n.get('visible') and n.get('package') == DOUYIN)


def douyin_album_next(nodes, folder, count):
    """Return the observed picker Next only after the exact count is read back."""
    title, _ = douyin_album_header(nodes)
    _, node = _counted_next(nodes)
    return node if title == folder and count > 0 and _selected_count(nodes) == count else None


def _folder_list(nodes):
    # The picker grid remains in the tree under the open dropdown and can
    # also be scrollable. Target only the observed album-list resource.
    lists = [n for n in nodes if n.get('view') == PLUGIN + 'image_album']
    return lists[0] if len(lists) == 1 else None


def _folder_titles(nodes, folder_list):
    return [n for n in nodes if n.get('view') == PLUGIN + 'image_name'
            and inside(n, folder_list['bounds'])]


def _folder_row(nodes, folder_list, titles, name, count):
    matches = [n for n in titles if n.get('text') == name]
    if not matches:
        return None, None
    if len(matches) != 1:
        return None, '本次导入的相册名称重复'
    title = matches[0]
    rows = [n for n in nodes if _clickable(n) and not n.get('editable') and not n.get('scrollable')
            and inside(n, folder_list['bounds']) and inside(title, n['bounds'])
            and n['bounds'][2]-n['bounds'][0] > n['bounds'][3]-n['bounds'][1]]
    if len(rows) != 1:
        return None, '未识别到本次相册的唯一点击控件'
    row = rows[0]
    counts = [n.get('text') for n in nodes if n.get('view') == PLUGIN + 'image_count'
              and inside(n, row['bounds'])]
    if counts != [str(count)]:
        return None, '本次导入的相册张数不匹配'
    return row, None


_MAX_FOLDER_SCROLLS = 8


async def select_douyin_album(screen, tree, folder, count, guard):
    title, toggle = douyin_album_header(tree['nodes'])
    if title not in ('所有照片', folder):
        return '当前未识别到抖音相册的文件夹入口'
    actual, _ = _counted_next(tree['nodes'])
    if actual not in (None, 0):
        return '相册已有选中照片，不能从空白状态开始核对本次导入'
    epoch = tree.get('control_epoch', 0)
    epoch_error = '切换文件夹期间副屏控制状态已变化'
    missing = '未读到本次导入的相册条目'
    last_page = None
    scroll_unconfirmed = False

    own = _douyin_nodes(tree['nodes'])
    # A fresh pick normally opens the list, but a prior lookup may have left
    # it open. Inspect that list instead of toggling it closed on retry.
    if _folder_list(own) is None:
        guard()
        await screen.dispatch('click', toggle)

    for attempt in range(_MAX_FOLDER_SCROLLS + 1):
        for _ in range(5):
            await asyncio.sleep(.25)
            guard()
            opened = await screen.tree()
            if opened.get('control_epoch', 0) != epoch:
                return epoch_error
            label, _ = douyin_album_header(opened['nodes'])
            if label not in (None, title):
                return '查找期间当前相册已变化'
            own = _douyin_nodes(opened['nodes'])
            folder_list = _folder_list(own)
            if folder_list is None:
                continue
            titles = _folder_titles(own, folder_list)
            page = tuple((n.get('text'), tuple(n['bounds'])) for n in titles)
            if page and page != last_page:
                break
        else:
            return missing

        row, error = _folder_row(own, folder_list, titles, folder, count)
        if error:
            return error
        if row is not None:
            guard()
            await screen.dispatch('click', row)
            for _ in range(5):
                await asyncio.sleep(.25)
                guard()
                after = await screen.tree()
                if after.get('control_epoch', 0) != epoch:
                    return epoch_error
                active, _ = douyin_album_header(after['nodes'])
                if (active == folder and _selected_count(after['nodes']) == 0
                        and _folder_list(_douyin_nodes(after['nodes'])) is None):
                    return None
            return '未读回本次文件夹标题和未选图状态'
        if scroll_unconfirmed or attempt == _MAX_FOLDER_SCROLLS or not folder_list.get('scrollable'):
            return missing
        guard()
        try:
            await screen.dispatch('scroll_forward', folder_list)
        except RuntimeError as exc:
            if str(exc) != UNCONFIRMED_ACTION:
                raise
            # Android can return false at the end of the list. Require a
            # changed list on readback and never replay an unconfirmed scroll.
            scroll_unconfirmed = True
        last_page = page
    return missing


def _marker_state(node):
    """Read a picker badge, not an arbitrary number elsewhere in the cell."""
    desc = str(node.get('description') or '')
    if '未选中' in desc:
        return False
    for field in ('text', 'description'):
        value = str(node.get(field) or '').strip(' ,，')
        number = re.fullmatch(r'(?:已选中[ ,，]*)?([1-9][0-9]*)(?:[ ,，]*已选中)?', value)
        if number:
            return int(number[1])
    return True if '已选中' in desc else None


def _xhs_nodes(nodes):
    return [n for n in nodes if n.get('visible') and n.get('package') == XHS
            and n.get('enabled') and not n.get('password') and n.get('bounds')]


def xhs_album_header(nodes):
    own = _xhs_nodes(nodes)
    toggles = [n for n in own if n.get('view') == control('xhs', 'albumPopLayout') and _clickable(n)]
    titles = [n for n in own if n.get('view') == control('xhs', 'albumNameTv')
              and any(inside(n, toggle['bounds']) for toggle in toggles)]
    if len(toggles) == len(titles) == 1:
        return str(titles[0].get('text') or '').strip(), toggles[0]
    return None, None


def _xhs_folder_labels(nodes, toggle, folder):
    return [n for n in nodes if n.get('text') == folder and not inside(n, toggle['bounds'])]


def _xhs_folder_row(nodes, toggle, folder, count):
    # The bridge exposes a flat tree. Require one horizontal clickable row
    # containing separate passive name and count labels below the header.
    labels = _xhs_folder_labels(nodes, toggle, folder)
    if len(labels) != 1 or labels[0].get('clickable') or labels[0].get('editable'):
        return None
    label = labels[0]
    rows = [n for n in nodes if _clickable(n) and not n.get('editable') and not n.get('scrollable')
            and all(n.get(k) in (None, '', 'null') for k in ('text', 'description'))
            and n.get('view') not in {XHS_ID + view for view in
                                      ('thumbnailIv', 'selectableLayout', 'materialSelectItem')}
            and n['bounds'][1] >= toggle['bounds'][3]
            and n['bounds'][2]-n['bounds'][0] > n['bounds'][3]-n['bounds'][1]
            and n['bounds'] != label['bounds'] and inside(label, n['bounds'])]
    if len(rows) != 1:
        return None
    row = rows[0]
    counts = []
    for n in nodes:
        if n is label or n.get('clickable') or n.get('editable') or not inside(n, row['bounds']):
            continue
        match = re.fullmatch(r'([0-9]+)(?:\s*(?:张(?:照片|图片)?|照片|图片))?',
                             str(n.get('text') or '').strip())
        if match:
            counts.append(match[1])
    return row if counts == [str(count)] else None


def _xhs_album_failure(tree, reason):
    return {'verified': False, 'reason': reason,
            'visible_nodes': [{k: n.get(k) for k in ('view', 'text', 'description', 'bounds', 'clickable')}
                              for n in tree['nodes'] if n.get('visible') and not n.get('password')]}


def _xhs_badge_marks(nodes, box):
    numbers, checked = set(), False
    for n in nodes:
        if inside(n, box):
            mark = _marker_state(n)
            if type(mark) is int:
                numbers.add(mark)
            elif mark is True or (mark is not False and (n.get('selected') or n.get('checked'))):
                checked = True
    return numbers, checked


def _xhs_grid_ready(nodes, folder):
    title, toggle = xhs_album_header(nodes)
    own = _xhs_nodes(nodes)
    return (title == folder and not _xhs_folder_labels(own, toggle, folder)
            and any(n.get('view') == control('xhs', 'mediaRv') for n in own))


async def select_xhs_album(screen, tree, folder, count, guard):
    title, toggle = xhs_album_header(tree['nodes'])
    if not toggle:
        return _xhs_album_failure(tree, '当前未识别到小红书相册文件夹入口')
    epoch = tree.get('control_epoch', 0)
    changed = '切换文件夹期间副屏控制状态已变化'

    def empty_grid(nodes):
        own = _xhs_nodes(nodes)
        return not any(any(_xhs_badge_marks(own, n['bounds'])) for n in own
                       if n.get('view') == control('xhs', 'selectableLayout'))

    if not empty_grid(tree['nodes']):
        return _xhs_album_failure(tree, '相册已有选中照片，不能从空白状态开始核对本次导入')
    if title not in (rules('xhs')['album_root'], folder):
        return _xhs_album_failure(tree, '当前未读到「全部」或本次导入的相册标题')

    async def click(node, observed):
        guard()
        try:
            # Anonymous list rows can be recycled in place. Pin the whole
            # snapshot, including the name and count that justified the click.
            await screen.dispatch('click', node, snapshot=observed['snapshot'])
        except RuntimeError as exc:
            if str(exc) != UNCONFIRMED_ACTION:
                raise
            # The action may have happened. Read back state, never retry it here.

    own = _xhs_nodes(tree['nodes'])
    if not _xhs_folder_labels(own, toggle, folder):
        await click(toggle, tree)
    opened = tree
    for _ in range(5):
        await asyncio.sleep(.25)
        guard()
        opened = await screen.tree()
        if opened.get('control_epoch', 0) != epoch:
            return _xhs_album_failure(opened, changed)
        active, header = xhs_album_header(opened['nodes'])
        # Xiaohongshu hides the album header while its folder list is open;
        # only a different visible title means the album changed.
        if active not in (None, title):
            return _xhs_album_failure(opened, '查找期间当前相册已变化')
        row = _xhs_folder_row(_xhs_nodes(opened['nodes']), header or toggle, folder, count)
        if row is not None:
            break
    else:
        return _xhs_album_failure(opened, '未识别到本次导入相册的唯一文件夹行及匹配张数')

    await click(row, opened)
    after = opened
    for _ in range(5):
        await asyncio.sleep(.25)
        guard()
        after = await screen.tree()
        if after.get('control_epoch', 0) != epoch:
            return _xhs_album_failure(after, changed)
        if _xhs_grid_ready(after['nodes'], folder) and empty_grid(after['nodes']):
            return None
    return _xhs_album_failure(after, '未读回本次小红书文件夹标题和未选图状态')


def _douyin_cells(nodes):
    """Find image-sized squares with a selection badge in their top-right corner."""
    squares = []
    for tile in nodes:
        if not _clickable(tile):
            continue
        x, y, r, b = tile['bounds']
        w, h = r-x, b-y
        if min(w, h) < 48 or not 0.88 <= w/h <= 1.13:
            continue
        corner = (x + w/2 - 1, y, r, y + h/2 + 1)
        squares.append((tile, [n for n in nodes if inside(n, corner)]))
    # Learn the badge's current resource ID from labelled cells, never from
    # a hard-coded obfuscated ID. Already-selected cells may just show digits.
    def labelled(n):
        return any(s in str(n.get('description') or '') for s in ('未选中', '已选中'))

    badge_views = {n['view'] for _, corner in squares for n in corner if labelled(n) and n.get('view')}
    result = []
    for tile, corner in squares:
        badges = [n for n in corner if labelled(n)
                  or (n.get('view') in badge_views and type(_marker_state(n)) is int)]
        if not badges:
            continue
        # Even an ambiguous/no-checkbox cell must participate in image matching,
        # or a duplicate there could make a different cell look unique.
        badge = badges[0] if len(badges) == 1 else None
        controls = [n for n in corner if badge is not None and _clickable(n)
                    and inside(badge, n['bounds'])]
        result.append((tile, controls[0] if len(controls) == 1 else None, badge))
    return result


def _read_douyin_marker(nodes, tile, target, badge):
    # The badge may become numeric after the click. Require the same cell and
    # badge slot in the flat accessibility snapshot, not a check elsewhere.
    if not any(n['bounds'] == tile['bounds'] and n.get('view') == tile.get('view')
               and _clickable(n) for n in nodes):
        return None
    markers = [n for n in nodes if inside(n, target['bounds'])
               and n.get('view') == badge.get('view')
               and (badge.get('view') or n['bounds'] == badge['bounds'])
               and _marker_state(n) is not None]
    return _marker_state(markers[0]) if len(markers) == 1 else None


ANDROID_PICKER_PACKAGES = frozenset({
    'com.google.android.providers.media.module', 'com.android.providers.media.module',
    'com.google.android.photopicker', 'com.android.photopicker',
})


def android_picker_package(nodes):
    for n in nodes:
        pkg=n.get('package')
        if n.get('visible') and pkg in ANDROID_PICKER_PACKAGES and n.get('view') in {
                pkg+':id/picker_tab_recyclerview',pkg+':id/icon_thumbnail',pkg+':id/photopicker',
                pkg+':id/picker_fragment_container',pkg+':id/photo_grid'}:
            return pkg
    return None


async def fresh_frame(screen, guard):
    import asyncio
    transport=screen.transport
    before=screen.framepath.stat().st_mtime_ns if screen.framepath.exists() else 0
    for i in range(100):
        guard()
        if transport.video.done():
            raise ValueError('副屏视频已关闭')
        if i in (0,40):
            transport.cw.write(bytes([17]))
            await asyncio.wait_for(transport.cw.drain(),3)
        if screen.framepath.exists() and screen.framepath.stat().st_mtime_ns>before:
            return screen.framepath
        await asyncio.sleep(.05)
    raise ValueError('未取得副屏最新画面')


async def pick_visible_image(screen, package, name, reference, order, guard, *, album_scope=None, note_attempt=None):
    tree = await screen.tree()
    xhs_album = album_scope and package == XHS
    if album_scope:
        album, epoch = album_scope
        ready = (_xhs_grid_ready(tree['nodes'], album) if xhs_album else
                 douyin_album_header(tree['nodes'])[0] == album and _selected_count(tree['nodes']) == order - 1)
        if not ready or tree.get('control_epoch', 0) != epoch:
            return {'verified':False,'reason':'文件夹、选图数量或副屏控制状态已变化，停止按序选图'}
    nodes = [n for n in tree['nodes'] if n.get('visible') and n.get('package')==package]
    # Resolve the actual visual cell first; a checkbox alone has no image identity.
    thumbnails={'thumbnailIv','icon_thumbnail','thumbnail','iv_image','image_thumbnail','iv_cover','cover'}
    tiles=[n for n in nodes if (n.get('view') or '').split('/')[-1] in thumbnails]
    cells = _douyin_cells(nodes) if not tiles and package == DOUYIN else []
    if cells:
        tiles = [cell[0] for cell in cells]
    if not tiles:
        return {'verified':False,'reason':'当前页面没有可识别的图片格子'}
    # The grid can still be animating (folder switch, selection tray), so
    # compare a few fresh frames before giving up. Thresholds are unchanged.
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(.4)
        frame=await fresh_frame(screen,guard)
        tile=identify_tile(frame,reference,tiles)
        if tile is not None:
            break
    if tile is None:
        return {'verified':False,'reason':'当前屏没有唯一匹配这张定稿图片的缩略图','name':name}
    latest = await screen.tree()
    if latest['snapshot'] != tree['snapshot'] or (album_scope and latest.get('control_epoch', 0) != epoch):
        return {'verified':False,'reason':'图片列表已变化，请重新观察'}
    box=tile['bounds']
    if xhs_album:
        own = _xhs_nodes(nodes)
        controls = [n for n in own if n.get('view') == control('xhs', 'selectableLayout')
                    and _clickable(n) and inside(n, box)]
        if len(controls) != 1:
            return {'verified':False,'reason':'匹配图片没有唯一的勾选区'}
        target = controls[0]
        already_marked = any(_xhs_badge_marks(own, target['bounds']))

        def marked(cellnodes):
            own = _xhs_nodes(cellnodes)
            if not all(any(n.get('view') == before.get('view') and n['bounds'] == before['bounds']
                           for n in own) for before in (tile, target)):
                return False
            numbers, checked = _xhs_badge_marks(own, target['bounds'])
            return numbers == {order} if numbers else checked
    elif cells:
        _, target, badge = next(cell for cell in cells if cell[0] is tile)
        if target is None:
            return {'verified':False,'reason':'匹配图片没有唯一的勾选区'}
        def marked(cellnodes):
            state = _read_douyin_marker(cellnodes, tile, target, badge)
            return state is True or state == order
        already_marked = _marker_state(badge) is not False
    else:
        controls=[n for n in nodes if inside(n,box) and
                  (n.get('view') or '').split('/')[-1] in {'selectableLayout','check_icon','checkbox','check_box'}]
        target=next((n for n in controls if n.get('clickable')),tile)
        def marked(cellnodes):
            return any(n.get('selected') or n.get('checked') or
                       str(n.get('text'))==str(order) or '已选中' in str(n.get('description') or '')
                       for n in cellnodes if inside(n,box))
        already_marked = marked(nodes)
    if already_marked:
        return {'verified':False,'reason':'匹配图片已有选中标记，需核对原选择'}
    guard()
    if note_attempt:
        note_attempt()
    try:
        if xhs_album:
            await screen.dispatch('click', target, snapshot=latest['snapshot'])
        else:
            await screen.dispatch('click',target)
    except RuntimeError as exc:
        if not xhs_album or str(exc) != UNCONFIRMED_ACTION:
            raise
    for _ in range(5):
        await asyncio.sleep(.25)
        guard()
        current = await screen.tree()
        if album_scope and current.get('control_epoch', 0) != epoch:
            break
        readback = current['nodes']
        after = [n for n in readback if n.get('visible') and n.get('package')==package]
        ready = (not album_scope or (_xhs_grid_ready(readback, album) if xhs_album else
                                     douyin_album_next(readback, album, order)))
        if ready and marked(after):
            return {'verified':True,'name':name,'count':order}
    return {'verified':False,'selection_uncertain':True,'reason':'点击后未能读回选中标记，请检查已选照片'}
