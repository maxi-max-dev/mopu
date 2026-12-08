"""Resume one signed manuscript on its original display task after an interruption."""
import time
import math
import re

MANAGERS = {'作品管理','笔记管理','内容管理','投稿管理','我的作品','我的笔记','作品列表','笔记列表'}
PANES = {'works': {'全部', '全部作品', '全部笔记', '已发布'}, 'review': {'审核中', '待审核'}}
PROFILE_MENU = {'我','我的','返回','关闭','取消','更多','更多菜单','菜单','打开菜单','展开菜单',
                '全部服务','数据中心','笔记数据','作品数据','作品分析','稿件管理','内容分析','筛选','全部状态','作品状态','审核状态','关闭弹窗','稍后再看','暂不查看','侧边栏','打开侧边栏','更多功能','全部功能','功能中心','创作服务','创作者服务中心',
                '创作者中心','抖音创作者中心','创作中心','专业号中心','个人菜单',
                '导航栏左侧按钮','个人页更多','作品','笔记','搜索','搜索笔记','搜索作品'}
EMPTY = {'暂无作品', '暂无笔记', '暂无审核中的作品', '暂无审核中的笔记'}


def start_recovery(queue, task, document, agent, ticket):
    auth = (ticket or {}).get('reconcile')
    if not auth:
        return False
    now = time.time()
    original = task['publish_review']
    if (not isinstance(auth, dict) or ticket.get('resume_task') != task['id']
            or ticket.get('resume_after') != task.get('guided_resume_at')
            or auth.get('task_version') != queue.review_version(task)
            or agent != task.get('agent') or task.get('status') not in ('blocked','unverified')
            or task.get('user_held') or task.get('deleted_at')
            or task.get('execution_mode') != 'background'
            or any(document[k] != original.get(k) for k in ('job_id','platform','version_id','account','images'))):
        raise PermissionError('待查任务、版本、归属或停止状态已变化')
    issued = auth.get('issued_at')
    queue.validate_chat_time(issued)
    until = auth.get('expires_at')
    if type(until) not in (float,int) or not math.isfinite(until) or not issued <= now < until <= issued + 3600:
        raise PermissionError('原任务核对授权已过期')
    limits = task['task_limits']
    if limits['call_ceiling'] - queue.total(task) < 2:
        raise PermissionError('原任务剩余操作次数不足')
    # Capture the original history as unknown. A later write-ahead attempt
    # cannot retroactively establish that this old portion was recorded.
    known_match = (task.get('publish_reconciliation') or {}).get('found', False)
    if 'deliveries' not in task:
        task['delivery_history_incomplete'] = True
    stage = dict(id='reconcile-' + auth['task_version'], source='review_publisher_reconciliation',
                 kind='stage', state='active', reviewed_at=now, start_total=queue.total(task),
                 ceiling=limits['call_ceiling'], budget=limits['call_ceiling']-queue.total(task),
                 max_deliveries=0, expires_at=min(until, document['expires_at']),
                 scope='本人作品及审核记录核对')
    task.setdefault('reviews', []).append(stage)
    limits['expires_at'] = stage['expires_at']
    task.update(status='queued', stop_reason='', action='等待主编在原副屏核对作品和审核记录', guided_resume_at=now)
    task['publish_reconciliation'] = {'stage':stage['id'], 'panes':{}, 'found':known_match}
    queue.save()
    return True


def tab_label(value):
    # The apps expose, for example, “审核中（0）” as a single tab label.
    value = re.sub(r'[，,]\s*(?:按钮|标签|选项卡)$','',value).strip()
    match = re.fullmatch(r'(.+?)[（(](\d+)[）)]',value)
    return (match[1].strip(),int(match[2])) if match else (value,None)


def authored_section(label):
    return re.fullmatch(r'(作品|笔记|私密|私密作品|私密笔记)(?:\s*[（(]?\d+[）)]?)?', label) is not None


def owner_profile(labels, account):
    return bool(account and account in labels and labels.intersection({'编辑资料','编辑主页','编辑个人资料'}))


def control_name(label):
    return re.sub(r'[,，]?\s*按钮[,，]?$', '', str(label or '').strip()).strip()


