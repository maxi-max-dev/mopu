"""Resume an existing zero-delivery Douyin editor through the normal phone broker."""
import base64
import fcntl
import hashlib
import io
import json
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageChops, ImageOps, ImageStat

from .app import latest_observation
from .douyin_preview import PLUGIN, check_preview, check_work, photo_strip
from .scripts import checked, scoped_screen
from .targets import elements
from .tasks import atomic

PACKAGE = 'com.ss.android.ugc.aweme'
FIELDS = {'title': ('et_title_editor', '添加标题'), 'body': ('edt_content_editor', '添加作品描述...')}


def field_value(content, field):
    resource, _ = FIELDS[field]
    values = [f.get('text', '') for f, _, enabled in elements(content) if enabled
              and f['type'] == 'EditText' and f.get('id') == PLUGIN + resource]
    if len(values) != 1:
        raise ValueError('无法唯一识别抖音编辑框：' + field)
    return values[0]


def needs_input(field, current, desired, writes):
    if current == desired:
        return False
    if field in writes or current not in ('', FIELDS[field][1]):
        raise ValueError('文字已改动或前次输入结果不明，保留现场：' + field)
    return True


def match_photos(frame, boxes, review):
    if not boxes or len(boxes) != len(review['images']):
        raise ValueError('当前照片数量与定稿不符')
    refs = []
    for row in review['images']:
        data = Path(row['path']).read_bytes()
        if hashlib.sha256(data).hexdigest() != row['sha256']:
            raise ValueError('定稿原图哈希不符')
        with Image.open(io.BytesIO(data)) as source:
            refs.append(source.convert('RGB'))
    for index, (x, y, w, h) in enumerate(boxes):
        if min(x,y) < 0 or min(w,h) < 48 or x+w > frame.width or y+h > frame.height:
            raise ValueError('照片缩略图超出画面')
        def sample(im):
            return im.crop((w*.08,h*.1,w*.92,h*.91)).resize((18,18),Image.Resampling.BOX)
        tile = sample(frame.crop((x,y,x+w,y+h)).convert('RGB'))
        scores = []
        for ref in refs:
            candidates = (ImageOps.fit(ref,(w,h)), ref.resize((w,h)), ImageOps.fit(ref,(w,h),centering=(.5,0)))
            scores.append(min(sum(ImageStat.Stat(ImageChops.difference(tile,sample(v))).mean)/3
                              for v in candidates))
        if scores[index] > 18 or any(s < scores[index]+4 for j,s in enumerate(scores) if j != index):
            raise ValueError(f'第 {index+1} 张缩略图无法唯一匹配该位置的定稿原图')


