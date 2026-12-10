"""Agent-neutral MCP adapter. It never starts or selects a model."""
import asyncio
import contextlib
import hashlib
import json
import sys
import time
from pathlib import Path
import aiohttp
from . import __version__
from .scope import ACTIONS, DEFAULT_SECONDS, MAX_SECONDS


def schema(properties=None, required=None):
    return {'type':'object', 'properties':properties or {}, 'required':required or [], 'additionalProperties':False}


TEXT = {'type':'string'}
CHECK = schema({'criterion':TEXT,'observed':TEXT,'observation_id':TEXT,'passed':{'type':'boolean'}}, ['criterion','observed','observation_id','passed'])
TOOLS = [
    {'name':'phone_look','description':'Observe the idle main screen. Returns a fresh observation ID, app and numbered controls, with a screenshot if fewer than five readable nodes or requested. Can wake the phone and dismiss a confirmed non-secure lock screen. Stops at a secure lock. Does not grant task control, switch displays or start a model.',
     'annotations':{'readOnlyHint':False,'destructiveHint':False}, 'inputSchema':schema({'screenshot':{'type':'boolean','default':False}})},
    {'name':'phone_scope_start','description':'Create a device- and conversation-bound navigation card ONLY from a fresh, explicit user instruction. Give exact user wording and a unique source identifying the actual message. The adapter fills grant ID, time and generation. Do not make up or reuse a source after takeover. Inside the allowed apps everything is allowed except payment controls and password fields; refusals explain why and what to do next. Default 20 min, max 2 h. Then phone_wait, phone_call to read the new screen, and phone_step for checked navigation.',
     'inputSchema':schema({'device':TEXT,'allowed_apps':{'type':'array','items':TEXT,'minItems':1,'maxItems':20,'uniqueItems':True},
        'allowed_actions':{'type':'array','items':{'type':'string','enum':list(ACTIONS)},'minItems':1,'uniqueItems':True},
        'endpoint':TEXT,'arrival_text':TEXT,'duration_seconds':{'type':'integer','minimum':1,'maximum':MAX_SECONDS,'default':DEFAULT_SECONDS},
        'user_authorization':TEXT,'authorization_source':TEXT},
        ['allowed_apps','allowed_actions','endpoint','user_authorization','authorization_source'])},
    {'name':'phone_scope_end','description':'Close this conversation’s navigation card and release its lease. Does not affect a legacy task or a signed publish job.',
     'inputSchema':schema()},
    {'name':'phone_delivery_skip','description':'Resolve ONLY the current pending delivery after a NEW explicit user instruction accepting unknown outcome and no retry. Requires stopped execution, original task identity, fresh generation/digest, exact key, actual authorization wording/source/time and unique ID. Preserves uncertain outcome, attempts and global duplicate protection; does not count success, grant control, resume or extend budget. Same request is idempotent.',
     'inputSchema':schema({'task_id':TEXT,'key':TEXT,'authorization_id':TEXT,'user_authorization':TEXT,'authorization_source':TEXT,'authorization_issued_at':{'type':'number'},'expected_generation':{'type':'integer'},'review_version':TEXT,'accept_unknown':{'type':'boolean'},'never_retry':{'type':'boolean'}},['task_id','key','authorization_id','user_authorization','authorization_source','authorization_issued_at','expected_generation','review_version','accept_unknown','never_retry'])},
    {'name':'phone_resume','description':'Resume your stopped ORIGINAL task after a current explicit user instruction in chat, without a second console click. Requires authorization wording/source, a unique ID, fresh session generation and task review digest, checked progress/uncertainty, cumulative call/attempt caps and absolute UTC epoch deadline (up to 24h). Trusted assistant attestation, not independent proof of consent. Counts/pending/history persist. Repeated identical request only returns receipt and NEVER reclaims after human takeover. Do not auto-create new authorization IDs after takeover. Then phone_wait and fresh observe; pending sends must be reconciled, never replayed.',
     'inputSchema':schema({'task_id':TEXT,'authorization_id':TEXT,'user_authorization':TEXT,'authorization_source':TEXT,'authorization_issued_at':{'type':'number'},'expected_generation':{'type':'integer'},'review_version':TEXT,'scope':TEXT,'review_note':TEXT,'checked_progress':{'type':'boolean'},'checked_uncertainty':{'type':'boolean'},'total_max_calls':{'type':'integer'},'total_max_deliveries':{'type':'integer'},'expires_at':{'type':'number'}},['task_id','authorization_id','user_authorization','authorization_source','authorization_issued_at','expected_generation','review_version','scope','review_note','checked_progress','checked_uncertainty','total_max_calls','total_max_deliveries','expires_at'])},
    {'name':'phone_start','description':'Start or renew ONE user-authorized whole task. For a current direct chat authorization, supply authorization_source and fresh expected_generation to select the idle phone without a console handoff. Otherwise intake_open must already be true. Never reuse prior authorization after human takeover. Takeover closes intake. Historic stopped tasks do not reserve the phone; uncertain sends remain protected. Supply the current user wording, unique authorization_id, call and outgoing-attempt allowances for THIS grant. On continuation max_calls and max_deliveries are ADDITIONAL stage allowances, not lifetime totals: subtract cumulative calls and ALL prior send attempts from the user-authorized task caps first. duration_seconds starts now; bound it by the authorized absolute deadline. Use phone_wait for an existing valid grant, never renew it automatically. Reuse task_id to continue existing work. Repeating the same request returns its receipt, never reactivates revoked control. Then phone_wait and observe. Does not start an AI model.',
     'inputSchema':schema({'title':TEXT,'instruction':TEXT,'task_id':TEXT,'authorization_source':TEXT,'authorization_issued_at':{'type':'number'},'expected_generation':{'type':'integer'},'user_authorization':{'type':'string','minLength':1,'maxLength':1000},'authorization_id':{'type':'string','minLength':8,'maxLength':100},'max_calls':{'type':'integer','minimum':2,'maximum':100000},'max_deliveries':{'type':'integer','minimum':0,'maximum':1000},'duration_seconds':{'type':'integer','minimum':60,'maximum':86400,'default':28800}},['user_authorization','authorization_id','max_calls','max_deliveries'])},
    {'name':'phone_session','description':'Compact status for this client only: task IDs, progress, a navigation-card summary or legacy remaining budget, pending send and blocker. No screen contents or full historic queue.', 'inputSchema':schema()},
    {'name':'phone_heartbeat','description':'Renew an existing valid lease without consuming task calls. Never grants control. Use while actively working, not to hold the phone for a stopped assistant.', 'inputSchema':schema()},
    {'name':'phone_status','description':'Read connection, ownership, specific waiting reasons and capability availability. Does not read screen contents.', 'inputSchema':schema()},
    {'name':'phone_submit','description':'Queue the phone part of your authorized task under your own agent identity. This does not dispatch to another agent.',
     'inputSchema':schema({'title':TEXT,'instruction':TEXT,'required_milestones':{'type':'array','items':TEXT,'maxItems':20}}, ['title','instruction'])},
    {'name':'phone_request_control','description':'Request control ONLY after a new direct user instruction in this conversation. Bind it to your own head task and fresh status generation. Supply the user wording and a unique authorization ID once; never automatically retry after human takeover. Then phone_wait and observe. This is an attestation by the trusted assistant, not independent proof of consent.',
     'inputSchema':schema({'task_id':TEXT,'expected_generation':{'type':'integer','minimum':0},'user_authorization':{'type':'string','minLength':1,'maxLength':1000},'authorization_id':{'type':'string','minLength':8,'maxLength':100},'expected_head':TEXT,'queue_switch_authorization':{'type':'string','minLength':1,'maxLength':1000}},['task_id','expected_generation','user_authorization','authorization_id'])},
    {'name':'phone_wait','description':'Wait up to 20 seconds for your next task and exclusive phone control. If waiting, stop phone actions and wait again when appropriate. If reason.code is reconnecting, the USB link dropped during your whole-task grant: keep this turn alive and call phone_wait again after retry_after seconds; the grant survives up to grace_seconds. After a new lease always observe before acting and confirm any pending delivery first.', 'inputSchema':schema()},
    {'name':'phone_tools','description':'Read actual device tool schemas and capability catalog under the lease. Catalog availability is not proof of task success.', 'inputSchema':schema()},
    {'name':'phone_call','description':'Call a listed phone tool under the current lease. Observe before every input; use fresh coordinates, never refs. On any error observe again, never replay an uncertain input.',
     'inputSchema':schema({'name':TEXT, 'arguments':{'type':'object','default':{}}}, ['name'])},
    {'name':'phone_step','description':'Execute ONE authorized input with checkpoint and fresh readback. Omit observation_id and the broker observes the screen itself first, so one call is one round trip; progress and next_action fall back to the saved checkpoint. No input retries. On a scope card, taps use an exact target (unlabeled icons by id are fine), or x/y from the card\'s own screenshot of the unchanged screen when the v8 tree misses a control; swipes use direction only, text or ENTER go to the focused field; only payment controls and password fields are refused. A refusal keeps the card open and returns reason and next_action: change target, never repeat it unchanged. Choose screenshot for custom editors/webviews; expected_text is only a substring diagnostic, not task verification.',
     'inputSchema':schema({'name':TEXT,'arguments':{'type':'object','default':{}},'target':schema({'id':TEXT,'text':TEXT,'label':TEXT,'type':TEXT}),'observation_id':TEXT,'progress':TEXT,'next_action':TEXT,'input_kind':{'type':'string','enum':['navigation','send'],'description':'Required for long tasks; accurately declare every outgoing send.'},'delivery_key':{'type':'string','minLength':1,'maxLength':160,'description':'Stable destination key for each outgoing message. Required by the long-task workflow for sends; never replay a used key.'},'observe':{'type':'string','enum':['text','screenshot'],'default':'text'},'expected_text':{'type':'string','minLength':1,'maxLength':500},'settle_ms':{'type':'integer','minimum':400,'maximum':5000,'default':400,'description':'Bounded delay before first readback for lazy-loaded content; not proof of readiness. Input is never repeated.'},'read_attempts':{'type':'integer','minimum':1,'maximum':3,'default':1}}, ['name'])},
    {'name':'phone_delivery_confirm','description':'Verify one pending outgoing message using fresh screen evidence after the send. No uncertain send may be replayed or counted. This records assistant judgment, not independent semantic proof.',
     'inputSchema':schema({'key':TEXT,'outcome':{'type':'string','enum':['delivered','not_sent']},'checks':{'type':'array','items':CHECK,'minItems':1,'maxItems':20}},['key','outcome','checks'])},
    {'name':'phone_milestone','description':'Seal a completed workflow stage BEFORE switching apps. Requires fresh passed checks. Key is immutable; reuse identical key/checks only for acknowledgement recovery. Historical stage evidence never replaces final fresh readback.',
     'inputSchema':schema({'key':{'type':'string','minLength':1,'maxLength':80},'checks':{'type':'array','items':CHECK,'minItems':1,'maxItems':20}},['key','checks'])},
    {'name':'phone_checkpoint','description':'Save completed progress and describe the next phone action so the user can understand and interrupt it.',
     'inputSchema':schema({'progress':TEXT,'next_action':TEXT,'wait_reason':{'type':'string','enum':['','user_unlock','user_decision','external_service'],'default':''}}, ['progress','next_action'])},
    {'name':'phone_finish','description':'Save results and release the phone. To mark verified, supply checks referring to broker-issued phone_harness_observation IDs from fresh reads after the last input. Otherwise the result is saved as unverified. Never use tool acknowledgements as proof. Store only minimal non-sensitive readbacks.',
     'inputSchema':schema({'result':TEXT,'blocked':{'type':'boolean','default':False},'required_milestones':{'type':'array','items':TEXT,'maxItems':20},'checks':{'type':'array','items':CHECK,'maxItems':20},'unresolved':{'type':'array','items':TEXT,'maxItems':20}}, ['result'])},
]


