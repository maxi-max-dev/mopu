"""Review-publisher entry point for the trusted Mac publishing worker.

Usage:

    python -m mopu.publish_worker --review-stdin

stdin (one JSON object):

    {"proof": {"payload": "...", "signature": "..."},
     "job_id": "...", "version_id": "...", "platform": "xhs", "account": "<publish_account_label>",
     "title": "...", "body": "...",
     "images": [{"path": "/abs/a.png", "sha256": "..."}]}

stdout: exactly one line of JSON:

    {"status": "published"|"draft"|"failed"|"blocked", "url"?, "evidence"?, "reason"?}

``published`` is only returned with a real work URL read back from the target
app. A draft, an editor page showing the title, or an unreadable result is
never reported as published.
"""
import asyncio
import base64
import hashlib
import json
import sys
import time
from pathlib import Path

from .client import call_tool
from .paths import default_state

PUBLISH_AGENT = 'mopu-publish-worker'
NAME = 'Mopu发布worker'
URL_RE = r'https?://[^\s]+'


class PopupHold(RuntimeError):
    pass


def load_review(document, material_root=None):
    """Validate the worker request and hash the local images it names."""
    required = {'proof', 'job_id', 'version_id', 'platform', 'account', 'title', 'body', 'images'}
    if not isinstance(document, dict) or set(document) != required:
        raise ValueError('请求只允许 ' + ', '.join(sorted(required)))
    images = document['images']
    if not isinstance(images, list) or not 1 <= len(images) <= 18:
        raise ValueError('images 必须为1至18项')
    rows = []
    for item in images:
        if not isinstance(item, dict) or set(item) != {'path', 'sha256'}:
            raise ValueError('images 每项只允许 path 与 sha256')
        path = Path(item['path'])
        if not path.is_absolute() or not path.is_file():
            raise ValueError(f'素材必须是已存在的绝对路径文件：{path}')
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != item['sha256']:
            raise PermissionError(f'素材与审稿记录哈希不一致：{path.name}')
        rows.append({'name': path.name, 'path': str(path), 'sha256': digest, 'bytes': len(data)})
    return {**document, 'images': rows}


def _payload_document(proof):
    text = base64.urlsafe_b64decode(proof['payload'] + '=' * (-len(proof['payload']) % 4))
    return json.loads(text.decode('utf-8'))


def ledger_attempted(state, task_id):
    """Read only the broker's atomically persisted task ledger."""
    try:
        data = json.loads((state/'queue.json').read_text())
        task = next(t for t in data['tasks'] if t['id'] == task_id)
        return bool(task.get('pending_delivery') or any(row.get('outcome') != 'not_sent'
                    for row in task.get('deliveries', [])))
    except (OSError, ValueError, KeyError, StopIteration, TypeError):
        return None


async def run_review(state, document, agent=PUBLISH_AGENT, *, guided=False, probe=False):
    progress = {'submit_rpc': False}
    try:
        result = await _run_review(state, document, agent, guided=guided, progress=progress)
    except Exception as exc:
        result = {'status':'failed', 'reason':f'{type(exc).__name__}: {exc}'[:400]}
    task_id = progress.get('task_id')
    ledger = ledger_attempted(state, task_id) if task_id else None
    # A timed-out submit RPC can still be running server-side. An empty ledger
    # proves no send only after close or a terminal status revoked its grant.
    attempted = (True if ledger is True else False if not progress['submit_rpc']
                 else ledger if progress.get('closed') or progress.get('submit_rejected') else None)
    result['send_attempted'] = attempted
    if progress.get('app_version'):
        result.setdefault('app_version', progress['app_version'])
    cleanup = result.get('preview_cleanup')
    cleanup_unconfirmed = result['status'] == 'preview' and cleanup is not None and not cleanup.get('cleaned')
    probe_failed = ((probe or progress.get('pairing_required'))
                    and result['status'] not in ('preview','published') and 'phone_locked' not in result.get('reason', ''))
    if attempted is False and (cleanup_unconfirmed or probe_failed):
        from .activity import send_notification
        # Avoid leaking draft text or account information to the notification hook.
        detail = cleanup if cleanup_unconfirmed else result
        nodes = detail.get('visible_nodes') or []
        selectors = sorted({str(n.get('view') or n.get('class') or '') for n in nodes})[:24]
        route = document.get('platform', '?') if isinstance(document, dict) else '?'
        version = result.get('app_version') or '未读到'
        reason = detail.get('reason') or result['status']
        identity = str(document.get('job_id', '')) if isinstance(document, dict) else ''
        import re
        reason = reason if re.fullmatch(r'[A-Za-z0-9_]{1,100}', reason) else '执行停止，请查看回执'
        event = 'mopu-preview-cleanup-' if cleanup_unconfirmed else 'mopu-probe-'
        title = 'Mopu 预览已通过，退出编辑页未确认' if cleanup_unconfirmed else 'Mopu 零发送预览未通过'
        step = '退出编辑页' if cleanup_unconfirmed else result.get('step', '启动')
        alert = await send_notification(state, event + hashlib.sha256(identity.encode()).hexdigest()[:20],
              title, f'{route} {version} / {step} / {reason[:240]}\n' +
              ('控件 ' + ', '.join(selectors) if selectors else '未读到控件；详见执行回执'))
        result['notification'] = alert['status']
    return result