async def run(state, agent, args):
    from .client import call_tool
    async def call(tool, **params):
        return await call_tool(state, agent, agent, 'phone_' + tool, params)
    async def read(name, arguments):
        return await call('call', name=name, arguments=arguments)
    async def editor():
        package, result = await scoped_screen(read)
        if package != PACKAGE:
            raise ValueError('原抖音窗口未在主屏前台')
        return checked(result)
    async def frame():
        parts = checked(await read('mobile_take_screenshot', {}))
        return Image.open(io.BytesIO(base64.b64decode(next(p['data'] for p in parts if p['type']=='image'))))
    async def act(name, **params):
        return checked(await call('step', name=name, input_kind='navigation', observe='text', **params))

    review = json.loads(args.request.read_text())
    material = {k:review[k] for k in ('version_id','title','body')}
    if not all(isinstance(v,str) and v.strip() for v in material.values()):
        raise ValueError('需要定稿版本、标题和正文')
    material['images'] = [x['sha256'] for x in review['images']]
    key = hashlib.sha256((agent+'\n'+args.task_id).encode()).hexdigest()
    directory = state / 'douyin-previews'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (key+'.json')
    with (directory / (key+'.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        s = await call('session')
        current = next((t for t in s['tasks'] if t['id']==args.task_id), None)
        if (not current or s['owner'] != 'agent' or s['head_id'] != args.task_id
                or current['execution_mode'] != 'main' or (current.get('task_limits') or {}).get('delivery_ceiling') != 0
                or s['client_lease_task_id'] not in (None,args.task_id)):
            raise PermissionError('需要原主屏任务的零发送授权')
        binding = dict(task=args.task_id, review=material, account=args.account,
                       stage=current['task_limits']['review_id'], last_stop=s['last_human_stop_at'])
        saved = json.loads(path.read_text()) if path.exists() else {}
        if saved and saved['binding'] != binding:
            raise PermissionError('任务、授权或定稿已变化，不能接续原编辑器')
        if not saved and args.phase == 'resume':
            raise ValueError('尚无选图检查点')
        leased = await call('wait')
        task = leased.get('task') or {}
        if task.get('id') != args.task_id or task['task_limits'] != current['task_limits']:
            raise PermissionError('原任务尚未恢复')
        content = await editor()
        if args.phase == 'checkpoint':
            if saved:
                return {'status':'checkpoint_exists'}
            if not args.owner_observation:
                raise ValueError('需要原任务已核对的本人账号读数')
            source = json.loads(args.owner_observation.read_text())
            owner_id = latest_observation(source)
            sealed = any(c.get('passed') and c['observation_id'] == owner_id
                         and datetime.fromisoformat(c['observed_at']).timestamp() > (s['last_human_stop_at'] or 0)
                         for m in task.get('milestones', []) for c in m['checks'])
            labels = {f.get('text') for f, _, enabled in elements(source['content']) if enabled
                      and f.get('id','').startswith(PACKAGE + ':id/')}
            own_profile = args.account in labels and bool(labels & {'编辑资料', '编辑主页', '编辑个人资料'})
            own_work = args.known_title and check_work(source['content'], args.known_title, args.account)['status'] == 'found'
            if not sealed or not (own_work or own_profile):
                raise PermissionError('缺少原任务已核对的本人作品或个人主页')
            match_photos(await frame(),photo_strip(content),review)
            for field, (_,hint) in FIELDS.items():
                if field_value(content,field) not in ('', hint, review[field]):
                    raise ValueError('编辑框已有不同文字，保留现场')
            saved = {'binding':binding,'writes':{field:'verified' for field in FIELDS
                     if field_value(content,field)==review[field]},'generation':leased['generation']}
            atomic(path,saved)
            await call('checkpoint',progress='已核账号、定稿版本和有序配图',next_action='接回同一编辑器并补齐未填写字段')
            return {'status':'checkpoint','generation':leased['generation'],'photos':len(review['images'])}

        match_photos(await frame(),photo_strip(content),review)
        for field in FIELDS:
            needs_input(field, field_value(content, field), review[field], saved['writes'])
        for field,(resource,hint) in FIELDS.items():
            content = await editor()
            value = field_value(content,field)
            if not needs_input(field, value, review[field], saved['writes']):
                saved['writes'][field]='verified'
                atomic(path,saved)
                continue
            target = {'id':PLUGIN+resource,'type':'EditText'}
            if value:
                target['text']=value
            focused = await act('mobile_click_on_screen_at_coordinates',target=target)
            value = field_value(focused,field)
            if value not in ('',hint):
                raise ValueError('输入前内容已变化')
            scope = {'package':PACKAGE,'target':{'id':PLUGIN+resource,'type':'EditText'}}
            if value:
                scope['target']['text']=value
            saved['writes'][field]='attempting'
            atomic(path,saved)
            result = await act('mobile_type_keys',arguments={'text':review[field],'submit':False},script_scope=scope)
            if field_value(result,field) != review[field]:
                raise ValueError('输入结果尚未核实：'+field)
            saved['writes'][field]='verified'
            atomic(path,saved)
        content = await editor()
        if any(f.get('id')=='android:id/input_method_nav_back' for f,_,_ in elements(content)):
            await act('mobile_click_on_screen_at_coordinates',target={'id':'android:id/input_method_nav_back'})
            content = await editor()
        result = check_preview(content,review)
        if result['status'] != 'preview':
            raise ValueError('完整编辑页未通过最终核验')
        match_photos(await frame(),photo_strip(content),review)
        return {**result,'ordered_photos':True,'checkpoint_generation':saved['generation'],
                'resumed_generation':leased['generation'],'version_id':review['version_id']}