SLOTS = {'type':'array','items':{'type':'integer','minimum':1,'maximum':6},'uniqueItems':True,'maxItems':6}
TOOLS.append({'name':'phone_multiscreen','description':'Explicit model-backed multiscreen start/status/stop, owned-display list and yield-only single/all takeover. Handback is human-only; parent lease revocation stops all work. After natural lease expiry, phone_wait on the SAME task, then list/status to confirm old job cleanup and start_manual to recreate display resources under the new lease; use new job/display/observation IDs. This does not create a new phone task or reset its budget. Use phone_heartbeat during active non-phone analysis to keep the existing lease. screenshot returns image_base64 plus a 30-second visual observation. catalog lists installed launchable components. start_manual assigns 1–6 distinct installed apps. list returns free_slots. Optional preferred_slots falls back to free slots. step open_app reopens the assigned app. step home opens secondary HOME, apps opens the device-resolved ALL_APPS launcher, and back returns on the owned display. Use apps then screenshot and swipe to find installed app icons. screenshot refreshes the video keyframe before reading, including static screens. tap needs screenshot observation, fresh node and x/y inside its bounds; swipe needs screenshot and x/y/end_x/end_y. Observe after every input; no replay. Launcher nodes are allowed alongside the assigned app; send still requires candidate and delivery ledger.', 'inputSchema':schema({'operation':{'type':'string','enum':['start','start_manual','catalog','status','stop','list','takeover','takeover_all','observe','screenshot','step']},'instruction':TEXT,'preferred_slots':SLOTS,'job_id':TEXT,'display':{'type':'integer','minimum':1},'soak_seconds':{'type':'integer','minimum':0,'maximum':2400},'components':{'type':'array','items':TEXT,'minItems':1,'maxItems':6},'step_action':{'type':'string','enum':['click','text','ime_enter','scroll_forward','scroll_backward','tap','swipe','home','back','apps','open_app']},'node':{'type':'integer'},'x':{'type':'integer'},'y':{'type':'integer'},'end_x':{'type':'integer'},'end_y':{'type':'integer'},'value':TEXT,'observation_id':TEXT,'input_kind':{'type':'string','enum':['navigation','send']},'delivery_key':TEXT,'candidate':{'type':'object','description':'Required for send. Exact platform for the assigned package: 招聘平台 A or 招聘平台 B. Other apps use their authorized channel-specific send path. company and role must appear in the fresh display. Evidence and reviewed disqualifiers are checked by the shared index gate; never fabricate them.','properties':{'platform':{'type':'string','enum':['招聘平台 A','招聘平台 B']},'delivery_key':TEXT,'company':TEXT,'role':TEXT,'job_observation_id':TEXT,'screen_evidence_ref':TEXT,'company_evidence':{'type':'object','description':'Observed company facts, including observation_id and funding_stage/company_size/listed/foreign_enterprise/state_owned/recognized_brand as applicable.'},'disqualifiers_reviewed':{'type':'boolean'},'explicit_disqualifiers':{'type':'array','items':{'type':'object'}},'history_reconsideration_reason':TEXT},'required':['platform','delivery_key','company','role','disqualifiers_reviewed']}},['operation'])})