async def _run_review(state, document, agent=PUBLISH_AGENT, *, guided=False, progress):
    """Actual executor: proof -> publish job -> import -> compose -> submit ->
    platform readback -> single-screen reclaim."""
    review = load_review(document)
    signed = _payload_document(review['proof'])
    for field in ('job_id', 'version_id', 'platform', 'account', 'title', 'body'):
        if signed.get(field) != review[field]:
            raise PermissionError(f'请求的 {field} 与已签名证明不一致；拒绝执行')
    signed_images = [{'name': row['name'], 'sha256': row['sha256']} for row in review['images']]
    if signed.get('images') != signed_images:
        raise PermissionError('请求的配图名称、顺序或哈希与已签名证明不一致；拒绝执行')
    preview = signed.get('intent') == 'preview'
    mode = 'draft' if preview else 'publish'
    platform = review['platform']
    identity = hashlib.sha256(review['job_id'].encode()).hexdigest()[:12]
    agent = f'{agent}-{platform}-{identity}'
    async def call(operation, **payload):
        if payload.get('send_key') or operation == 'submit':
            progress['submit_rpc'] = True
        from .mcp import BrokerRejected
        try:
            return await call_tool(state, agent, NAME, 'phone_publish', {'operation': operation, **payload})
        except BrokerRejected:
            if payload.get('send_key') or operation == 'submit':
                progress['submit_rejected'] = True
            raise
    # Leave room for independent screen cleanup inside the signed job window.
    deadline = min(time.time() + (870 if guided else 440), signed['expires_at'] - 10)
    while True:
        started = await call('start', proof=review['proof'], routes=[platform],
                             instruction=f"{'仅预览' if preview else '发布'}审稿 {review['job_id']} v{review['version_id']}")
        if not started.get('waiting'):
            break
        if time.time() + 2 >= deadline:
            return {'status':'blocked','reason':'同一应用的前一任务仍在使用副屏；本稿尚未执行'}
        await asyncio.sleep(2)
    job_id = started['job']['id']
    progress['task_id'] = started.get('task_id')
    try:
        for _ in range(100):
            status = (await call('status', job_id=job_id))['job']
            if status.get('phase') == 'ready':
                break
            if status.get('finished_at'):
                progress['closed'] = True
                return {'status':'blocked','reason':status.get('error') or '发布副屏启动失败'}
            await asyncio.sleep(0.3)
        else:
            return {'status':'blocked','reason':'等待专属副屏启动超时'}
        grant = await call('grant', job_id=job_id, platform=platform, account=review['account'],
                           title=review['title'], body=review['body'],
                           selected_materials=[{'name': r['name'], 'sha256': r['sha256'],
                                                'bytes': r['bytes']} for r in review['images']],
                           actions=[{'action': 'wait', 'seconds': 1}], mode=mode,
                           manuscript_sha256=_manuscript(review['title'], review['body']),
                           grant_key=(f"preview-{platform}-{identity}" if preview else f"pub-{platform}-{review['version_id']}"[:100]))
        opened = await call('open', job_id=job_id, platform=platform, mode=mode)
        progress.update(app_version=opened.get('app_version'), pairing_required=opened.get('pairing_required'))
        if opened.get('blocked'):
            return {'status': 'blocked', 'reason': opened['blocked'], 'app_version':opened.get('app_version'),
                    'visible_nodes':opened.get('visible_nodes', [])}
        from .publish_session import approved_session, serve

        async def scoped(operation, **args):
            return await call(operation, job_id=job_id, platform=platform,
                              grant_key=grant['grant_key'], mode=mode, **args)

        ticket = approved_session(state, review) if guided else None
        async def correction(step):
            if deadline-time.time() < 15:
                return None
            result = await serve(state, {**review, 'preview_only': preview}, scoped,
                                 timeout=min(90, deadline-time.time()-10), step=step)
            return result.get('target')

        if ticket and ticket.get('resume_task') and not signed.get('review_document_id'):
            # Only already-existing, explicitly reconciled legacy tasks.
            result = await serve(state, {**review, 'preview_only': preview}, scoped, timeout=max(1, deadline-time.time()))
        else:
            result = await _drive(state, agent, job_id, platform, grant, review, call, mode=mode,
                                  app_version=opened.get('app_version'), correction=correction if guided else None)
        if preview and result['status'] == 'preview':
            try:
                result['preview_cleanup'] = await scoped('cleanup_preview')
            except Exception as exc:
                result['preview_cleanup'] = {'cleaned':False, 'reason':'preview_cleanup_readback_failed',
                                             'error':f'{type(exc).__name__}: {exc}'[:160]}
        return {**result, 'app_version':opened.get('app_version')}
    finally:
        try:
            closed = await call('close', job_id=job_id, platform=platform)
            progress['closed'] = closed.get('status') not in ('starting', 'running')
        except Exception:
            try:
                job = (await call('status', job_id=job_id))['job']
                progress['closed'] = bool(job.get('finished_at'))
            except Exception:
                pass


