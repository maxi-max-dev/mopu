"""Bind a manuscript's trailing topics via Xiaohongshu's own editor."""
import asyncio
import re

from . import xhs_editor as editor
from .publish_gallery import XHS_ID, inside

# Only a dedicated trailing block is editorial metadata. Preserve quoted hashes
# and inline prose (including languages such as C#) verbatim.
TOKEN = re.compile(r'[#＃]([^\s#＃]+)')
TAIL = re.compile(r'(?:^|(?<=\n))[ \t]*[#＃][^\s#＃]+(?:\s*[#＃][^\s#＃]+)*\s*\Z')


def parts(text):
    match = TAIL.search(text)
    if not match:
        return text, []
    return text[:match.start()], list(TOKEN.finditer(text, match.start()))


def proof(body, approved):
    prefix, wanted = parts(approved)
    if not wanted:
        return None
    text = (body or {}).get('text') or ''
    actual_prefix, actual = parts(text)
    expected = [m[1] for m in wanted]
    # Android uses UTF-16 offsets, including two units for non-BMP characters.
    offsets = [0]
    for ch in text:
        offsets.append(offsets[-1] + (2 if ord(ch) > 0xffff else 1))
    spans = (body or {}).get('clickable_ranges') or []
    linked = [m[1] for m in actual if [offsets[m.start()], offsets[m.end()]] in spans]
    ok = (prefix == actual_prefix and expected == [m[1] for m in actual]
          and expected == linked and len(set(expected)) == len(expected))
    return {'verified':ok, 'expected':expected, 'linked':linked}


def only(nodes):
    return nodes[0] if len(nodes) == 1 else None


async def select_topics(approved, initial, frame, act):
    prefix, wanted = parts(approved)
    names = [m[1] for m in wanted]
    def reason(msg):
        return {'dispatched':False, 'reason':msg}
    if len(names) != len(set(names)):
        return reason('小红书定稿含重复话题，请先核对')
    if proof(initial, approved)['verified']:
        return {'dispatched':True}
    if 'clickable_ranges' not in initial:
        return reason('当前手机无法核实话题链接，请在小红书草稿中逐个点选')
    # Always scope the editor to its original control on the authorized display.
    def body_in(nodes):
        return only([n for n in editor.controls(nodes) if n.get('editable') and n.get('view') == initial['view']])
    async def find(fn):
        for attempt in range(5):
            tree = await frame()
            node = fn(tree['nodes'])
            if node: return tree, node
            if attempt < 4: await asyncio.sleep(.2)
        return tree, None
    tree, body = await find(body_in)
    if not body: return reason('小红书正文框未确认')
    # A retry should never destroy a previously selected native link.
    existing = proof(body, approved)
    done = existing['linked']
    if done:
        remaining = prefix + ' '.join('#'+n for n in done)
        if done != names[:len(done)] or not proof(body, remaining)['verified']:
            return reason('已有话题与定稿不一致，请在草稿中核对')
    else:
        await act(tree, body, 'text', prefix)
        _, body = await find(lambda ns: (b if (b:=body_in(ns)) and b.get('text') == prefix else None))
        if body is None:
            return reason('小红书正文输入后未能核对')
    for i, name in enumerate(names[len(done):], len(done)):
        tree, button = await find(lambda ns: only([n for n in editor.controls(ns) if n.get('view') == XHS_ID+'tvTopic']))
        if not button or not button.get('clickable'):
            return reason('未找到小红书话题入口：'+name)
        await act(tree,button,'click','')
        def candidate(ns):
            own = editor.controls(ns)
            boxes = [n['bounds'] for n in own if n.get('bounds') and
                     ('topic' in str(n.get('view') or '').lower() and
                      ('list' in str(n.get('view')).lower() or 'recycler' in str(n.get('class')).lower()))]
            return only([n for n in own if n.get('bounds') and not n.get('editable') and
                         any(inside(n,box) for box in boxes) and
                         any(str(n.get(k) or '').strip() in (name,'#'+name) for k in ('text','description'))])
        tree, choice = await find(candidate)
        if choice is None:
            def search(ns):
                return only([n for n in editor.controls(ns) if n.get('editable') and
                             any(str(n.get(k) or '').strip() in ('搜索话题','搜索更多话题') for k in ('text','description'))])
            tree, field = await find(search)
            if field:
                await act(tree,field,'text',name)
                tree, choice = await find(candidate)
        if choice is None:
            return reason('未找到同名的小红书话题：'+name)
        await act(tree,choice,'click','')
        partial = prefix+' '.join('#'+n for n in names[:i+1])
        tree, body = await find(lambda ns: (b if (b:=body_in(ns)) and proof(b,partial)['verified'] else None))
        if body is None:
            return reason('小红书正文未读回已关联话题：'+name)
    return {'dispatched':True}