MATERIAL = schema({'name':TEXT,'sha256':{'type':'string','pattern':'^[0-9a-f]{64}$'},'bytes':{'type':'integer','minimum':1}},
                  ['name','sha256'])
ACTION = schema({'action':{'type':'string','enum':['click','text','wait']},'match':schema({'view':TEXT,'text':TEXT}),
                 'field':{'type':'string','enum':['body','title','search']},'seconds':{'type':'number'},'send':{'type':'boolean'}},
                ['action'])
TOOLS.append({'name':'phone_publish','description':
    'Trusted publish worker entry for the two publishing channels (xhs/douyin) only. It does NOT take the exclusive whole-phone lease: a job-search agent can keep that lease while this runs. Server-side, the broker mints a display-scoped job authorization bound to an existing task, one route, one account, one manuscript hash and this batch\'s material hashes; the client never receives or widens it. Each route gets its own virtual display, its own observation scope and its own single-screen reclaim. The primary screen is never a fallback. One send per stable send_key, unknown outcomes are read back before anything else, and an unsupported control fails that channel instead of guessing. This does not change safety settings, does not run the primary screen file picker or clipboard, and is not verified on a real device.',
    'inputSchema':schema({'operation':{'type':'string','enum':['start','status','list','grant','revoke','open','observe','step','readback','reclaim','close','check_profile','import_materials','pick_material','compose','inspect_works','review_back','verify_work','cleanup_preview']},
        'task_id':TEXT,'job_id':TEXT,'preferred_slots':SLOTS,'routes':{'type':'array','items':{'type':'string','enum':['xhs','douyin']},'minItems':1,'maxItems':2},
        'instruction':TEXT,'platform':{'type':'string','enum':['xhs','douyin']},'mode':{'type':'string','enum':['publish','draft']},
        'proof':schema({'payload':TEXT,'signature':TEXT},['payload','signature']),
        'name':TEXT,'account':TEXT,'title':TEXT,'body':TEXT,'manuscript_sha256':TEXT,'grant_key':TEXT,'send_key':TEXT,
        'selected_materials':{'type':'array','items':MATERIAL,'minItems':1,'maxItems':18},
        'actions':{'type':'array','items':ACTION,'minItems':1,'maxItems':40},
        'action':{'type':'string','enum':['click','text','wait','launch','scroll_forward','scroll_backward','xhs_resume_back']},'node':{'type':'integer'},
        'snapshot':TEXT,'observed_target':{'type':'object'},
        'value':TEXT,'field':{'type':'string','enum':['body','title','search']},
        'verdict':{'type':'string','enum':['published','not_published','unknown']},
        'evidence':{'type':'array','items':TEXT,'maxItems':10},'reason':TEXT,'force':{'type':'boolean'}},
        ['operation'])})