def _manuscript(title, body):
    payload = json.dumps({'title': title, 'body': body}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


async def _xhs_enter_editor(tree, observe, click):
    """Advance only through positively identified post-picker screens."""
    from . import xhs_editor
    from .publish_recipes import locate

    seen = set()
    for attempt in range(8):
        nodes = tree['nodes']
        from .publish_recipes import popup
        popup_kind, refusal = popup(nodes, 'xhs')
        if popup_kind == 'unknown':
            return tree, 'unknown_popup'
        own = xhs_editor.controls(nodes)
        has_filter = any(n.get('text') == '滤镜' or n.get('description') == '滤镜' for n in own)
        if refusal:
            kind, target = 'location', refusal
        elif xhs_editor.capa_layout(nodes) or locate(own, {'label': '标题'}):
            return tree, None
        elif has_filter:
            kind, target = 'filter', locate(own, {'label': '下一步'})
        else:
            kind, target = None, None
        if target and kind not in seen and target.get('clickable'):
            seen.add(kind)
            result = await click(target)
            if not result.get('dispatched'):
                break
        if attempt < 7:
            await asyncio.sleep(.25)
            tree = await observe()
    return tree, 'xhs_editor_entry_unconfirmed'


async def _drive(state, agent, job_id, platform, grant, review, call, *, mode='publish', app_version=None, correction=None):
    from .publish_recipes import recipe, recipe_scope
    plan = recipe(platform, app_version, state / 'recipes' if state is not None else None)
    last_nodes = []
    async def recorded(operation, **payload):
        result = await call(operation, **payload)
        if operation == 'observe':
            last_nodes[:] = result['nodes']
        return result
    with recipe_scope(plan if 'platform' in plan else None):
        try:
            result = await _drive_plan(state, agent, job_id, platform, grant, review, recorded, plan,
                                       mode=mode, app_version=app_version, correction=correction)
        except PopupHold as exc:
            result = {'status':'blocked','reason':str(exc)}
    if result['status'] in ('failed', 'blocked') and 'visible_nodes' not in result:
        from .xhs_editor import diagnostics
        result.update(diagnostics(last_nodes))
    return result



async def _drive_plan(state, agent, job_id, platform, grant, review, call, plan, *, mode='publish', app_version=None, correction=None):
    """Walk the channel recipe: profile -> create -> images -> text -> preview
    -> one send -> own work-management readback.

    Each step reports exactly where it stopped. Nothing is guessed: an
    unlocatable control ends the run with that step named.
    """
    from .publish_recipes import douyin_photo_next, douyin_submit, locate, locate_profile_tab, rules, xhs_create_tab
    from .publish_gallery import XHS, douyin_album_entry, douyin_album_header, douyin_album_next, xhs_album_header
    from .publish_materials import import_folder
    from . import douyin_music as music, xhs_editor
    own_package = {'xhs': 'com.xingin.xhs', 'douyin': 'com.ss.android.ugc.aweme'}[platform]
    bounds = plan.get('readback', {'frames':3,'settle_ms':400,'outer_scrolls':1,'end_scrolls':3})
    count = len(review['images'])
    folder = import_folder(job_id, platform)
    scope = {'job_id': job_id, 'platform': platform, 'grant_key': grant['grant_key']}

    dismissed = set()

    async def observe(*, startup=False):
        from .douyin_preview import RESUME_POPUP
        from .mcp import BrokerRejected
        from .publish_recipes import popup, preview_home
        tree = await call('observe', job_id=job_id, platform=platform)
        for _ in range(4):
            kind, target = popup(tree['nodes'], platform)
            if not kind:
                return tree
            if kind == xhs_editor.RESUME_POPUP:
                if not startup:
                    raise PopupHold('xhs_resume_outside_startup')
                if not target or not tree.get('snapshot'):
                    raise PopupHold('xhs_resume_back_unconfirmed')
                if kind in dismissed:
                    raise PopupHold('xhs_resume_dialog_persisted')
                dismissed.add(kind)
                try:
                    result = await call('step', **scope, action='xhs_resume_back', mode=mode,
                                        node=target['node'], observed_target=target, snapshot=tree['snapshot'])
                except BrokerRejected:
                    raise PopupHold('xhs_resume_back_unconfirmed') from None
                if result.get('blocked') or not result.get('dispatched'):
                    raise PopupHold(result.get('blocked') or 'xhs_resume_back_unconfirmed')
                tree = await call('observe', job_id=job_id, platform=platform)
                if not preview_home(tree['nodes'], platform):
                    raise PopupHold('xhs_resume_back_home_unconfirmed')
                return tree
            if kind == RESUME_POPUP and not target:
                raise PopupHold('douyin_resume_close_unconfirmed')
            if kind == RESUME_POPUP and kind in dismissed:
                raise PopupHold('douyin_resume_dialog_persisted')
            if kind == 'unknown' or kind in dismissed or len(dismissed) >= 3:
                raise PopupHold('unknown_or_repeated_popup')
            dismissed.add(kind)  # Never replay this refusal if its ack is lost.
            try:
                result = await click(target)
            except BrokerRejected:
                if kind != RESUME_POPUP:
                    raise
                raise PopupHold('douyin_resume_close_unconfirmed') from None
            if kind == RESUME_POPUP and result.get('blocked'):
                raise PopupHold(result['blocked'])
            if not result.get('dispatched'):
                raise PopupHold('known_popup_dismissal_unconfirmed')
            if kind == RESUME_POPUP:
                tree = await call('observe', job_id=job_id, platform=platform)
                if popup(tree['nodes'], platform)[0] == kind:
                    raise PopupHold('douyin_resume_dialog_persisted')
                continue
            for _ in range(bounds['frames']):
                await asyncio.sleep(bounds['settle_ms']/1000)
                tree = await call('observe', job_id=job_id, platform=platform)
                if popup(tree['nodes'], platform)[0] != kind:
                    break
            else:
                raise PopupHold('known_popup_dismissal_unconfirmed')
        raise PopupHold('popup_chain_limit')

    def own_nodes(tree):
        return [n for n in tree['nodes'] if n.get('package') == own_package]

    async def assist(step):
        if correction is None or step not in ('profile','create','pick_images','title','body'):
            return None
        return await correction(step)

    def learned(step, node):
        # Persist candidate data only after independent readback. Never widen
        # the live broker's submission or navigation policy from a model reply.
        if state is None or not app_version or not node.get('view'):
            return
        from copy import deepcopy
        from .tasks import atomic
        from .publish_recipes import VERSION
        if not VERSION.fullmatch(app_version):
            return
        candidate = deepcopy(plan)
        candidate.update(app_version=app_version, candidate_step=step,
                         source='single-step recovery with fresh postcondition')
        for row in candidate['steps']:
            if row.get('key') == step:
                row['resource_ids'] = list(dict.fromkeys([*row.get('resource_ids', []), node['view']]))
        folder = state / 'recipe-candidates' / platform
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic(folder / f'{app_version}-{step}-{time.time_ns()}.json', candidate)

    async def read_compose():
        for i in range(bounds['frames']):
            if i:
                await asyncio.sleep(bounds['settle_ms']/1000)
            result = await call('compose', **scope)
            if result.get('preview_verified'):
                return result
        return result

    async def click(target):
        return await call('step', **scope, action='click', node=target['node'],
                          observed_target=target, mode=mode)

    async def douyin_prepare_music(tree):
        from .publish_recipes import popup
        status, target = music.edit_music(tree['nodes'])
        # The device-a can hand over the editor before its music row has settled.
        # Re-read only; nothing is clicked until one frame is classified.
        for _ in range(6):
            if status != 'unverified':
                break
            await asyncio.sleep(.5)
            tree = await call('observe', job_id=job_id, platform=platform)
            if popup(tree['nodes'], 'douyin')[0]:
                return tree, music.UNCONFIRMED, False
            status, target = music.edit_music(tree['nodes'])
        if status == 'absent':
            # Douyin's 6-image Infini editor can briefly show "选择音乐" before
            # its automatic soundtrack finishes attaching; re-read once read-only.
            await asyncio.sleep(1.2)
            tree = await call('observe', job_id=job_id, platform=platform)
            if popup(tree['nodes'], 'douyin')[0]:
                return tree, music.UNCONFIRMED, False
            status, target = music.edit_music(tree['nodes'])
            if status == 'absent':
                return tree, None, False
        if status != 'present':
            return tree, (music.AMBIGUOUS if status == 'ambiguous' else music.UNCONFIRMED), False
        # Let 6-image Infini editor entrance/touch-forbid settle before the single delete tap.
        await asyncio.sleep(.8)
        tree = await call('observe', job_id=job_id, platform=platform)
        if popup(tree['nodes'], 'douyin')[0]:
            return tree, music.UNCONFIRMED, False
        status, target = music.edit_music(tree['nodes'])
        if status == 'absent':
            return tree, None, False
        if status != 'present':
            return tree, (music.AMBIGUOUS if status == 'ambiguous' else music.UNCONFIRMED), False
        try:
            deleted = await click(target)
            if not (deleted.get('dispatched') and deleted.get('music_removed')):
                return tree, deleted.get('blocked') or music.UNCONFIRMED, True
            # Read the postcondition without auto-dismissing any new popup.
            tree = await call('observe', job_id=job_id, platform=platform)
        except (RuntimeError, OSError):
            return tree, music.UNCONFIRMED, True
        if popup(tree['nodes'], 'douyin')[0] or music.edit_music(tree['nodes'])[0] != 'absent':
            return tree, music.UNCONFIRMED, True
        return tree, None, True

    async def reveal(tree):
        target = xhs_editor.outer_scroll(tree['nodes'])
        if target is None:
            return {'verified': False, 'reason': 'xhs_editor_outer_scroll_unconfirmed',
                    **xhs_editor.diagnostics(tree['nodes'])}
        return await call('step', **scope, action='scroll_backward', node=target['node'],
                          observed_target=target, mode=mode)

    def editor_failure(step, result, reason):
        return {'status': 'failed', 'step': step, 'reason': result.get('reason') or reason,
                **{key: result[key] for key in ('visible_nodes', 'visible_photos', 'reasons', 'music_check') if key in result}}

    new_xhs = False
    repaired = {}
    preflight = {}
    for step in plan['steps']:
        key = step['key']
        if step['kind'] in ('submit', 'verify'):
            break
        if step['kind'] == 'pick':
            tree = await observe()
            header = douyin_album_header if platform == 'douyin' else xhs_album_header
            entry_title = rules(platform)['album_root']
            title, dropdown = header(tree['nodes'])
            if dropdown is None:
                # The creator can open directly into the picker or expose an entrance.
                entry = (douyin_album_entry(tree['nodes']) if platform == 'douyin' else
                         locate([n for n in tree['nodes'] if n.get('package') == XHS], step))
                if entry is None and step.get('resource_ids'):
                    entry = locate(own_nodes(tree), {'resource_ids':step['resource_ids']})
                if entry is None:
                    entry = await assist(key)
                    if entry:
                        repaired[key] = entry
                if entry is None:
                    return {'status':'blocked','step':step['key'],'reason':f'{platform}_album_entry_unconfirmed'}
                await call('step', job_id=job_id, platform=platform, action='click',
                           grant_key=grant['grant_key'], node=entry['node'],
                           observed_target=entry, mode=mode)
                for _ in range(5):
                    tree = await observe()
                    title, _ = header(tree['nodes'])
                    if title in (entry_title, folder):
                        break
                    await asyncio.sleep(.25)
                else:
                    return {'status':'blocked','step':step['key'],'reason':f'{platform}_album_not_open'}
            elif title not in (entry_title, folder):
                return {'status':'blocked','step':step['key'],'reason':f'{platform}_album_not_open'}
            for ordinal, item in enumerate(review['images'], 1):
                picked = await call('pick_material', job_id=job_id, platform=platform,
                                    grant_key=grant['grant_key'], name=item['name'])
                if not (picked.get('verified') and picked.get('name') == item['name']
                        and picked.get('count') == ordinal):
                    blocked = {'status':'blocked','step':step['key'],
                               'reason':picked.get('reason') or '相册未能核对此稿所选图片及顺序'}
                    if 'visible_nodes' in picked:
                        blocked['visible_nodes'] = picked['visible_nodes']
                    return blocked
            for repaired_key in ('create', key):
                if repaired_key in repaired:
                    learned(repaired_key, repaired.pop(repaired_key))
            continue
        if step['kind'] == 'text':
            tree = await observe()
            if platform == 'xhs' and step['field'] == 'title':
                tree, reason = await _xhs_enter_editor(tree, observe, click)
                if reason:
                    return editor_failure(step['key'], xhs_editor.diagnostics(tree['nodes']), reason)
                new_xhs = xhs_editor.capa_layout(tree['nodes'])
            if new_xhs:
                index = ('title', 'body').index(step['field'])
                node = xhs_editor.editor_fields(tree['nodes'])[index]
                if node is None and index == 0:
                    scroll = await reveal(tree)
                    if not scroll.get('verified'):
                        return editor_failure(step['key'], scroll, 'xhs_editor_scroll_unverified')
                    tree = await observe()
                    node = xhs_editor.editor_fields(tree['nodes'])[index]
            elif platform == 'xhs':
                node = locate([n for n in xhs_editor.controls(tree['nodes']) if n.get('editable')], step)
            else:
                node = locate(own_nodes(tree), step)
            if node is None and platform == 'douyin' and step['field'] == 'title':
                music_attempted = False
                if music.is_image_editor(tree['nodes']):
                    tree, reason, music_attempted = await douyin_prepare_music(tree)
                    if reason:
                        return {'status': 'blocked', 'step': 'douyin_edit_music', 'reason': reason}
                next_page = douyin_photo_next(tree['nodes'], count)
                if next_page:
                    advanced = await click(next_page)
                    if (next_page.get('view') == music.NEXT and not advanced.get('dispatched')
                            and advanced.get('blocked') == music.UNCONFIRMED and not music_attempted):
                        # Automatic soundtrack can attach right while advancing from an
                        # initially "选择音乐" editor; handle once if no delete was tried yet.
                        tree = await call('observe', job_id=job_id, platform=platform)
                        if music.is_image_editor(tree['nodes']) and music.edit_music(tree['nodes'])[0] == 'present':
                            tree, reason, music_attempted = await douyin_prepare_music(tree)
                            if reason:
                                return {'status': 'blocked', 'step': 'douyin_edit_music', 'reason': reason}
                            next_page = douyin_photo_next(tree['nodes'], count)
                            if not next_page:
                                return {'status': 'blocked', 'step': 'douyin_edit_music', 'reason': music.UNCONFIRMED}
                            advanced = await click(next_page)
                    if next_page.get('view') == music.NEXT and not advanced.get('dispatched'):
                        return {'status': 'blocked', 'step': 'douyin_edit_music',
                                'reason': advanced.get('blocked') or music.UNCONFIRMED}
                    tree = await observe()
                    node = locate(own_nodes(tree), step)
            if node is None:
                node = await assist(key)
                if node:
                    repaired[key] = node
            if node is None:
                if platform == 'xhs':
                    return editor_failure(step['key'], xhs_editor.diagnostics(tree['nodes']),
                                          f"step_{step['key']}_control_not_found")
                return {'status': 'failed', 'step': step['key'],
                        'reason': f"step_{step['key']}_control_not_found"}
            typed = await call('step', **scope, action='text', node=node['node'],
                               value=review[step['field']], field=step['field'], mode=mode,
                               observed_target=node)
            if not typed.get('dispatched'):
                return editor_failure(step['key'], {**xhs_editor.diagnostics(tree['nodes']), **typed},
                                      'xhs_editor_text_not_dispatched')
            continue
        if step['kind'] == 'check':
            composed = await read_compose()
            if new_xhs and not composed.get('preview_verified'):
                tree = await observe()
                if bounds['outer_scrolls'] and not all(xhs_editor.reveal_evidence(tree['nodes'])):
                    scroll = await reveal(tree)
                    if scroll.get('dispatched') or scroll.get('verified'):
                        composed = await read_compose()
                seen_scrolls = set()
                for _ in range(bounds['end_scrolls']):
                    if (composed.get('preview_verified') or
                            'xhs_editor_photo_strip_unrecognized' not in composed.get('reasons', ())):
                        break
                    tree = await observe()
                    title, body = xhs_editor.editor_fields(tree['nodes'])
                    strip = xhs_editor.strip_scroll(tree['nodes'], title or body)
                    fingerprint = tree.get('snapshot')
                    if strip is None or not fingerprint or fingerprint in seen_scrolls:
                        break
                    seen_scrolls.add(fingerprint)
                    moved = await call('step', **scope, action='scroll_forward', node=strip['node'],
                                       observed_target=strip, mode=mode)
                    if not moved.get('dispatched'):
                        break
                    composed = await read_compose()
            if not composed.get('preview_verified'):
                return {**editor_failure(step['key'], composed, 'preview_media_or_editor_unverified'), 'status':'blocked'}
            for repaired_key in ('title','body'):
                if repaired_key in repaired:
                    learned(repaired_key, repaired.pop(repaired_key))
            if mode == 'draft':
                return {'status': 'preview', 'evidence': composed}
            if 'music_check' in composed:
                preflight['music_check'] = composed['music_check']
            continue
        tree = await observe(startup=step['key'] == 'profile')
        if step['key'] == 'profile':
            node, reason = locate_profile_tab(tree['nodes'], platform)
            if reason == 'profile_tab_missing':
                node = await assist(key)
                if node:
                    repaired[key] = node
            if node is None:
                return {'status': 'blocked', 'step': 'profile', 'reason': reason}
        elif step['key'] == 'create' and platform == 'xhs':
            node = xhs_create_tab(tree['nodes']) or locate(own_nodes(tree), step)
        elif step['key'] == 'next' and platform == 'douyin':
            node = douyin_album_next(tree['nodes'], folder, count)
            if node is None:
                return {'status':'blocked','step':'next','reason':'douyin_album_count_unconfirmed'}
        elif step['key'] == 'next' and platform == 'xhs':
            title, dropdown = xhs_album_header(tree['nodes'])
            node = xhs_editor.album_next(tree['nodes'], count) if dropdown and title == folder else None
            if node is None:
                return editor_failure('next', xhs_editor.diagnostics(tree['nodes']), 'xhs_album_next_unconfirmed')
        else:
            node = locate(own_nodes(tree), step)
        if node is None and key == 'create':
            node = await assist(key)
            if node:
                repaired[key] = node
        if node is None:
            return {'status': 'failed', 'step': step['key'],
                    'reason': f"step_{step['key']}_control_not_found"}
        target_check = {'observed_target': node}
        advanced = await call('step', job_id=job_id, platform=platform, action='click',
                              grant_key=grant['grant_key'], node=node['node'], mode=mode, **target_check)
        if platform == 'xhs' and step['key'] == 'next' and not advanced.get('dispatched'):
            return editor_failure('next', {**xhs_editor.diagnostics(tree['nodes']), **advanced},
                                  'xhs_album_next_not_dispatched')
        if step.get('expect') == 'account_label':
            if not advanced.get('dispatched'):
                return {'status': 'blocked', 'step': 'profile', 'reason': 'profile_tab_not_dispatched'}
            for attempt in range(bounds['frames']):
                if attempt:
                    await asyncio.sleep(bounds['settle_ms']/1000)
                check = await call('check_profile', **scope)
                if check.get('confirmed'):
                    break
            if not check.get('confirmed'):
                return {'status': 'blocked', 'step': 'profile', 'reason': check.get('reason') or 'profile_account_unconfirmed'}
            if key in repaired:
                learned(key, repaired.pop(key))
            await call('import_materials',job_id=job_id,platform=platform,grant_key=grant['grant_key'])
    tree = await observe()
    if mode != 'publish':
        return {'status': 'blocked', 'reason': 'preview_check_missing'}
    submit = next(s for s in plan['steps'] if s['kind'] == 'submit')
    target = xhs_editor.submit_target(tree['nodes']) if platform == 'xhs' else douyin_submit(tree['nodes'])
    if target is None:
        return {'status': 'failed', 'step': submit['key'],
                'reason': 'publish_control_not_found'}
    send_key = f"{platform}-{review['version_id']}-{review['job_id']}"[:100]
    sent = await call('step', job_id=job_id, platform=platform, action='click',
                      grant_key=grant['grant_key'], node=target['node'], send_key=send_key,
                      mode='publish', observed_target=target)
    if not sent.get('dispatched'):
        return {'status': 'failed', 'step': submit['key'], 'reason': 'publish_control_not_dispatched'}
    # The broker identifies this account's management page and one exact post,
    # then captures the receipt from its detail page on the sending display.
    for _ in range(35):
        receipt = await call('verify_work', job_id=job_id, platform=platform,
                             grant_key=grant['grant_key'])
        if receipt.get('url'):
            return {'status': 'published', 'url': receipt['url'], 'evidence': receipt, **preflight}
        if receipt.get('status') in ('post_send_blocked_by_popup', 'post_send_blocked_by_primary_fence'):
            return {'status': receipt['status'], 'reason': receipt['status'], **preflight,
                    **({'popup': receipt['popup']} if receipt.get('popup') else {})}
        if receipt.get('review_state') in ('审核中', '审核不通过', '发布失败', '仅自己可见'):
            return {'status': 'unknown', 'review_state': receipt['review_state'],
                    'reason': 'work_title_seen_but_no_work_url', **preflight}
        await asyncio.sleep(3)
    return {'status': 'unknown', 'reason':'work_not_confirmed_in_own_management_page', **preflight}


def _own_work_url(text, platform=None):
    import re
    from urllib.parse import urlsplit
    patterns = {'xhs': {'www.xiaohongshu.com': r'/(?:explore|discovery/item)/[a-zA-Z0-9]+/?',
                        'xhslink.com': r'/(?:[a-zA-Z0-9]+/)?[a-zA-Z0-9]+/?'},
                'douyin': {'www.douyin.com': r'/(?:note|video)/[0-9]+/?',
                           'v.douyin.com': r'/[a-zA-Z0-9_-]+/'}}
    found = set()
    for raw in re.findall(URL_RE, text or ''):
        link = raw.rstrip('.,;)')
        u = urlsplit(link)
        if u.scheme != 'https' or u.netloc != u.hostname:
            continue
        for channel, hosts in patterns.items():
            if (platform is None or platform == channel) and re.fullmatch(hosts.get(u.hostname, r'(?!)'), u.path):
                found.add(link)
    return found.pop() if len(found) == 1 else None


def _review_state(text):
    """Report the platform review state verbatim when it is visible."""
    import re
    match = re.search(r'审核中|已发布|审核通过|审核不通过|仅自己可见|发布失败|已公开', text or '')
    return match.group(0) if match else None


async def main_async(state, stream, guided=False, probe=False):
    raw = stream.read()
    try:
        document = json.loads(raw)
    except ValueError:
        return {'status': 'failed', 'reason': 'stdin_not_json', 'send_attempted':False}
    try:
        from .publish_session import approved_session
        if probe and _payload_document(document['proof']).get('intent') != 'preview':
            raise PermissionError('探路必须是已签名零发送预览')
        guided = guided or bool(approved_session(state, document))
        flag = state / 'review-publisher.enabled'
        if not _payload_document(document['proof']).get('review_document_id') and flag.is_file():
            try:
                options = json.loads(flag.read_text())
            except (ValueError, OSError):
                options = {}
            if isinstance(options, dict) and options.get('driver') == 'assistant':
                approved = options.get('authorized_jobs')
                if not isinstance(approved,dict) or approved.get(document['platform']) != document['job_id']:
                    return {'status':'blocked','reason':'任务不在本次指定助手的发布范围', 'send_attempted':False}
                guided = True
    except Exception as exc:
        return {'status': 'failed', 'reason': f'{type(exc).__name__}: {exc}'[:400], 'send_attempted':False}
    return await run_review(state, document, guided=guided, probe=probe)


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Mopu review publisher worker')
    parser.add_argument('--review-stdin', action='store_true',
                        help='Read one signed review request JSON from stdin')
    parser.add_argument('--agent-guided', action='store_true', help='将已签名的本次副屏交给调用助手选择操作')
    parser.add_argument('--probe', action='store_true', help='Alert on zero-send probe failure')
    parser.add_argument('--state', type=Path, default=default_state())
    parser.add_argument('--agent', default=PUBLISH_AGENT)
    args = parser.parse_args()
    if not args.review_stdin:
        parser.error('需要 --review-stdin')
    result = asyncio.run(main_async(args.state, sys.stdin,args.agent_guided,args.probe))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    raise SystemExit(0 if result['status'] in ('published', 'draft', 'preview') else 1)


if __name__ == '__main__':
    main()
