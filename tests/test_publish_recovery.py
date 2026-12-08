import copy
import tempfile
import time
import unittest
from pathlib import Path

from mopu.publish_recovery import classify_list, start_recovery
from mopu.tasks import Queue


def node(text, **fields):
    return {'visible':True,'text':text,**fields}


class WorkHistoryTest(unittest.TestCase):
    def test_visual_menu_requires_current_owner_and_correct_corner(self):
        from mopu.publish_recovery import owner_menu_target
        nav = dict(package='app',clickable=True,enabled=True,visible=True,bounds=[930,60,995,125])
        profile = [node('writer',package='app'),node('编辑主页',package='app')]
        def check(route, rows):
            return owner_menu_target(route,nav,rows,(1000,1800),'app','writer')
        self.assertTrue(check('douyin',profile))
        self.assertFalse(check('xhs',profile))
        self.assertFalse(check('douyin',profile[:1]))
        nav['bounds'] = [0,0,1000,1800]
        self.assertFalse(check('douyin',profile))

    def test_ime_submission_stays_in_the_filled_search_field(self):
        from mopu.publish_recovery import filled_search_target
        field = node('title',package='app',view='id/search',bounds=[0,0,100,40],enabled=True,editable=True)
        self.assertEqual(filled_search_target(field,[field],'app','title'), field)
        for change in ({'text':'other'},{'package':'keyboard'},{'view':'id/comment'},
                       {'bounds':[0,50,100,90]},{'visible':False},{'password':True}):
            self.assertIsNone(filled_search_target(field,[dict(field,**change)],'app','title'))
        self.assertIsNone(filled_search_target(field,[field,field],'app','title'))

    def test_page_scope_and_query(self):
        base = [node('作品管理'),node('审核中',selected=True)]
        self.assertEqual(classify_list(base, '定稿'), ('review','unverified'))
        self.assertEqual(classify_list([node('作品管理'),node('审核中（0）',selected=True)],'定稿'), ('review','absent'))
        self.assertEqual(classify_list([node('数据中心'),node('审核中（0）',selected=True)],'定稿'), (None,'unverified'))
        self.assertEqual(classify_list(base + [node('定稿'),node('暂无作品')], '定稿'), ('review','found'))
        self.assertEqual(classify_list(base + [node('定稿',editable=True),node('无搜索结果')], '定稿'), ('review','absent'))
        self.assertEqual(classify_list(base + [node('别的稿',editable=True),node('无搜索结果')], '定稿'), ('review','unverified'))
        self.assertEqual(classify_list([node('审核中', selected=True),node('暂无作品')], '定稿'), (None,'unverified'))
        self.assertEqual(classify_list(base + [node('暂无作品'),node('加载中')], '定稿'), ('review','unverified'))

    def test_profile_and_mixed_search_are_discovery_only(self):
        from mopu.publish_recovery import author_history_target, owner_query
        owner = [node('writer'), node('编辑资料'), node('笔记',selected=True)]
        self.assertEqual(classify_list(owner+[node('定稿')], '定稿', 'writer'), ('works','found'))
        for extra in ([node('暂无笔记')], [node('定稿',editable=True)]):
            self.assertEqual(classify_list(owner+extra, '定稿', 'writer'), (None,'unverified'))
        self.assertEqual(classify_list(owner+[node('定稿')], '定稿', 'other'), (None,'unverified'))
        self.assertEqual(classify_list(owner[:2]+[node('收藏',selected=True),node('定稿')], '定稿','writer'), (None,'unverified'))
        self.assertTrue(owner_query({'搜索我的笔记/收藏/赞过',None}))
        self.assertFalse(owner_query({'搜索全部'}))
        self.assertTrue(author_history_target({'私密笔记 2'}, {'writer','编辑资料'}, 'writer'))
        self.assertFalse(author_history_target({'私密笔记 2'}, {'other','编辑资料'}, 'writer'))
        self.assertFalse(author_history_target({'设为私密'}, {'writer','编辑资料'}, 'writer'))

    def test_mobile_owner_search_and_notification_labels(self):
        from mopu.publish_recovery import author_history_target, owner_query
        self.assertTrue(author_history_target({'作品按钮'}, {'选择搜索范围'}, 'writer'))
        self.assertTrue(author_history_target({'作品按钮'}, {'选择搜索范围按钮'}, 'writer'))
        self.assertTrue(author_history_target({'系统消息'}, {'消息'}, 'writer'))
        self.assertFalse(author_history_target({'好友消息'}, {'消息'}, 'writer'))
        from mopu.publish_recovery import own_work_thumbnail
        tile = dict(view='com.ss.android.ugc.aweme:id/idl',package='com.ss.android.ugc.aweme',text='null')
        self.assertTrue(own_work_thumbnail(tile,{'writer','编辑主页'},'writer'))
        self.assertFalse(own_work_thumbnail(tile,{'other','编辑主页'},'writer'))
        self.assertFalse(own_work_thumbnail({**tile,'text':'发布'}, {'writer','编辑主页'},'writer'))

        self.assertFalse(author_history_target({'发布作品按钮'}, {'选择搜索范围'}, 'writer'))
        self.assertFalse(author_history_target({'作品按钮'}, set(), 'writer'))
        self.assertTrue(author_history_target({'消息，1条未读'}, set(), 'writer'))
        self.assertFalse(author_history_target({'发送消息，1条未读'}, set(), 'writer'))
        self.assertTrue(owner_query({'搜索你发布过的作品'}))
        self.assertFalse(owner_query({'搜索你赞过的视频'}))
        result = [node('定稿',editable=True),node('笔记 · 0'),node('没找到我的笔记')]
        self.assertEqual(classify_list(result,'定稿','writer',True),('works','absent'))
        split = [node('定稿',editable=True),node('笔记',description='已选定笔记'),node('0'),node('没找到我的笔记')]
        self.assertEqual(classify_list(split,'定稿','writer',True),('works','absent'))
        self.assertEqual(classify_list(split,'定稿','writer',False),(None,'unverified'))

        for rows,query,submitted in [(result,'定稿',False),(result,'别稿',True),
                                     (result[:1]+[node('收藏 · 0'),result[2]],'定稿',True),
                                     (result+[node('加载中')],'定稿',True)]:
            self.assertEqual(classify_list(rows,query,'writer',submitted),(None,'unverified'))

    def test_work_scope_uses_only_the_fresh_app_button_bounds(self):
        from mopu.publish_recovery import work_scope_point
        item = node('作品按钮',package='com.ss.android.ugc.aweme',clickable=False,bounds=[380,225,510,291])
        names = {'选择搜索范围按钮'}
        self.assertEqual(work_scope_point(item,names,(720,1280)),(445,258))
        for change in ({'clickable':True},{'text':'发布作品按钮'},{'package':'other'},{'bounds':[0,0,720,1280]}):
            self.assertIsNone(work_scope_point({**item,**change},names,(720,1280)))
        self.assertIsNone(work_scope_point(item,{'作品'},(720,1280)))

    def test_original_task_fences_and_send_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Queue(Path(tmp)/'queue.json')
            now = time.time()
            doc = dict(platform='xhs',job_id='original-job',version_id='v4',account='writer',
                       images=[],expires_at=now+600)
            t = q.add('title','job','worker','worker',authorized_new=True,display_only=True)
            t.pop('deliveries')
            t.update(status='blocked',execution_mode='background',publish_review=doc.copy(),
                     task_limits=dict(call_ceiling=100,delivery_ceiling=1,expires_at=now-60))
            ticket = dict(resume_task=t['id'],resume_after=None,
                          reconcile=dict(issued_at=now-1,expires_at=now+600,task_version=q.review_version(t)))
            stale = copy.deepcopy(ticket)
            stale['reconcile']['task_version'] = 'obsolete'
            with self.assertRaises(PermissionError):
                start_recovery(q,t,doc,'worker',stale)
            self.assertTrue(start_recovery(q,t,doc,'worker',ticket))
            self.assertNotIn('deliveries',t)
            key = 'xhs-v4-original-job'
            with self.assertRaises(PermissionError):
                q.begin_delivery(t,key,42)
            with self.assertRaises(PermissionError):
                start_recovery(q,t,doc,'worker',ticket)
            t['publish_reconciliation'].update(verified_display=42,panes={'works':{},'review':{}})
            q.stage(t)['max_deliveries'] = 1
            with self.assertRaises(PermissionError):
                q.begin_delivery(t,key,43)
            q.begin_delivery(t,key,42)
            with self.assertRaises(PermissionError):
                q.begin_delivery(t,key,42)
            self.assertEqual(q.delivery_summary(t)['coverage'],'unrecorded')
            self.assertIsNone(q.review_summary(t)['total_delivery_attempts'])