SELECTOR = schema({'id': TEXT, 'type': TEXT, 'text': TEXT, 'label': TEXT})
TOOLS.append({'name': 'phone_script', 'description':
    'Record or replay a main-display navigation script under the current lease. begin(name, keyword), '
    'observe to pick a unique control, step(package,target,action_kind), then confirm(check) from the '
    'new screen. input focuses an EditText and uses the keyword. Confirm actual result rows, not just the '
    'query echo. Repeat then save. list and run(id,keyword) replay with fresh checks. Navigation only; '
    'outgoing or destructive actions require their normal dedicated path. On a stopped run inspect, never retry blindly.',
    'inputSchema': schema({'operation': {'type': 'string', 'enum': [
        'begin','status','observe','step','confirm','save','list','run','cancel']},
        'name': TEXT, 'id': TEXT, 'keyword': TEXT, 'package': TEXT,
        'action_kind': {'type': 'string', 'enum': ['tap','input','back']},
        'target': SELECTOR, 'check': SELECTOR}, ['operation'])})

for _tool in TOOLS:
    if _tool['name'] in ('phone_start','phone_resume'):
        _tool['inputSchema']['properties']['execution_mode']={'type':'string','enum':['main','background']}


class BrokerRejected(RuntimeError):
    """A completed request rejected by the broker, distinct from a lost RPC."""


