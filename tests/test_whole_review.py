"""Isolated human whole-task review: no real device or production state."""
import copy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from mopu.tasks import Queue

class WholeReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.q=Queue(Path(self.tmp.name)/'queue.json')
        self.t=self.q.get(self.q.add('Synthetic task','No real sends','test','Test')['id'])
        self.t.update(status='blocked',steps=4112,deliveries=[{'key':str(i),'review_id':'old','outcome':'delivered'} for i in range(72)])
        self.q.owner='human'
    def tearDown(self):self.tmp.cleanup()
    def args(self,**kw):
        return dict(id=self.t['id'],expected_generation=self.q.generation,review_version=self.q.review_version(self.t),checked_progress=True,checked_uncertainty=True,scope='Synthetic remainder',review_note='Checked synthetic evidence',mode='whole_task',total_max_calls=20000,total_max_deliveries=250,expires_at=time.time()+8*3600,**kw)
    def approve(self,**kw):
        args=self.args();args.update(kw)
        return self.q.approve_continuation(args)
    def test_one_review_survives_half_hour_and_200_calls(self):
        r=self.approve();self.assertEqual(r['budget'],15888);self.assertEqual(r['max_deliveries'],178)
        self.q.owner='agent';claim=self.q.claim('test');self.assertIsNotNone(claim)
        self.t['steps']+=201
        with patch('mopu.continuation.time.time',return_value=r['reviewed_at']+3601):
            self.q.ensure_budget(self.t,2)
            self.assertFalse(self.q.needs_review(self.t))
        self.assertEqual(len(self.t['reviews']),1)
    def test_deadline_stops(self):
        r=self.approve()
        with patch('mopu.continuation.time.time',return_value=r['expires_at']):
            with self.assertRaises(PermissionError):self.q.ensure_budget(self.t,1)
    def test_takeover_and_restart_revoke_without_losing_limits(self):
        self.approve();before=copy.deepcopy(self.t['task_limits'])
        self.q.revoke_continuations('human takeover')
        self.assertTrue(self.q.needs_review(self.t))
        q=Queue(self.q.path);self.assertEqual(q.get(self.t['id'])['task_limits'],before)
        self.assertIsNone(q.lease);self.assertFalse(q.intake_open)
    def test_pending_and_not_sent_count_and_survive(self):
        self.t['deliveries'][-1]['outcome']='not_sent'
        self.t['pending_delivery']='uncertain'
        self.t['deliveries'].append(dict(key='uncertain',review_id='old',outcome='uncertain'))
        self.assertEqual(self.approve()['max_deliveries'],177)
        self.assertEqual(self.t['pending_delivery'],'uncertain')
        with self.assertRaises(PermissionError):self.q.begin_delivery(self.t,'next')
    def test_unknown_history_cannot_be_zeroed(self):
        del self.t['deliveries']
        with self.assertRaises(ValueError):self.approve()
    def test_bounds_and_stale_evidence(self):
        for changes in ({'total_max_calls':4113},{'total_max_deliveries':71},{'total_max_deliveries':True},{'expires_at':float('nan')},{'expires_at':time.time()+86410},{'expires_at':0},{'mode':'other'},{'checked_progress':False},{'expected_generation':-1}):
            with self.assertRaises((ValueError,PermissionError)):self.approve(**changes)
        args=self.args();self.t['checkpoint']='changed'
        with self.assertRaises(PermissionError):self.q.approve_continuation(args)
    def test_no_stack_or_agent_approval(self):
        self.q.owner='agent'
        with self.assertRaises(PermissionError):self.approve()
        self.q.owner='human';self.approve();self.t['status']='paused'
        with self.assertRaises(PermissionError):self.approve()
    def test_new_attestation_cannot_expand_caps(self):
        self.approve();self.q.revoke_continuations('stop')
        for calls,sends,seconds in [(20000,178,60),(15888,250,60),(15888,178,86400)]:
            with self.assertRaises(PermissionError):self.q.authorize_task(self.t,dict(user_authorization='Synthetic',authorization_id='new-synthetic',max_calls=calls,max_deliveries=sends,duration_seconds=seconds))
    def test_attempt_cap_is_independent_of_stage(self):
        self.approve(total_max_deliveries=72)
        self.t['reviews'][-1]['max_deliveries']=1000
        with self.assertRaises(PermissionError):self.q.begin_delivery(self.t,'forbidden')
    def test_review_preserves_history_and_sets_absolute_caps(self):
        old=copy.deepcopy(self.t['deliveries']);r=self.approve()
        self.assertEqual(self.t['deliveries'],old);self.assertEqual(self.t['steps'],4112)
        self.assertEqual(self.t['task_limits']['call_ceiling'],20000)
        self.assertEqual(self.t['task_limits']['delivery_ceiling'],250)
        self.assertEqual(self.t['task_limits']['expires_at'],r['expires_at'])
