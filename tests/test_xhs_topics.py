import unittest
from unittest.mock import AsyncMock, patch
from mopu.xhs_topics import parts, proof, select_topics
from mopu.publish_gallery import XHS, XHS_ID

def node(view,**fields):
    return dict(package=XHS,enabled=True,visible=True,view=XHS_ID+view,**fields)

def linked(text, words):
    spans=[]
    for word in words:
        start=len(text[:text.index(word)].encode('utf-16-le'))//2
        spans.append([start,start+len(word.encode('utf-16-le'))//2])
    return node('postNoteEditContentView',editable=True,text=text,clickable_ranges=spans)

class Topics(unittest.IsolatedAsyncioTestCase):
    def test_ranges_and_exact_body(self):
        text='🧭 正文提到 #引用。\n\n#时间管理 #AI'
        self.assertFalse(parts('文中 #引用。')[1])
        self.assertFalse(proof(linked(text,[]),text)['verified'])
        self.assertFalse(proof(linked(text,['#AI']),text)['verified'])
        self.assertTrue(proof(linked(text,['#时间管理','#AI']),text)['verified'])
        repeated=text+' #AI'
        self.assertFalse(proof(linked(repeated,['#时间管理','#AI']),repeated)['verified'])
        self.assertFalse(proof(linked(text,['#时间管理','#AI']),text.replace('提到','写着'))['verified'])

    async def test_select_each_and_recheck_before_continuing(self):
        prefix='正文。\n\n'
        intended=prefix+'#主题一 #主题二'
        topics=['#主题一','#主题二']
        selected=[]
        body=linked('',[])
        picker=False
        button=node('tvTopic',clickable=True)
        async def frame():
            if picker:
                nodes=[node('topicList',bounds=[0,0,100,100]),node('candidate',text=topics[len(selected)],bounds=[2,2,50,50])]
            else:
                nodes=[body,button]
            return {'nodes':nodes}
        async def act(tree,target,command,value):
            nonlocal picker,body
            if command=='text': body=linked(value,[])
            elif target==button: picker=True
            else:
                selected.append(target['text'])
                body=linked(prefix+' '.join(selected),selected)
                picker=False
        result=await select_topics(intended,body,frame,act)
        self.assertTrue(result['dispatched'])
        self.assertEqual(selected,topics)
        unchanged=AsyncMock()
        self.assertTrue((await select_topics(intended,body,frame,unchanged))['dispatched'])
        unchanged.assert_not_awaited()

    async def test_plain_text_and_unreadable_bridge(self):
        body=linked('正文\n#话题',[])
        action=AsyncMock()
        del body['clickable_ranges']
        result=await select_topics(body['text'],body,AsyncMock(),action)
        self.assertFalse(result['dispatched'])
        action.assert_not_awaited()