class Client:
    def __init__(self, state, agent, name):
        self.state, self.agent, self.name = Path(state), agent, name
        self.endpoint = self.identity = None
        self.lease = None
        self.session = None
        self.scope_attempted = False

    async def post(self, body):
        async with self.session.post(self.endpoint['url']+'/api/agent', json=body,
                headers={'X-Phone-Token':self.endpoint['token']},
                timeout=aiohttp.ClientTimeout(total=240 if body.get('action') == 'script' or (body.get('action'),body.get('operation')) == ('publish','import_materials') else 65)) as response:
            result = await response.json()
            if response.status != 200:
                raise BrokerRejected(result.get('error', 'Phone console request failed'))
            return result

    async def request(self, action, args=None):
        endpoint = json.loads((self.state/'endpoint.json').read_text())
        if self.endpoint != endpoint or self.identity is None:
            self.endpoint, self.lease = endpoint, None
            self.identity = await self.post({'action':'register', 'agent':self.agent, 'name':self.name})
        message = dict(args or {})
        if action == 'scope_start':
            source = message.get('authorization_source')
            if not isinstance(source,str) or not source.strip():
                raise ValueError('范围卡需要可定位到当前用户原话的唯一聊天来源')
            self.scope_attempted = True
            issued = time.time()
            state = await self.post({**self.identity, 'action':'session'})
            grant = hashlib.sha256((self.agent+'\0'+source.strip()).encode()).hexdigest()
            message.update(authorization_id='scope-'+grant, authorization_issued_at=issued,
                           expected_generation=state['generation'])
        if action == 'publish' and message.get('operation') == 'step':
            # The outer action routes the request; keep the inner click/text verb.
            message['publish_action'] = message.pop('action', None)
        result = await self.post({**message, **self.identity, 'action':action, 'lease':self.lease or ''})
        if action == 'wait' and result.get('lease'):
            self.lease = result.pop('lease')
        if action == 'wait' and (result.get('task') or {}).get('scope_card'):
            self.scope_attempted = True
        if action == 'finish':
            self.lease = None
        if action == 'scope_end': self.scope_attempted = False
        return result

    async def close_scope(self):
        if self.scope_attempted and self.identity:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(3):
                    await self.post({**self.identity, 'action':'scope_end'})


