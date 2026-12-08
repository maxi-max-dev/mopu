"""Human-reviewed bounded continuation. No device or network access."""
import copy
import math
import hashlib
import json
import secrets
import time


class Continuation:
    @staticmethod
    def run_options(payload):
        options = payload.get('run_options', {})
        supported = {'resume_after_handback', 'defer_unconfirmed'}
        if (not isinstance(options, dict) or options.keys() - supported
                or any(type(value) is not bool for value in options.values())):
            raise ValueError('invalid whole-task run options')
        if any(options.values()) and not payload.get('authorization_source'):
            raise PermissionError('run options require explicit current chat authorization')
        return options

    def validate_chat_time(self, issued_at):
        if type(issued_at) not in (int, float) or not math.isfinite(issued_at) or issued_at <= self.data.get('last_human_stop_at', 0) or issued_at > time.time()+5:
            raise PermissionError('聊天授权时间无效或早于最近接管/暂停；必须是接管后新的用户指令')

    @staticmethod
    def total(task):
        return task.get('prior_steps', 0) + task['steps']

    @staticmethod
    def stage(task):
        return (task.get('reviews') or [None])[-1]

    def needs_review(self, task):
        # Only phone_finish sets unverified: a saved run to check, not one to resume.
        if (task.get('deleted_at') or task['status'] in ('done', 'unverified', 'cancelled')) and not task.get('pending_delivery'):
            return False
        stage = self.stage(task)
        if task.get('long_task'):
            return (not stage or stage['state'] not in ('approved', 'active')
                    or stage['expires_at'] <= time.time()
                    or self.total(task) >= stage['ceiling'])
        return task['steps'] >= 200 or task.get('stop_reason') == 'needs_review'

    def review_version(self, task):
        # Bind every durable task field, including checkpoints and delivery evidence.
        return hashlib.sha256(json.dumps(task, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    @staticmethod
    def delivery_summary(task):
        recorded = 'deliveries' in task and not task.get('delivery_history_incomplete')
        rows = task.get('deliveries', [])
        return {'coverage':'recorded' if recorded else 'unrecorded',
            'verified':sum(d.get('outcome') == 'delivered' for d in rows) if recorded else None,
            'pending':sum(d.get('outcome') == 'uncertain' and not (d.get('deferred_at') or d.get('skip_receipt'))
                          for d in rows) if recorded else None,
            'deferred':sum(d.get('outcome') == 'uncertain' and bool(d.get('deferred_at') or d.get('skip_receipt'))
                           for d in rows) if recorded else None,
            'skipped_unknown':sum(bool(d.get('skip_receipt')) for d in rows) if recorded else None,
            'not_sent':sum(d.get('outcome') == 'not_sent' for d in rows) if recorded else None,
            'report_available':bool(task.get('result')),
            'scope':'仅逐条记录；未记录的历史发送数量未知'}

    def review_summary(self, task):
        stage = self.stage(task)
        return {'version': self.review_version(task), 'required': self.needs_review(task),
                'total_calls': self.total(task),
                'total_delivery_attempts': len(task.get('deliveries', [])) if 'deliveries' in task and not task.get('delivery_history_incomplete') else None,
                'stage': {'id': stage['id'], 'state': stage['state'],
                    'expires_at': stage['expires_at'], 'call_ceiling': stage['ceiling'],
                    'budget_semantics': 'additional_stage_allowance',
                    'remaining_delivery_attempts': max(0, stage['max_deliveries'] - sum(
                        d.get('review_id') == stage['id'] for d in task.get('deliveries', [])))} if stage else None,
                'remaining_calls': max(0, stage['ceiling']-self.total(task)) if stage else max(0, 200-task['steps']),
                'pending_delivery': task.get('pending_delivery'),
                'verified_deliveries': sum(d.get('outcome') == 'delivered' for d in task.get('deliveries', []))}

    def stop_for_review(self, task, reason):
        stage = self.stage(task)
        if stage and stage['state'] in ('approved', 'active'):
            stage.update(state='closed', close_reason=reason, ended_total=self.total(task))
        task.update(status='blocked', stop_reason='needs_review', wait_reason='', action=reason)
        if self.current == task['id']:
            self.invalidate(reason)
        self.save()

    def revoke_continuations(self, reason, keep=None):
        for task in self.data['tasks']:
            stage = self.stage(task)
            if task['id'] != keep and task.get('long_task') and stage and stage['state'] in ('approved', 'active'):
                self.stop_for_review(task, reason)

    def ensure_budget(self, task, cost):
        stage = self.stage(task)
        limits = task.get('task_limits')
        if limits and (time.time() >= limits['expires_at'] or self.total(task)+cost > limits['call_ceiling']):
            self.stop_for_review(task, '整项任务累计预算或截止时间已到，未发出新动作')
            raise PermissionError('needs_review：整项任务累计限制已到')
        remaining = stage['ceiling']-self.total(task) if stage else 200-task['steps']
        invalid_stage = task.get('long_task') and (not stage or stage['state'] not in ('approved','active') or stage['expires_at'] <= time.time())
        if invalid_stage or (cost > 0 and self.needs_review(task)) or remaining < cost:
            self.stop_for_review(task, '需要人工检查：本阶段预算不足，未发出新动作')
            raise PermissionError('needs_review：先人工检查原任务，禁止重排、重复提交或重置计数')

    def approve_continuation(self, data, *, chat_authorization=None):
        task = self.get(data.get('id'))
        if task.get('deleted_at') or task.get('user_held'):
            raise PermissionError('请先恢复任务并取消单独暂停，再检查下一阶段')
        if (chat_authorization is None and self.owner != 'human') or self.owner == 'transition' or self.lease or self.current:
            raise PermissionError('先由用户接管，待在途动作结束后检查')
        if task['status'] not in ('blocked', 'paused', 'unverified'):
            raise ValueError('只审查已停止的原任务')
        if type(data.get('expected_generation')) is not int or data['expected_generation'] != self.generation:
            raise PermissionError('控制状态已变化，请重新检查')
        if data.get('review_version') != self.review_version(task):
            raise PermissionError('任务或证据已变化，请重新检查')
        if data.get('checked_progress') is not True or data.get('checked_uncertainty') is not True:
            raise ValueError('需检查进度及未确认动作')
        scope, note = data.get('scope'), data.get('review_note')
        if any(not isinstance(s, str) or not s.strip() or len(s)>2000 for s in (scope,note)):
            raise ValueError('需填写有限范围及人工检查结论，最多2000字')
        stamp = time.time()
        mode = data.get('mode', 'stage')
        limits = None
        if mode == 'whole_task':
            if 'deliveries' not in task or task.get('delivery_history_incomplete'):
                raise ValueError('历史发送尝试未完整记录，不能推定为零；请使用有限阶段检查')
            ceiling, attempts, deadline = data.get('total_max_calls'), data.get('total_max_deliveries'), data.get('expires_at')
            used = len(task['deliveries'])
            if type(ceiling) is not int or not 2 <= ceiling-self.total(task) <= 100000:
                raise ValueError('累计调用上限须至少剩余2次，新增不超过100000次')
            if type(attempts) is not int or not 0 <= attempts-used <= 1000:
                raise ValueError('累计发送尝试上限不能低于已尝试数，新增不超过1000次')
            if type(deadline) not in (int, float) or not math.isfinite(deadline) or not 60 <= deadline-stamp <= 86400:
                raise ValueError('截止时间须在1分钟至24小时内')
            budget, maximum = ceiling-self.total(task), attempts-used
            limits = {'call_ceiling':ceiling, 'delivery_ceiling':attempts, 'expires_at':deadline}
        elif mode == 'stage':
            budget, maximum = data.get('budget'), data.get('max_deliveries')
            if type(budget) is not int or not 2 <= budget <= 200:
                raise ValueError('阶段预算必须为2至200')
            if type(maximum) is not int or not 0 <= maximum <= 20:
                raise ValueError('本阶段送达项上限必须为0至20（0禁止发送）')
            deadline = stamp+1800
            existing = task.get('task_limits')
            if existing and (self.total(task)+budget > existing['call_ceiling'] or
                    len(task.get('deliveries', []))+maximum > existing['delivery_ceiling'] or deadline > existing['expires_at']):
                raise ValueError('有限阶段不能扩大整项任务累计限制；请重新检查整项任务')
        else:
            raise ValueError('未知审批模式')
        old = self.stage(task)
        if old and old['state'] in ('approved', 'active'):
            raise PermissionError('已有未消费/执行中的审批，不能叠加')
        review = {'id':secrets.token_hex(12), 'state':'approved', 'reviewed_at':stamp,
                  'expires_at':deadline, 'source':'human_console', 'kind':mode,
                  'review_version':data['review_version'], 'review_note':note.strip(),
                  'scope':scope.strip(), 'budget':budget, 'start_total':self.total(task),
                  'ceiling':self.total(task)+budget, 'max_deliveries':maximum}
        if chat_authorization is not None:
            review.update(chat_authorization, source='assistant_user_attestation')
        task.setdefault('reviews', []).append(review)
        if limits:
            task['task_limits'] = {**limits, 'review_id':review['id']}
        task.update(long_task=True, status='queued', stop_reason='', wait_reason='',
                    action='人工已检查整项剩余任务；交回原助手后先观察' if limits else '人工已检查有限阶段；交回原助手后先观察')
        if chat_authorization is not None:
            task['action'] = '当前聊天明确授权续接；原助手领取后先观察'
        # No reset of steps, prior_steps, milestones, receipts, or delivery history.
        self.save()
        return copy.deepcopy(review)

    def authorize_task(self, task, data):
        """One user-scoped grant for a whole task, never an automatic renewal."""
        wording, grant = data.get('user_authorization'), data.get('authorization_id')
        calls, sends = data.get('max_calls'), data.get('max_deliveries')
        seconds = data.get('duration_seconds', 28800)
        if not isinstance(wording, str) or not 1 <= len(wording.strip()) <= 1000:
            raise ValueError('需要当前用户对本任务的明确授权原话')
        if not isinstance(grant, str) or not 8 <= len(grant) <= 100:
            raise ValueError('authorization_id须为8至100字的唯一授权标识')
        if type(calls) is not int or not 2 <= calls <= 100000:
            raise ValueError('整项任务max_calls须为2至100000；按任务规模选取')
        if type(sends) is not int or not 0 <= sends <= 1000:
            raise ValueError('max_deliveries须为0至1000；无发送授权必须为0')
        if type(seconds) is not int or not 60 <= seconds <= 86400:
            raise ValueError('duration_seconds须为60至86400')
        limits = task.get('task_limits')
        if limits and (self.total(task)+calls > limits['call_ceiling'] or
                len(task.get('deliveries', []))+sends > limits['delivery_ceiling'] or
                time.time()+seconds > limits['expires_at']):
            raise PermissionError('不得通过新授权扩大人工确认的累计预算或截止时间；请在控制台重新检查')
        if any(x.get('authorization_id') == grant for t in self.data['tasks'] for x in t.get('reviews', [])):
            raise PermissionError('授权已经使用；不得重新激活或增加额度')
        if task.get('deleted_at') or task.get('user_held') or task['status'] in ('done','cancelled','running'):
            raise PermissionError('任务已停止、结束或正在运行；不能隐式恢复或叠加授权')
        stage = self.stage(task)
        if stage and stage['state'] in ('approved','active') and not self.needs_review(task):
            raise PermissionError('本任务已有有效授权；继续phone_wait，不叠加额度')
        if stage:
            stage.update(state='closed', close_reason='新的明确授权替代过期或已停止授权', ended_total=self.total(task))
        stamp = time.time()
        stage = {'id':secrets.token_hex(12), 'state':'approved', 'reviewed_at':stamp,
            'expires_at':stamp+seconds, 'source':'assistant_user_attestation',
            'authorization_id':grant, 'user_authorization':wording.strip(),
            'scope':task['instruction'], 'budget':calls, 'start_total':self.total(task),
            'ceiling':self.total(task)+calls, 'max_deliveries':sends, 'kind':'whole_task'}
        task.setdefault('reviews', []).append(stage)
        if not task.get('steps') and not task.get('prior_steps') and not task.get('result'):
            task.setdefault('deliveries', [])
        task.update(long_task=True, status='queued', stop_reason='', wait_reason='',
                    action='整项任务已授权，等待原助手领取')
        self.save()
        return stage

    def reject_duplicate(self, agent):
        old = next((t for t in self.data['tasks'] if t['agent']==agent and (self.needs_review(t) or
               (not t.get('deleted_at') and t.get('long_task') and t['status'] not in ('done','cancelled','unverified')))), None)
        if old:
            raise PermissionError(f"原任务待审查或长任务未结束；用 task_id={old['id']} 续接「{old['title']}」，不能新建任务替代")

    def begin_delivery(self, task, key, display=None):
        recovery = task.get('publish_reconciliation')
        if recovery:
            proof = task['publish_review']
            expected = f"{proof['platform']}-{proof['version_id']}-{proof['job_id']}"[:100]
            if (key != expected or display is None or display != recovery.get('verified_display')
                    or recovery.get('found') or set(recovery['panes']) != {'works','review'}
                    or recovery['stage'] != (self.stage(task) or {}).get('id')):
                raise PermissionError('原稿需要在本人副屏核对两栏作品后才能提交')
        limits = task.get('task_limits')
        if limits and (len(task.get('deliveries', [])) >= limits['delivery_ceiling'] or time.time() >= limits['expires_at']):
            raise PermissionError('整项任务累计发送尝试或截止时间已到')
        if not isinstance(key, str) or not key.strip() or len(key)>160:
            raise ValueError('delivery_key需要稳定目标标识，最多160字')
        if task.get('pending_delivery'):
            raise PermissionError('上次发送未逐条核验，先观察确认，不得继续输入')
        if any(d['key']==key for old in self.data['tasks'] for d in old.get('deliveries', [])):
            raise PermissionError('目标已有发送尝试；禁止重放，包括未确认或未送达项')
        stage = self.stage(task)
        if stage and sum(d['review_id']==stage['id'] for d in task.get('deliveries', [])) >= stage['max_deliveries']:
            raise PermissionError('本阶段发送项已达人工批准上限')
        task.setdefault('deliveries', []).append({'key':key, 'review_id':stage['id'] if stage else None,
            'outcome':'uncertain', 'started_at':time.time(), 'start_total':self.total(task)})
        task['pending_delivery'] = key
        if display is not None: task['pending_display'] = display
        self.save()

    def delivery_attempt(self, agent, key):
        if not isinstance(key, str) or not key or len(key) > 160:
            raise ValueError('stable delivery key required')
        for task in self.data['tasks']:
            if task['agent'] != agent:
                continue
            for row in task.get('deliveries', []):
                if row['key'] == key:
                    return task, row
        return None, None

    def defer_delivery(self, task, key, reason):
        if not task.get('run_options', {}).get('defer_unconfirmed'):
            raise PermissionError('this task requires immediate delivery confirmation')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError('delivery deferral needs a short reason')
        original, row = self.delivery_attempt(task['agent'], key)
        if original is not task or row.get('outcome') != 'uncertain':
            raise ValueError('only this task’s uncertain delivery can be deferred')
        if not row.get('deferred_at'):
            if task.get('pending_delivery') != key:
                raise ValueError('only the pending delivery can be deferred')
            row.update(deferred_at=time.time(), defer_reason=reason,
                       display=task.pop('pending_display', None))
            task['pending_delivery'] = None
            self.save()
        return copy.deepcopy(row)

    def reconcile_deferred_delivery(self, task, key, outcome, receipt):
        if not task.get('run_options', {}).get('defer_unconfirmed'):
            raise PermissionError('deferred reconciliation requires an opted-in task')
        original, row = self.delivery_attempt(task['agent'], key)
        if original is None or not (row.get('deferred_at') or row.get('skip_receipt')):
            raise ValueError('delivery is not in this runner’s deferred history')
        if row['outcome'] == outcome:
            return copy.deepcopy(row)
        if row['outcome'] != 'uncertain' or outcome not in ('delivered', 'not_sent'):
            raise ValueError('cannot change a final delivery outcome')
        if receipt['verification'] != 'assistant_verified' or any(
                c['tool'] not in ('mobile_take_screenshot', 'mobile_list_elements_on_screen')
                for c in receipt['checks']):
            raise ValueError('deferred confirmation needs fresh screen evidence')
        row.update(outcome=outcome, receipt=copy.deepcopy(receipt), confirmed_at=time.time(),
                   reconciled_by=task['id'])
        self.save()
        return copy.deepcopy(row)

    def confirm_delivery(self, task, key, outcome, receipt, *, publish_readback=False):
        if outcome not in ('delivered','not_sent'):
            raise ValueError('只能以新鲜观察确认delivered或not_sent；不确定项保留')
        if task.get('pending_delivery') != key:
            raise ValueError('仅核验当前未确认发送项')
        allowed = ('publish_readback',) if publish_readback else ('mobile_take_screenshot','mobile_list_elements_on_screen')
        if (receipt['verification'] != 'assistant_verified' or not receipt['checks']
                or any(c['tool'] not in allowed for c in receipt['checks'])
                or (publish_readback and outcome != 'delivered')):
            raise ValueError('送达核验需要当前界面读回且全部检查通过')
        item = next(d for d in task['deliveries'] if d['key']==key)
        item.update(outcome=outcome, receipt=copy.deepcopy(receipt), confirmed_at=time.time())
        task['pending_delivery'] = None
        task.pop('pending_display', None)
        self.save()
        return copy.deepcopy(item)

    def skip_delivery(self, task, data):
        """Accept user-owned uncertainty; no success claim, grant, or retry."""
        request = {k: data.get(k) for k in ('task_id', 'key', 'authorization_id',
            'user_authorization', 'authorization_source', 'authorization_issued_at',
            'expected_generation', 'review_version', 'accept_unknown', 'never_retry')}
        grant = request['authorization_id']
        for old in self.data['tasks']:
            for row in old.get('deliveries', []):
                receipt = row.get('skip_receipt')
                if receipt and receipt['authorization_id'] == grant:
                    if old is not task or receipt['request'] != request:
                        raise PermissionError('授权标识已用于不同请求')
                    return {'duplicate': True, 'delivery': copy.deepcopy(row)}
        for field, maximum in [('authorization_id',100), ('user_authorization',1000), ('authorization_source',500)]:
            value = request[field]
            if not isinstance(value,str) or not value.strip() or len(value)>maximum:
                raise ValueError('需要明确跳过授权及来源：'+field)
        if len(grant.strip()) < 8:
            raise ValueError('授权标识至少8字')
        self.validate_chat_time(request['authorization_issued_at'])
        if self.lease or self.current or self.owner == 'transition':
            raise PermissionError('先停止执行；不能在活租约或在途动作中跳过')
        if type(request['expected_generation']) is not int or request['expected_generation'] != self.generation:
            raise PermissionError('控制状态已变化，请重新检查')
        if request['review_version'] != self.review_version(task):
            raise PermissionError('任务证据已变化，请重新检查')
        if request['accept_unknown'] is not True or request['never_retry'] is not True:
            raise ValueError('必须明确接受结果未知并禁止重发')
        key = request['key']
        if not key or task.get('pending_delivery') != key:
            raise ValueError('只能跳过本任务当前未决发送')
        row = next(d for d in task['deliveries'] if d['key'] == key)
        if row['outcome'] != 'uncertain' or request['authorization_issued_at'] <= row['started_at']:
            raise PermissionError('需要该未决发送之后的明确授权')
        row['skip_receipt'] = {'source':'assistant_user_attestation',
            'authorization_id':grant, 'request':request, 'recorded_at':time.time(),
            'resolution':'user_accepted_unknown_no_retry'}
        # Keep outcome=uncertain and the immutable delivery key/counters. begin_delivery
        # rejects this key across every task, even after this pending lock is released.
        task['pending_delivery'] = None
        self.save()
        return {'duplicate':False, 'delivery':copy.deepcopy(row),
            'next_action':'未计成功、禁止重发；检查原任务授权后才可继续其他岗位'}