def work_scope_point(node, names, size):
    if node.get('clickable') or node.get('package') != 'com.ss.android.ugc.aweme':
        return None
    if control_name(node.get('description')) != '作品' and control_name(node.get('text')) != '作品':
        return None
    if '选择搜索范围' not in {control_name(name) for name in names}:
        return None
    bounds = node.get('bounds')
    if not size or not isinstance(bounds,(list,tuple)) or len(bounds) != 4:
        return None
    x,y,right,bottom = bounds
    w,h = size
    if not (0 <= x < right <= w and 0 <= y < bottom <= h and right-x < w/2 and bottom-y < h/5):
        return None
    return ((x+right)//2, (y+bottom)//2)


def own_work_thumbnail(node, names, account):
    # The Douyin profile grid exposes a preview as an unlabeled app-owned
    # ImageView. Opening the observed preview does not change the work.
    return (owner_profile(names, account)
            and node.get('view') == 'com.ss.android.ugc.aweme:id/idl'
            and node.get('package') == 'com.ss.android.ugc.aweme'
            and not node.get('editable') and not node.get('password')
            and not any(node.get(k) not in (None,'','null') for k in ('text','description')))


def author_history_target(labels, names, account):
    if owner_profile(names, account) and any(authored_section(label) for label in labels):
        return True
    if '我知道了' in labels and '恭喜你成功开通数据看板' in names:
        return True
    menu = {control_name(name) for name in names}
    controls = {control_name(label) for label in labels}
    if '选择搜索范围' in menu and '作品' in controls:
        return True
    if '系统消息' in controls and '消息' in menu:
        return True
    if any(re.fullmatch(r'消息[，,]\s*\d+\s*条未读[，,]?(?:按钮)?', label) for label in labels):
        return True
    return bool(labels.intersection({'消息','系统通知','审核通知','审核结果','作品通知','我的草稿'}))


def owner_query(labels):
    # Mixed own-profile search is fine for discovery. A miss there is never
    # used by classify_list to release a send.
    if any(re.fullmatch(r'搜索(?:你|我)(?:发布|发)过?的(?:作品|视频|图文)', label or '') for label in labels):
        return True
    return bool(labels.intersection(MANAGERS) or any(
        re.fullmatch(r'搜索我的(?:笔记|作品)(?:[/、](?:收藏|赞过|喜欢))*', label or '')
        for label in labels))


def filled_search_target(original, nodes, package, title):
    # Submitting the IME action on a freshly matched field keeps it inside
    # this app and display, including when both secondary keyboards are open.
    matches = [n for n in nodes if n.get('visible') and n.get('enabled') and n.get('editable')
               and not n.get('password') and n.get('package') == package and n.get('text') == title
               and n.get('view') == original.get('view') and n.get('bounds') == original.get('bounds')]
    return matches[0] if len(matches) == 1 else None


def douyin_own_search_match(nodes, title, account):
    """A single personal works result. Likes and global search have different headings."""
    package = 'com.ss.android.ugc.aweme'
    if not title or not account:
        return False

    def values(view):
        return [n.get('text') or '' for n in nodes if n.get('visible')
                and n.get('package') == package and n.get('view') == view]

    headers = values(package + '.search_lite_plugin:id/search_more_desc')
    if [h for h in headers if h != '视频、用户、音乐、话题、地点等'] != ['找到你发过的1个相关视频']:
        return False
    queries = values(package + ':id/et_search_kw')
    if len(queries) != 1 or not queries[0].strip() or not title.startswith(queries[0]):
        return False
    descriptions = values(package + ':id/desc')
    if values(package + ':id/2y') != [account] or len(descriptions) != 1:
        return False
    caption = descriptions[0]
    # Douyin joins a title ending in punctuation directly to the first paragraph.
    return (caption == title or caption.startswith(title + '\n') or
            (title[-1] in '。！？!?' and caption.startswith(title)))


def classify_list(nodes, title, account=None, submitted_owner_query=False):
    """Accept only a scoped creator list. A partial feed never proves absence."""
    visible = [n for n in nodes if n.get('visible')]
    if douyin_own_search_match(visible, title, account):
        return 'works', 'found'
    labels = {str(n.get(k) or '').strip() for n in visible for k in ('text','description')}
    selected = {str(n.get(k) or '').strip() for n in visible if n.get('selected') or n.get('checked')
                for k in ('text','description')}
    if (submitted_owner_query and title in labels and '没找到我的笔记' in labels
            and (any(re.fullmatch(r'笔记\s*[·•]?\s*0', label) for label in labels)
                 or {'已选定笔记','笔记','0'}.issubset(labels))
            and not labels.intersection({'加载中','正在加载','加载失败','网络异常','重试'})):
        return 'works', 'absent'
    if not labels.intersection(MANAGERS):
        if (owner_profile(labels, account) and any(authored_section(label) for label in selected)
                and any(n.get(k) == title for n in visible if not n.get('editable')
                        for k in ('text', 'description'))):
            return 'works', 'found'
        return None, 'unverified'
    selected_tabs = [tab_label(label) for label in selected]
    panes = [p for p,names in PANES.items() if any(label in names for label,_ in selected_tabs)]
    if len(panes) != 1:
        return None, 'unverified'
    pane = panes[0]
    if any(title in str(n.get(k) or '') for n in visible if not n.get('editable')
           for k in ('text','description')):
        return pane, 'found'
    if labels.intersection({'加载中','正在加载','加载失败','网络异常','重试'}):
        return pane, 'unverified'
    inputs = [str(n.get('text') or '').strip() for n in visible if n.get('editable')]
    counts = {count for label,count in selected_tabs if label in PANES[pane] and count is not None}
    if not inputs and counts == {0}:
        return pane, 'absent'
    if inputs:
        absent = inputs == [title] and bool(labels.intersection({'无搜索结果','未找到相关作品','未找到相关笔记'}))
    else:
        absent = bool(labels.intersection({'暂无作品','暂无笔记'} if pane == 'works' else EMPTY))
    return pane, 'absent' if absent else 'unverified'

def owner_menu_target(route, node, nodes, size, package, account):
    # Used only when the editor identifies the visible menu icon in its fresh
    # profile screenshot. Never apply this fallback to an editor or feed.
    names = {n.get(k) for n in nodes if n.get('visible') and n.get('package') == package
             for k in ('text','description')}
    if (account not in names or not names.intersection({'编辑资料','编辑主页','编辑个人资料'})
            or not size or node.get('package') != package or not node.get('clickable')
            or node.get('editable') or node.get('password') or not node.get('enabled')
            or not node.get('visible')):
        return False
    box = node.get('bounds')
    if not isinstance(box,(list,tuple)) or len(box) != 4:
        return False
    x,y,right,bottom = box
    w,h = size
    if not (0 <= x < right <= w and 0 <= y < bottom <= h * .26 and right-x <= w*.22 and bottom-y <= h*.12):
        return False
    return (route == 'xhs' and right <= w*.22) or (route == 'douyin' and x >= w*.84)