async def stdio(state, agent, name):
    client = Client(state, agent, name)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=65)) as session:
        client.session = session
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                await client.close_scope()
                return
            try:
                message = json.loads(line)
                ident = message.get('id')
                if ident is None: continue
                method = message.get('method')
                if method == 'initialize':
                    result = {'protocolVersion':'2024-11-05','capabilities':{'tools':{}},'serverInfo':{'name':'mopu','version':__version__},
                        'instructions':'Use phone_look for an idle screen, phone_scope_start for user-authorized navigation, or phone_start for a legacy whole task, then phone_wait. Continue the same task; heartbeat is free. Human takeover revokes the lease and grant. Never use another ADB/MCP path to bypass it. The queue does not start an AI model.'}
                elif method == 'ping': result = {}
                elif method == 'tools/list': result = {'tools':TOOLS}
                elif method == 'tools/call':
                    params = message.get('params', {})
                    name = params.get('name', '')
                    if name not in {t['name'] for t in TOOLS}: raise ValueError('Unknown tool')
                    action = name.removeprefix('phone_')
                    try:
                        value = await client.request(action, params.get('arguments', {}))
                        result = value if action in ('call','step','look') else {'content':[{'type':'text','text':json.dumps(value,ensure_ascii=False)}]}
                    except Exception as exc:
                        result = {'isError':True,'content':[{'type':'text','text':str(exc)+'; inspect current state before any new input.'}]}
                else:
                    print(json.dumps({'jsonrpc':'2.0','id':ident,'error':{'code':-32601,'message':'Method not found'}}),flush=True)
                    continue
                print(json.dumps({'jsonrpc':'2.0','id':ident,'result':result},ensure_ascii=False),flush=True)
            except (ValueError, KeyError) as exc:
                print(json.dumps({'jsonrpc':'2.0','id':None,'error':{'code':-32600,'message':str(exc)}}),flush=True)
