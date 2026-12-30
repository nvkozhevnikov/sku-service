"""Leased nine-source queue runtime: shared host gate, manifests and SQL receipts.

REFRESH uses frozen known URLs; DISCOVERY uses source-specific public traversal;
RESUME reconciles original captures against SQL before any further product GET.
This module never reconciles missing products or changes canonical identities.
"""
from contextvars import ContextVar
from dataclasses import asdict,replace
from datetime import datetime, timezone
from pathlib import Path
from collections import Counter
import hashlib, json, logging, math, os, re, time, threading
from urllib.parse import urlsplit
from urllib.error import URLError
from universal_supplier.robots_rules import RobotsRules
from universal_supplier import source_access
from universal_supplier.source_address import capture_codes

from .host_fetch import BoundedHostFetcher, compile_policy, host_key, FrozenScopeRefusal
from .source_resume import SourceCheckpoint, classify, pending_manifest, digest
from .source_discovery import HOSTS, root_urls, validate_node, decode_node
from .source_jobs import RUNTIME_SOURCES, NATIVE_SOURCES, validate_url, parse_existing, parse_family, DEFAULT_MAX_DISCOVERY_PAGES
from .rate_control import SystemClock
from .source_backend import SourceAddressRejected, SourceUpdateRejected
from .transport_diagnostics import safe_message, technical_code
from universal_supplier.adapters import cnc1_metalcraft
from universal_supplier.adapters.intervesp import IntervespCategoryPage
from universal_supplier.commercial_persistence import HttpCapture, product_card_from_snapshot
from universal_supplier.http_capture import (ProductTargetOutsideBatch, UrllibPublicHttpClient,
                                             MAX_RESPONSE_BYTES, public_transport_url, sanitise_html)
from universal_supplier.ltt_uss_capture import sanitise_for_charset, charset_from_response
from universal_supplier.kami_checkpoint import write_checkpoint

LOGGER = logging.getLogger(__name__)
LEASED_HOST = ContextVar('source_collector_leased_host', default=None)
# Other trusted domains whose lock this job holds as well (ADR-040).
LEASED_EXTRA = ContextVar('source_collector_leased_extra', default=frozenset())
LEASE_ALIVE = ContextVar('source_collector_lease_alive', default=None)
MODES = ('REFRESH', 'DISCOVERY', 'RESUME')
AGENT = 'UniversalSupplierReadOnly/1.0'
ROBOTS_EXCEPTION_KIND = 'robots-policy-exception/v1'
MANUAL_NETWORK_PAUSES = (60, 120, 240)
# The run page shows the first records; the counters keep the full picture.
MAX_REQUEST_ISSUES = 500


def signed_robots_exception(code, robots_sha256, minimum):
    """The only path below a robots Crawl-delay/Request-rate: an explicit
    approval block signed against the exact robots bytes, active session only.

    Returns the exception block when every identity check passes, else None;
    the caller then keeps the default ROBOTS_REQUIRES_SLOWER_PROFILE stop.
    """
    from . import automation_execution
    session = automation_execution.ACTIVE
    rule = (session.value['suppliers'].get(code) or {}) if session else {}
    value = rule.get('robots_policy_exception')
    if not value or value.get('format') != ROBOTS_EXCEPTION_KIND: return None
    if value.get('requires_operator_confirmation') is not True: return None
    if value.get('source') != code or value.get('robots_sha256') != robots_sha256: return None
    try:
        declared = float(value['declared_minimum_seconds'])
        applied = float(value['applied_min_request_interval_seconds'])
    except (KeyError, TypeError, ValueError): return None
    if declared != minimum or not 0 < applied < declared: return None
    return value


class CardExtractionError(ValueError):
    """Only pre-ingest extraction/identity errors are isolatable, never SQL errors."""
    def __init__(self, reason, category='parse',proof=None):
        super().__init__(reason)
        self.category=category
        self.proof=proof


def mass_identity_failure(terminal, gate_size):
    """Semantic data quality STOP requires enough failures and a majority.

    Count the whole actual phase, including earlier COMMITTED receipts, rather
    than treating three new ambiguous cards after 59 successes as site failure.
    """
    attempted = semantic = 0
    for row in terminal.values():
        if row['state'] == 'NOT_REQUESTED':
            continue
        if row['state'] == 'QUARANTINED':
            isolation = row['receipt'].get('isolation', {})
            if isolation.get('category') == 'page_role':
                continue
            if isolation.get('category') == 'identity':
                semantic += 1
        attempted += 1
    return semantic >= gate_size and semantic * 2 >= attempted

def engine_fingerprint():
    root=Path(__file__).resolve().parents[2]
    files=sorted([*root.joinpath('universal_supplier').rglob('*.py'),*root.joinpath('sterbrust_matching').rglob('*.py')])
    return digest({p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in files})

def evidence_root():
    return Path(os.environ.get('SOURCE_RUNNER_EVIDENCE_ROOT', Path(__file__).resolve().parents[2]/'reports/source-runner-evidence')).resolve()

def job_dir(code,owner):return evidence_root()/code/('job-'+str(owner))

def frozen_json(path,value):
    """No overwrite of manifests, archived responses or original input."""
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    raw=json.dumps(value,sort_keys=True,ensure_ascii=False,default=str).encode()
    try:
        with path.open('xb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
    except FileExistsError:
        if path.read_bytes()!=raw:raise ValueError('IMMUTABLE_SOURCE_EVIDENCE_CHANGED')
    return hashlib.sha256(raw).hexdigest()

def checked_input(value,code,*,previous_engine=None):
    if value.get('format')!='source-runtime-input/v1' or value.get('supplier_code')!=code:raise ValueError('SOURCE_INPUT_NAMESPACE')
    if value.get('mode') not in ('REFRESH','DISCOVERY'):raise ValueError('SOURCE_INPUT_MODE')
    if value.get('engine_sha256')!=engine_fingerprint() and (
            previous_engine is None or value.get('engine_sha256')!=previous_engine):
        admitted=False
        from . import automation_execution as _automation
        session=getattr(_automation,'ACTIVE',None)
        if session is not None:
            # A signed mixed-recovery RESUME child legitimately carries its
            # parent's frozen input; the block pins that exact parent engine.
            block=((session.value['suppliers'].get(code) or {}).get('mixed_recovery') or {})
            admitted=(block.get('format')=='commercial-mixed-recovery/v1'
                and block.get('requires_operator_confirmation') is True
                and block.get('source')==code
                and block.get('parent_engine_sha256')==value.get('engine_sha256'))
        if os.environ.get('STERBRUST_LIVE11_RECOVERY_FILE'):
            from .source_recovery import allow_old_input
            allow_old_input(value)
        elif not admitted:raise ValueError('SOURCE_ENGINE_CHANGED_REQUIRES_REVIEW')
    entries=value.get('entries',[]);urls=set();ids=set()
    if len(entries)>100000:raise ValueError('SOURCE_INPUT_TOO_LARGE')
    for e in entries:
        validate_url(code,e['url'])
        if e['url'] in urls:raise ValueError('DUPLICATE_SOURCE_URL')
        urls.add(e['url'])
        ext=e.get('source_external_id')
        if ext:
            if not isinstance(ext,str) or ext in ids:raise ValueError('DUPLICATE_SOURCE_ID')
            ids.add(ext)
    if value['mode']=='REFRESH' and not entries:raise ValueError('REFRESH_HAS_NO_KNOWN_URLS')
    for u in value.get('seeds',[]):validate_node(code,u)
    if value['mode']=='DISCOVERY' and not value.get('seeds'):raise ValueError('DISCOVERY_SEEDS_REQUIRED')
    if 'discovery_known_urls' in value:
        known=value['discovery_known_urls']
        if (value['mode']!='DISCOVERY' or not isinstance(known,list) or len(known)>200000
                or any(type(url) is not str or not url or len(url)>4096 for url in known)
                or known!=sorted(set(known))):
            raise ValueError('DISCOVERY_KNOWN_URLS_INVALID')
    if 'canary' in value:
        from .source_canary import validate_input
        validate_input(value)
    return value

def read_input(code,owner,sha,*,previous_engine=None):
    data=json.loads((job_dir(code,owner)/'input.json').read_text(encoding='utf-8'))
    checked_input(data,code,previous_engine=previous_engine)
    if digest(data)!=sha:raise ValueError('RESUME_INPUT_CHANGED')
    return data

def runtime_enabled():return os.environ.get('STERBRUST_SOURCE_RUNTIME_ENABLED')=='YES'

def run_source(job,config,*,backend_factory=None,client_factory=None,clock=None):
    from .manual_collection import MANUAL_SOURCE_MINIMUMS, resume_duration_override, running_manually
    from . import automation_execution
    manual=running_manually(job)
    manual_resume=job.settings_snapshot.get('manual_resume') if manual else None
    manual_marker = job.settings_snapshot.get('manual_collection') if manual else {}
    manual_robots_attempts=manual_marker.get('robots_attempts',1) if manual else None
    if job.settings_snapshot.get('source_batch'):
        from .source_batch import validate_snapshot
        validate_snapshot(job.settings_snapshot)
    code=job.supplier_code
    if code not in RUNTIME_SOURCES or job.adapter_name!=code:raise ValueError('SOURCE_JOB_NAMESPACE')
    if os.environ.get('STERBRUST_ALLOW_SUPPLIER_HTTP')!='YES':raise PermissionError('LIVE_SUPPLIER_HTTP_NOT_AUTHORIZED')
    if not runtime_enabled():raise PermissionError('SOURCE_RUNTIME_NOT_ENABLED')
    # The frozen rules say which domain this job asks and how far it follows a
    # redirect. A job without them keeps the host from the code and the old rules.
    access=source_access.frozen_access(job.settings_snapshot.get('source_input'))
    source_host=access['domains']['active'] if access else HOSTS[code]
    if LEASED_HOST.get()!=job.domain or job.domain!=host_key('https://'+source_host):raise PermissionError('CURRENT_HOST_LEASE_REQUIRED')
    settings=job.settings_snapshot.get('crawl_settings') or {}
    manual_launch=(manual and not (job.settings_snapshot.get('automation') or job.settings_snapshot.get('source_batch'))
                   and automation_execution.ACTIVE is None)
    # The signed snapshot says whose pause applies. An administrator's range
    # entered at launch has priority over robots.txt; otherwise robots.txt
    # can only make the saved range slower.
    admin_pace=manual_launch and settings.get('admin_pace_priority') is True
    manual_pacing=manual_launch and not admin_pace and settings.get('respect_live_robots_pace') is True
    mode=settings.get('collection_mode','REFRESH')
    if mode not in MODES:raise ValueError('SOURCE_MODE')
    persist=settings.get('persist_source_data',False)
    if type(persist) is not bool:raise ValueError('PERSIST_SOURCE_DATA_MUST_BE_BOOLEAN')
    if persist and os.environ.get('STERBRUST_ALLOW_SOURCE_WRITES')!='YES':raise PermissionError('SOURCE_WRITES_NOT_AUTHORIZED')
    if mode=='RESUME' and not persist:raise PermissionError('RESUME_REQUIRES_SQL_READBACK')
    limit=settings.get('max_products');pages=settings.get('max_discovery_pages',DEFAULT_MAX_DISCOVERY_PAGES)
    original_seconds=settings.get('max_run_duration_seconds',300)
    if type(limit) is not int or not 1<=limit<=100000 or type(pages) is not int or not 1<=pages<=100000:raise ValueError('SOURCE_URL_BUDGET')
    if type(original_seconds) not in (int,float) or not math.isfinite(original_seconds) or not 0<original_seconds<=86400:raise ValueError('SOURCE_TIME_BUDGET')
    override=resume_duration_override(job.settings_snapshot) if manual else None
    seconds=override or original_seconds
    clock=clock or SystemClock();start=clock.monotonic();deadline=start+seconds
    approval_deadline = None
    if 'expires_at' in manual_marker:
        approval_deadline = datetime.fromisoformat(manual_marker['expires_at'])
        remaining_seconds = (approval_deadline - datetime.now(timezone.utc)).total_seconds()
        if remaining_seconds <= 0:
            raise PermissionError('MANUAL_WAITING_EXPIRED')
        deadline = min(deadline, start + remaining_seconds)
    rate=compile_policy(code,'https://'+source_host,job.settings_snapshot.get('rate_settings'),approval=settings.get('host_policy_approval'))
    if original_seconds>rate.max_run_duration_seconds:raise ValueError('TIME_BUDGET_EXCEEDS_HOST_PROFILE')
    # A resume must use the original input AND original policy; no hidden speedup.
    owner=settings.get('resume_owner_job_id',job.id) if mode=='RESUME' else job.id
    if type(owner) is not int or owner<1:raise ValueError('RESUME_OWNER')
    if mode=='RESUME':
        original=read_input(code,owner,settings['resume_input_sha256'],
                            previous_engine=manual_resume['previous_engine'] if manual_resume else None)
        if original['rate_policy']!=rate.snapshot():raise ValueError('RESUME_POLICY_CHANGED')
    else:
        original=job.settings_snapshot.get('source_input')
        if original is None:
            # Legacy saved manifest can seed REFRESH but never supply fake HTTP
            # observation metadata for this fresh collection.
            from .source_jobs import load_manifest
            _,data=load_manifest(settings,code,deadline=deadline,clock=clock.monotonic)
            original={'format':'source-runtime-input/v1','supplier_code':code,'mode':mode,
                'entries':[{'url':e['url'],'source_external_id':e['source_external_id']} for e in data['entries']],
                'seeds':root_urls(code) if mode=='DISCOVERY' else [],'rate_policy':rate.snapshot(),'engine_sha256':engine_fingerprint()}
        original=checked_input(original,code)
        if original['rate_policy']!=rate.snapshot():raise ValueError('SOURCE_POLICY_SNAPSHOT_CHANGED')
    if source_access.frozen_access(original)!=access:raise ValueError('SOURCE_ACCESS_SNAPSHOT_CHANGED')
    canary=original.get('canary')
    new_discovery='discovery_known_urls' in original
    if new_discovery and not (manual and canary):
        raise PermissionError('MANUAL_DISCOVERY_AUTHORIZATION_REQUIRED')
    if original['mode']=='REFRESH' and len(original['entries'])>limit:raise ValueError('SNAPSHOT_EXCEEDS_APPROVED_TOTAL_CAP')
    gate_size=(canary or {}).get('safety_gate_size',settings.get('safety_gate_size',5))
    if type(gate_size) is not int or not 1<=gate_size<=20:raise ValueError('SAFETY_GATE_SIZE')
    gate_passed=False
    if settings.get('source_canary') or canary:
        if not canary:raise ValueError('CANARY_SNAPSHOT_MISSING')
        if job.settings_snapshot.get('automation'):
            from .automation_execution import validate_job
            validate_job(job.settings_snapshot)
            if job.trigger_type!='schedule':raise ValueError('AUTOMATION_SCHEDULE_ONLY')
        elif job.trigger_type!='manual' or job.crawl_type!='full':raise ValueError('CANARY_MANUAL_JOB_REQUIRED')
        from .source_canary import validate_input,validate_config
        validate_config(config);validate_input(original,settings,config)
        if not canary['supplier_enabled'] or canary['supplier_id']!=job.supplier_id:raise PermissionError('CANARY_SUPPLIER_DISABLED_OR_CHANGED')
    sha=digest(original);folder=job_dir(code,owner)
    frozen_json(folder/'input.json',original)
    if mode=='RESUME' and not (folder/'checkpoint.json').is_file():raise ValueError('RESUME_CHECKPOINT_MISSING')
    validate=lambda u:validate_url(code,u)
    cp=SourceCheckpoint(evidence_root(),code,owner,sha,validator=validate,lease_acquired=True)
    if manual_resume and cp.expected!=manual_resume['checkpoint_sha256']:
        raise ValueError('RESUME_CHECKPOINT_CHANGED')
    retry_network=(manual_resume or {}).get('retry_network_urls')
    retry_target=None
    discovery=SourceCheckpoint(evidence_root()/'discovery',code,owner,sha,validator=lambda u:validate_node(code,u),lease_acquired=True)
    if mode!='RESUME' and (cp.state['revision'] or discovery.state['revision']):raise ValueError('EXISTING_JOB_REQUIRES_EXPLICIT_RESUME')
    if mode!='RESUME':cp.add_urls([])
    run_folder=job_dir(code,job.id);run_folder.mkdir(parents=True,exist_ok=True)
    stop_file=run_folder/'STOP_REQUESTED'
    lease_alive=LEASE_ALIVE.get()
    batch_execution_until=None
    def stopped():
        if approval_deadline is not None and datetime.now(timezone.utc) >= approval_deadline:
            return 'MAX_RUN_DURATION_EXCEEDED'
        from .source_autonomy import stop_reason
        autonomous_stop=stop_reason()
        if autonomous_stop:return autonomous_stop
        from .automation_execution import stop_reason as automation_stop_reason
        automation_stop=automation_stop_reason()
        if automation_stop:return automation_stop
        from .automation_execution import source_stop_reason
        if source_stop_reason(code):return source_stop_reason(code)
        envelope = job.settings_snapshot.get('source_batch')
        if envelope and datetime.now(timezone.utc) >= (batch_execution_until or datetime.fromisoformat(envelope['deadline'])):
            return 'BATCH_WINDOW_EXPIRED'
        if lease_alive is not None and not lease_alive():return 'HOST_LEASE_LOST'
        try:return stop_file.read_text(encoding='utf-8').strip()[:1000] or 'OPERATOR_STOP'
        except FileNotFoundError:return False
    entries=list(original['entries'])
    backend=None;run_id=None;fetcher=None;dispatch_budget=None;rows=[];committed=[];matching_pending=[];errors=[];termination=None
    count_names=('new_products','changed_products','unchanged_products','new_offers','changed_offers','unchanged_offers')
    sql_counts={k:0 for k in count_names};counts_known=True
    http_started=clock.monotonic();http_seconds=0.;sql_seconds=0.;parse_seconds=0.;matching_seconds=None
    identity={'status':'NOT_RUN','matching_applied':False,'total':0};records={};robot=None
    robots_exception_applied=None
    robots_pacing=None
    source_pacing=None
    request_issues = []
    issue_counts = Counter()
    quarantine_counts = Counter()
    isolated=[];consecutive_card_errors=0;network_pauses=0
    extra_robots={};unavailable_hosts={};untrusted_streak=0;shown_ids={};quality_fields={}
    from .run_quality import page_fields
    stored_urls={e['url']:e['stored_url'] for e in entries if e.get('stored_url')}
    network_backoff=0
    from .source_resume import (MANUAL_TRANSPORT_ERRORS, MANUAL_HTTP_TRANSIENT, RETRYABLE_CARD_ERRORS,
                                TRANSIENT_CARD_HTTP_STATUSES, MANUAL_TLS_EOF, STOPPED_REQUEST,
                                manual_redirect_receipt, manual_stop_receipt, manual_transport_receipt,
                                quarantine_evidence_present)

    def deferred_count(checkpoint):
        return sum(item['receipt'].get('isolation',{}).get('category') in RETRYABLE_CARD_ERRORS
                   for item in checkpoint.state['terminal'].values())

    try:
        recovery_proof = None
        blocked_scope_urls=set()
        approved=None;scope_policy_active=False
        if job.settings_snapshot.get('source_batch'):
            from .source_recovery import ENV,approval,require
            if os.environ.get(ENV+'_FILE'):
                approved,_=approval()
                from .source_autonomy import require_active
                require_active(approved)
                from .source_recovery import execution_deadline
                if approved.get('continuation',{}).get('operator_extension'):
                    batch_execution_until=execution_deadline(approved)
                require(approved['batch_id']==job.settings_snapshot['source_batch']['id'],'RECOVERY_BATCH_CHANGED')
                blocked_scope_urls={i['url'] for i in approved.get('continuation',{}).get('quarantine',[])
                    if i.get('kind')=='operator-scope-quarantine/v1' and i['source']==code}
                if approved.get('continuation',{}).get('scope_policy'):
                    from .source_recovery import scope_policy
                    scope_policy(approved);scope_policy_active=True
        if (job.settings_snapshot.get('source_batch') or {}).get('recovery'):
            if mode != 'RESUME':raise ValueError('RECOVERY_REQUIRES_RESUME')
            from .source_recovery import runtime_proof
            recovery_proof = runtime_proof(job,config)
            if recovery_proof['kind']=='matching-only':
                identity = {**recovery_proof['result'], 'matching_applied':False, 'matching_reused':True, 'recovery_parent_job_id':recovery_proof['parent_job_id'], 'recovery_run_id':recovery_proof['run_id']}
        if mode=='RESUME' and cp.state['inflight']:raise ValueError('UNCERTAIN_PRODUCT_RECEIPT_REQUIRES_OPERATOR')
        if persist:
            if backend_factory is None:
                from .source_backend import SourceBackend
                backend=SourceBackend(config,code)
            else:backend=backend_factory(config,code)
            run_id=backend.start(job,mode)
            if manual:
                backend.progress({'collection_mode':mode,
                    'phase':'PREPARING','owner_job_id':owner,'input_sha256':sha,
                    'remaining':len(entries) if mode=='REFRESH' else len(cp.state['frontier']),
                    'found':len(entries) if original['mode']=='REFRESH' else None,
                    'sql_committed':sum(item['state']=='COMMITTED' for item in cp.state['terminal'].values())})
        def allowed(url):
            if url==robots_url and robot is None:return True
            chain=current_chain()
            if chain is not None and robot is None and url in chain.approved:return True  # robots.txt itself moved
            rules=robot if host_key(url)==host_key('https://'+source_host) else extra_robots.get(host_key(url))
            return rules is not None and rules.can_fetch(AGENT,url)
        robots_url='https://'+source_host+'/robots.txt'
        dispatch_budget=None
        if canary and (original['mode']=='REFRESH' or new_discovery):
            from .source_canary import DispatchBudget
            isolate_repeats=False
            if approved and approved.get('continuation',{}).get('operator_extension'):
                from .source_recovery import extension_authorization
                extension_authorization(approved);isolate_repeats=True
            dispatch_budget=DispatchBudget(original,robots_url,isolate_repeats=isolate_repeats,
                                           robots_limit=manual_robots_attempts or 1)
            if retry_network is not None:dispatch_budget.attempts=1
        frozen_urls={entry['url'] for entry in original['entries']}
        wire_scope = {}
        page_starts={page_key(url):url for url in frozen_urls}
        # Final addresses already read by this queue, also by its earlier parts.
        claimed_targets={page_key(row['receipt']['original_capture_metadata']['final_url']):url
                         for url,row in cp.state['terminal'].items()
                         if access and (row['receipt'].get('original_capture_metadata') or {}).get('redirects')}
        claim_lock=threading.Lock()
        known_pages={page_key(u) for u in original.get('discovery_known_urls',())} if access else set()
        def current_chain():return fetcher.current_chain() if fetcher is not None else None
        def decide_redirect(target,chain,scope):
            """Job-level decision about one hop. The hop is refused before any request."""
            refused=source_access.RedirectRefused
            host=host_key(target);main=host==host_key('https://'+source_host)
            if scope=='robots':
                if urlsplit(target).path!='/robots.txt' or host!=host_key(chain.start):raise refused(source_access.OUT_OF_SCOPE)
                return
            if not main and host not in extra_robots:raise refused(source_access.HOST_NOT_READY)
            if not allowed(target):raise refused(source_access.ROBOTS)
            if scope=='discovery':
                try:validate_node(code,target)
                except ValueError:raise refused(source_access.OUT_OF_SCOPE) from None
                return
            try:
                if urlsplit(target).path in ('','/'):raise ValueError('SOURCE_ROOT_IS_NOT_A_CARD')
                validate_url(code,target)
            except ValueError:raise refused(source_access.NOT_PRODUCT) from None
            page=page_key(target)
            if page==page_key(chain.start):return  # Same page, only the slash or www differs.
            if page in page_starts:raise refused(source_access.IN_QUEUE)
            if page in known_pages:raise refused(source_access.KNOWN)
            with claim_lock:
                if claimed_targets.setdefault(page,chain.start)!=chain.start:raise refused(source_access.IN_QUEUE)
        discovery_products_selected=False
        if manual and canary and code in ('ltt_msk', 'ltt_sib', 'ltt_yug') and original['mode']=='REFRESH':
            for logical in frozen_urls:
                wire = public_transport_url(logical)
                if wire in wire_scope and wire_scope[wire] != logical:
                    raise ValueError('SOURCE_TRANSPORT_URL_COLLISION')
                wire_scope[wire] = logical
        def request_url(url):
            chain=current_chain()
            if chain is not None and url in chain.approved:return url
            url = wire_scope.get(url, url)
            if url in blocked_scope_urls:
                if fetcher is not None:fetcher.stop('OPERATOR_SCOPE_QUARANTINE_NO_HTTP')
                raise ValueError('OPERATOR_SCOPE_QUARANTINE_NO_HTTP')
            outside_retry=retry_network is not None and url not in (robots_url,retry_target)
            outside_refresh=(canary or scope_policy_active) and original['mode']=='REFRESH' and url!=robots_url and url not in frozen_urls
            outside_discovery=(new_discovery and discovery_products_selected
                               and url!=robots_url and url not in frozen_urls)
            already_saved=manual and cp.state['terminal'].get(url,{}).get('state')=='COMMITTED'
            if outside_retry or outside_refresh or outside_discovery or already_saved:
                if manual:
                    from universal_supplier.url_safety import validate_public_http_url
                    p=urlsplit(url)
                    if (p.scheme=='https' and host_key(url)==host_key('https://'+source_host)
                            and not p.query and not p.fragment):
                        validate_public_http_url(url)
                        raise ProductTargetOutsideBatch('CANARY_URL_OUTSIDE_FROZEN_BATCH')
                    if fetcher is not None:fetcher.stop('MANUAL_REDIRECT_TARGET_NOT_ALLOWED')
                    raise ValueError('MANUAL_REDIRECT_TARGET_NOT_ALLOWED')
                if scope_policy_active:
                    try:
                        from universal_supplier.url_safety import validate_public_http_url
                        p=urlsplit(url)
                        if (host_key(url)!=host_key('https://'+source_host) or p.scheme!='https' or
                                p.port not in (None,443) or p.fragment):raise ValueError('UNSAFE_SCOPE_REFUSAL_TARGET')
                        validate_public_http_url(url)
                    except ValueError:pass  # Unsafe/cross-host target remains the original global STOP.
                    else:raise FrozenScopeRefusal(url)
                if fetcher is not None:fetcher.stop('CANARY_URL_OUTSIDE_FROZEN_BATCH')
                raise ValueError('CANARY_URL_OUTSIDE_FROZEN_BATCH')
            if url==robots_url:return url
            if new_discovery and not discovery_products_selected:return validate_node(code,url)
            try:return validate_url(code,url)
            except ValueError:return validate_node(code,url)
        isolate_timeouts=False
        if scope_policy_active and approved.get('continuation',{}).get('timeout_authorization'):
            from .source_recovery import timeout_authorization
            timeout_authorization(approved);isolate_timeouts=True
        fetcher=BoundedHostFetcher(source_host,rate,client_factory or UrllibPublicHttpClient,
            validator=request_url,robots_allowed=allowed,robots_delay_seconds=0,
            lease_acquired=True,clock=clock,stop_requested=stopped,source=code,approval=settings.get('host_policy_approval'),defer_first_start=True,isolate_timeouts=isolate_timeouts,
            prevent_unknown_retry=bool(job.settings_snapshot.get('automation')),robots_url=robots_url,
            manual_product_attempts=manual,manual_robots_attempts=manual_robots_attempts,
            redirect_rule=access['redirects'] if access else None,
            trusted_hosts=access['domains']['trusted'] if access else (),
            redirect_decider=decide_redirect if access else None)
        source_minimum=MANUAL_SOURCE_MINIMUMS.get(code,0)
        if (manual_pacing or admin_pace) and source_minimum>rate.min_request_interval_seconds:
            source_pacing={'requested_minimum_seconds':rate.min_request_interval_seconds,
                           'minimum_seconds':source_minimum}
            rate=fetcher.limiter.raise_minimum_interval(source_minimum)
        fetcher.stop_sink=lambda reason:frozen_json(run_folder/'FIRST_STOP.json',{'reason':reason,'job_id':job.id,'observed_at':datetime.now(timezone.utc).isoformat()})
        if dispatch_budget:
            def guard_dispatch(url):
                if not new_discovery or url==robots_url or discovery_products_selected:
                    dispatch_budget(wire_scope.get(url,url))
            fetcher.request_start_guard=guard_dispatch
        capture_archive_lock = threading.Lock()
        def archive(outcome):
            if outcome.response is None:return
            response=outcome.response
            if len(response.body)>MAX_RESPONSE_BYTES:raise ValueError('SOURCE_RESPONSE_TOO_LARGE')
            charset=charset_from_response(response)
            raw=response.body
            response_sha256=hashlib.sha256(raw).hexdigest()
            if code=='delta_tehno':
                # Markup that is not a part of the card must not reach
                # the disk, and the fetcher must not hold the raw page until the job ends.
                from universal_supplier.adapters.delta_tehno import public_body
                raw=public_body(raw)
                object.__setattr__(outcome,'response',replace(response,body=raw))
            xml='xml' in (response.content_type or '').lower()
            body=raw if xml else sanitise_for_charset(raw,charset) if code.startswith('ltt_') or code=='uss_stanko' else sanitise_html(raw,response.content_type)
            h=hashlib.sha256(body).hexdigest();dest=folder/'captures'/(h+('.xml' if xml else '.html'));dest.parent.mkdir(parents=True,exist_ok=True)
            # Identical concurrent bodies share one immutable hash path. Readers
            # must not mistake the first writer's unfinished file for corruption.
            with capture_archive_lock:
                try:
                    with dest.open('xb') as stream:stream.write(body);stream.flush();os.fsync(stream.fileno())
                except FileExistsError:
                    if hashlib.sha256(dest.read_bytes()).hexdigest()!=h:raise ValueError('CAPTURE_FILE_CHANGED')
            record={'url':outcome.url,'final_url':response.final_url,'http_status':response.status_code,
                'content_type':response.content_type,'observed_at':outcome.observed_at.isoformat(),
                'response_sha256':response_sha256,'evidence_sha256':h,'file':str(dest),'redirects':response.redirects,
                'attempts':outcome.attempts,'error':outcome.error,'retry_after_seconds':outcome.retry_after_seconds,
                'origin_job_id':owner,'input_sha256':sha}
            if response.redirect_statuses:record['redirect_statuses']=list(response.redirect_statuses)
            if outcome.url in stored_urls:record['stored_url']=stored_urls[outcome.url]
            # Exact raw sitemap paths are XML, contain only discovery evidence;
            # product bodies are sanitised with source charset before archival.
            frozen_json(folder/'responses'/(hashlib.sha256((outcome.url+'|'+record['observed_at']).encode()).hexdigest()+'.json'),record)
            records[outcome.url]=record
            if outcome.url in cp.state['inflight'] and response.status_code==200 and not outcome.error:
                cap=capture_from_record(record)
                cp.record_terminal([receipt_for(outcome.url,'HTTP_CAPTURED_NOT_COMMITTED',cap,code,owner,sha)])
        fetcher.receipt_sink=archive
        error_files={}
        def archive_error(outcome):
            value={'at':datetime.now(timezone.utc).isoformat(),'job_id':job.id,'owner_job_id':owner,
                'input_sha256':sha,'url':safe_message(outcome.url),'transport_started':outcome.transport_started,
                'http_status':None if outcome.response is None else outcome.response.status_code,
                'diagnostics':outcome.error_diagnostics}
            key=hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()
            path=run_folder/'transport-errors'/(key+'.json')
            frozen_json(path,value)
            error_files[outcome.url]=path
        fetcher.error_sink=archive_error

        def record_request_issue(url, scope, *, response=None, error=None):
            # Diagnostics only: a failure here must never replace the request outcome.
            try:
                note_request_issue(url, scope, response=response, error=error)
            except Exception:
                LOGGER.warning('source_request_issue_not_recorded source=%s job=%s', code, job.id, exc_info=True)

        def note_request_issue(url, scope, *, response=None, error=None):
            from .rate_control import retry_after_seconds

            issue = {'url': safe_message(url), 'scope': scope,
                     'at': datetime.now(timezone.utc).isoformat()}
            if response is not None:
                issue.update(status=response.status_code, retry_after=retry_after_seconds(response.headers or {}))
            else:
                cause = error.reason if isinstance(error, URLError) and isinstance(error.reason, BaseException) else error
                issue['error_type'] = type(cause).__name__
                reason = technical_code(str(cause)) if isinstance(cause, (ValueError, PermissionError)) else None
                if reason:
                    issue['reason'] = reason
            issue_counts[f"{scope}:{issue.get('status') or issue.get('reason') or issue.get('error_type')}"] += 1
            if len(request_issues) < MAX_REQUEST_ISSUES:
                request_issues.append(issue)
            LOGGER.debug('source_request_issue source=%s job=%s run=%s stage=%s status=%s error_type=%s reason=%s',
                           code, job.id, run_id, scope, issue.get('status'), issue.get('error_type'), issue.get('reason'))

        fetcher.request_issue_sink = record_request_issue
        origin={'source':code,'job_id':owner,'manifest_sha256':sha}

        product_attempts=dispatch_budget.attempts if dispatch_budget is not None else rate.max_attempts
        if retry_network is not None:product_attempts=1

        def defer_card_error(checkpoint, receipt, attempt_limit):
            url = receipt['url']
            history = checkpoint.state['terminal'].get(url, {}).get('history', [])
            previous_failures = sum(item.get('isolation', {}).get('category') in RETRYABLE_CARD_ERRORS
                                    for item in history)
            retry = previous_failures + 1 < attempt_limit and receipt['isolation']['category'] != MANUAL_TLS_EOF
            checkpoint.record_terminal([receipt], defer_to_tail=retry)

        def defer_transport_error(checkpoint,outcome,attempt_limit):
            nonlocal consecutive_card_errors
            if not (manual and (outcome.timeout_refusal or outcome.disconnect_refusal) and outcome.response is None
                    and outcome.transport_started is True):return False
            receipt=manual_transport_receipt(origin,outcome.url,job.id,error_files[outcome.url])
            is_tls_eof = receipt['isolation']['category'] == MANUAL_TLS_EOF
            if is_tls_eof and not (canary and original['mode']=='REFRESH' and backend
                                  and backend.probe(byurl[outcome.url],receipt)=='NOT_FOUND'):
                return False
            defer_card_error(checkpoint, receipt, attempt_limit)
            if not manual_launch:
                consecutive_card_errors+=1
                if consecutive_card_errors>=rate.consecutive_error_threshold and not fetcher.network_pause.is_set():
                    fetcher.stop('SOURCE_CARD_ERROR_THRESHOLD')
            return True

        def defer_http_error(checkpoint, outcome, attempt_limit):
            if not manual_launch or outcome.error or fetcher.stop_reason:
                return False
            record = records.get(outcome.url)
            if (outcome.response is None or not record
                    or outcome.response.status_code not in TRANSIENT_CARD_HTTP_STATUSES
                    or record['retry_after_seconds'] is not None):
                return False
            read_body(record)
            receipt = {'url': outcome.url, 'state': 'QUARANTINED', 'origin': origin,
                       'http_evidence': record, 'isolation': {'before_ingest': True,
                       'category': MANUAL_HTTP_TRANSIENT, 'reason': f"HTTP_{record['http_status']}"}}
            defer_card_error(checkpoint, receipt, attempt_limit)
            return True

        def wait_for_network():
            nonlocal network_pauses,network_backoff,consecutive_card_errors
            delay=max(rate.cooldown_seconds,MANUAL_NETWORK_PAUSES[network_backoff])
            until=clock.monotonic()+delay
            if until>=deadline:
                fetcher.stop('SOURCE_NETWORK_RETRY_OUTSIDE_WINDOW')
                return False
            network_pauses+=1
            network_backoff=min(network_backoff+1,len(MANUAL_NETWORK_PAUSES)-1)
            if backend:backend.progress({'phase':'NETWORK_COOLDOWN','network_pauses':network_pauses})
            while not fetcher.aborted():
                remaining=until-clock.monotonic()
                if remaining<=0:
                    if clock.monotonic()>=deadline:
                        fetcher.stop('MAX_RUN_DURATION_EXCEEDED')
                        return False
                    fetcher.reopen_for_probe()
                    consecutive_card_errors=0
                    return True
                clock.sleep(min(remaining,1))
            return False

        budget=limit+pages+4
        def fetch(urls,request_scope='product'):
            nonlocal http_seconds
            remaining=deadline-clock.monotonic()
            if remaining<=0:
                from .host_fetch import FetchOutcome
                fetcher.stop('MAX_RUN_DURATION_EXCEEDED')
                return [FetchOutcome(url,error='NOT_DISPATCHED',transport_started=False) for url in urls]
            began=clock.monotonic()
            try:return list(fetcher.fetch(urls,limit=budget,seconds=min(remaining,3600),request_scope=request_scope))
            finally:http_seconds+=clock.monotonic()-began
        def finish_pending_matching():
            nonlocal identity,matching_seconds
            reason=stopped()
            if reason:
                fetcher.stop(str(reason));raise RuntimeError(str(reason))
            backend.progress({'phase':'MATCHING','sql_committed_this_job':len(committed)})
            began=time.perf_counter();identity=backend.matching(list(dict.fromkeys(matching_pending)));matching_seconds=time.perf_counter()-began
            if identity.get('status')!='succeeded':raise ValueError('MATCHING_NOT_SUCCEEDED')
            matching_receipts=[]
            for url,row in list(cp.state['terminal'].items()):
                r=row['receipt']
                if row['state']=='COMMITTED' and any(x in matching_pending for x in receipt_ids(r)):
                    matching_receipts.append({**r,'matching_receipt':{'job_id':job.id,'run_id':run_id,'status':'succeeded','external_id':r['external_id'],'policy_version':identity.get('policy_version')}})
            # One atomic receipt batch for one successful scoped matching run.
            # Avoid N full checkpoint rewrites for a large catalogue.
            if matching_receipts:cp.record_terminal(matching_receipts)
            matching_pending.clear()

        def robots():
            nonlocal robot,robots_exception_applied,robots_pacing,rate
            try:
                if manual and backend:backend.progress({'phase':'ROBOTS'})
                outcomes=fetch([robots_url],request_scope='robots')
                if len(outcomes)!=1 or outcomes[0].error or outcomes[0].response is None:
                    reason='SOURCE_ROBOTS_UNAVAILABLE' if manual else 'ROBOTS_NOT_PROVEN'
                    if manual and clock.monotonic()>=deadline:reason='MAX_RUN_DURATION_EXCEEDED'
                    raise ValueError(fetcher.stop_reason or reason)
                response=outcomes[0].response
                if response.status_code!=200:raise ValueError(fetcher.stop_reason or 'ROBOTS_NOT_PROVEN')
                if '<html' in response.body.decode('utf-8',errors='ignore').lower():raise ValueError('ROBOTS_NOT_TEXT')
                if code=='stanko_tech':
                    from universal_supplier.adapters.stanko_tech import robots_text
                    directives=robots_text(response.body)
                else:
                    directives=response.body.decode('utf-8')
                robot=RobotsRules(directives.splitlines(),AGENT)
                delay=robot.crawl_delay(AGENT);rr=robot.request_rate(AGENT)
                minimum=max(delay or 0,rr.seconds/rr.requests if rr else 0)
                if minimum>rate.min_request_interval_seconds:
                    robots_sha=hashlib.sha256(response.body).hexdigest()
                    if admin_pace:
                        # Keep the administrator's range. Record the site value
                        # so the run page shows that robots.txt asked for more.
                        robots_pacing={'requested_minimum_seconds':rate.min_request_interval_seconds,
                            'declared_minimum_seconds':minimum,'robots_sha256':robots_sha,
                            'admin_priority':True}
                    elif manual_pacing and minimum<=86400:
                        requested=original['rate_policy']['min_request_interval_seconds']
                        rate=fetcher.limiter.raise_minimum_interval(minimum)
                        robots_pacing={'requested_minimum_seconds':requested,
                            'declared_minimum_seconds':minimum,'robots_sha256':robots_sha}
                    else:
                        exception=signed_robots_exception(code,robots_sha,minimum)
                        if exception is None or exception['applied_min_request_interval_seconds']>rate.min_request_interval_seconds:
                            raise PermissionError('ROBOTS_REQUIRES_SLOWER_PROFILE')
                        robots_exception_applied={k:exception[k] for k in ('format','source','robots_sha256',
                            'declared_minimum_seconds','applied_min_request_interval_seconds')}
                if manual and backend:
                    progress={'phase':'PRODUCTS' if original['mode']=='REFRESH' else 'DISCOVERY'}
                    if robots_pacing is not None:progress['robots_pacing']=robots_pacing
                    if source_pacing is not None:progress['source_pacing']=source_pacing
                    backend.progress(progress)
            except (ValueError,PermissionError) as error:
                from .source_failure import ROBOTS_LOCAL
                if str(error) in ROBOTS_LOCAL and automation_execution.ACTIVE is not None:
                    automation_execution.ACTIVE.pause_source(code,str(error))
                    fetcher.stop(str(error))
                raise
        def extra_robots_rules():
            """robots.txt of the other trusted domains: once, at the shared pace.

            A domain that does not answer, asks for a slower pace or has a busy
            lock is not used in this run. It never stops the main domain.
            """
            for name in access['domains']['trusted'][1:] if access else ():
                key=host_key('https://'+name)
                if key not in LEASED_EXTRA.get():
                    unavailable_hosts[name]='HOST_LOCK_BUSY';continue
                if fetcher.aborted() or clock.monotonic()>=deadline:return
                address='https://'+name+'/robots.txt'
                side=BoundedHostFetcher(name,rate,client_factory or UrllibPublicHttpClient,
                    validator=lambda u,only=address:u if u==only else reject_side_url(),robots_allowed=lambda u:True,
                    robots_delay_seconds=0,lease_acquired=True,clock=clock,stop_requested=stopped,source=code,
                    approval={**(settings.get('host_policy_approval') or {}),'host':key},robots_url=address,
                    manual_product_attempts=manual,manual_robots_attempts=1)
                side.limiter=fetcher.limiter;side.metrics=fetcher.metrics
                answer=next(iter(side.fetch([address],limit=1,seconds=max(.001,min(deadline-clock.monotonic(),3600)),
                                            request_scope='robots')),None)
                if answer is None or answer.error or answer.response is None or answer.response.status_code!=200:
                    unavailable_hosts[name]='ROBOTS_NOT_PROVEN';continue
                try:text=answer.response.body.decode('utf-8')
                except UnicodeError:text='<html'
                if '<html' in text.lower():
                    unavailable_hosts[name]='ROBOTS_NOT_TEXT';continue
                rules=RobotsRules(text.splitlines(),AGENT);every=rules.request_rate(AGENT)
                pause=max(rules.crawl_delay(AGENT) or 0,every.seconds/every.requests if every else 0)
                if pause>fetcher.limiter.policy.min_request_interval_seconds:
                    unavailable_hosts[name]='ROBOTS_REQUIRES_SLOWER_PROFILE';continue
                extra_robots[key]=rules
        entries=list(original['entries'])
        # DISCOVERY has its own durable node frontier. A node with lost response
        # receipt is uncertain; it never silently re-enters the HTTP queue.
        if original['mode']=='DISCOVERY':
            if mode!='RESUME':discovery.add_urls(original['seeds'])
            if discovery.state['inflight']:raise ValueError('UNCERTAIN_DISCOVERY_REQUIRES_RECONCILIATION')
            discovered=lambda:{p['url']:p for r in discovery.state['discovery_receipts'].values() for p in r.get('products',[])}
            excluded_urls=set()
            if new_discovery:
                excluded_urls.update(public_transport_url(url) for url in original['discovery_known_urls'])
                excluded_urls.update(public_transport_url(url) for url in discovered())
            if discovery.state['frontier'] and len(discovered())<limit:
                robots();nodes=0
                while discovery.state['frontier'] and nodes<pages and len(discovered())<limit and not fetcher.aborted():
                    if clock.monotonic()>=deadline:fetcher.stop('MAX_RUN_DURATION_EXCEEDED');break
                    if fetcher.network_pause.is_set() and not wait_for_network():break
                    node=discovery.claim_batch(1)[0];outcomes=fetch([node],request_scope='discovery')
                    if manual and outcomes and outcomes[0].transport_started is False:
                        discovery.return_not_requested({'url':node,'state':'NOT_REQUESTED','transport_started':False,
                            'origin':{'source':code,'job_id':owner,'manifest_sha256':sha},'reason':outcomes[0].error})
                        if fetcher.network_pause.is_set():continue
                        fetcher.stop(fetcher.stop_reason or 'SOURCE_REQUEST_NOT_DISPATCHED')
                        break
                    nodes+=1
                    if outcomes and defer_transport_error(discovery,outcomes[0],rate.max_attempts):continue
                    if outcomes and defer_http_error(discovery, outcomes[0], rate.max_attempts):continue
                    if not outcomes or outcomes[0].error or outcomes[0].response.status_code!=200:
                        refused=((outcomes[0].error_diagnostics or {}).get('original_exception') or {}).get('message') if outcomes else None
                        raise ValueError(fetcher.stop_reason or (refused if refused in source_access.REFUSALS else 'DISCOVERY_HTTP_FAILED'))
                    network_backoff=0
                    rec=records[node];body=read_body(rec)
                    pagination_skipped=False
                    if code==cnc1_metalcraft.CODE:
                        children,products,pagination_skipped=cnc1_metalcraft.decode_catalog(node,body)
                    else:
                        children,products=decode_node(code,node,body)
                    if new_discovery:
                        candidates=[]
                        for candidate in products:
                            wire=public_transport_url(candidate['url'])
                            if wire not in excluded_urls:
                                excluded_urls.add(wire)
                                candidates.append(candidate)
                        products=candidates
                    # Source parser validates every detail candidate before SQL.
                    discovery.complete_discovery_node(node,children,evidence_sha256=rec['evidence_sha256'],
                                                      products=products,pagination_skipped=pagination_skipped)
                    consecutive_card_errors=0
                    found=len({p['url'] for r in discovery.state['discovery_receipts'].values() for p in r.get('products',[])})
                    if backend:backend.progress({'collection_mode':mode,'phase':'DISCOVERY','found':found,'processed':0,'remaining':found,'discovery_visited':len(discovery.state['visited']),'discovery_remaining':len(discovery.state['frontier']),'request_metrics':fetcher.metrics.as_metadata()})
            if discovery.state['frontier'] and len(discovered())<limit:
                termination=fetcher.stop_reason or 'DISCOVERY_PAGE_BUDGET'
            else:
                if not discovery.state['frontier']:discovery.finish_discovery()
                candidates={p['url']:p for r in discovery.state['discovery_receipts'].values() for p in r.get('products',[])}
                entries=[candidates[u] for u in sorted(candidates)[:limit]]
                skipped_sections=discovery.skipped_pagination_sections
                # Older transport-only manifests retain their original fields on
                # resume. New HTTP deferrals prove the traversal was incomplete.
                incomplete_http = any(item['receipt'].get('isolation', {}).get('category') == MANUAL_HTTP_TRANSIENT
                                      for item in discovery.state['terminal'].values())
                manifest={'format':'source-discovered-manifest/v1','supplier_code':code,'input_sha256':sha,
                          'entries':entries,'traversal_finished':not (discovery.state['frontier'] or skipped_sections or incomplete_http),
                          'external_catalog_completeness':'NOT_PROVEN'}
                if skipped_sections:manifest['skipped_pagination_sections']=skipped_sections
                frozen_json(folder/'manifest.json',manifest)
                if new_discovery:
                    frozen_urls={entry['url'] for entry in entries}
                    page_starts={page_key(url):url for url in frozen_urls}
                    wire_scope={public_transport_url(url):url for url in frozen_urls}
                    dispatch_budget.select_discovered_products(frozen_urls)
                    discovery_products_selected=True
        elif mode!='RESUME':
            frozen_json(folder/'manifest.json',{'format':'source-refresh-manifest/v1','supplier_code':code,'input_sha256':sha,'entries':entries})
        # Persist the entire frontier once. Large manifests are consumed in
        # bounded batches; unselected URLs remain provably NOT_REQUESTED.
        if entries and not termination:
            cp.add_urls([e['url'] for e in entries]);byurl={e['url']:e for e in entries}
            legacy = manual_resume or {}
            receipt = legacy.get('legacy_redirect') or legacy.get('legacy_stop') or legacy.get('legacy_timeout')
            if receipt:
                if not quarantine_evidence_present(receipt,{'url':receipt['url']}):
                    raise ValueError('MANUAL_ISOLATION_PROOF_REQUIRED')
                category = receipt['isolation']['category']
                if category not in MANUAL_TRANSPORT_ERRORS and backend.probe(byurl[receipt['url']],receipt)!='NOT_FOUND':
                    raise ValueError('MANUAL_ISOLATION_SQL_ABSENCE_NOT_PROVEN')
                cp.record_terminal([receipt])
            recovered = legacy.get('recovered_receipt')
            if recovered:
                url = recovered['url']
                previous = cp.state['terminal'][url]
                if recovered.get('wire_evidence'):
                    if (previous['state']!='UNCERTAIN' or recovered['state']!='NOT_REQUESTED'
                            or backend.probe(byurl[url],recovered)!='NOT_FOUND'):
                        raise ValueError('MANUAL_WIRE_REFUSAL_NOT_PROVEN')
                    cp.restore_wire_refusal(recovered)
                else:
                    from .manual_saved_recovery import optimum_archive_receipt
                    filename = recovered['saved_response']['file']
                    if (previous['state']!='FAILED' or not re.fullmatch(r'[a-f0-9]{64}\.json',filename)
                            or digest(optimum_archive_receipt(previous['receipt'],folder/'responses'/filename))!=digest(recovered)
                            or backend.probe(byurl[url],recovered) not in ('NOT_FOUND','COMMITTED')):
                        raise ValueError('MANUAL_SAVED_CAPTURE_NOT_PROVEN')
                    cp.record_terminal([recovered])
            if scope_policy_active and original['mode']=='DISCOVERY':
                from .source_recovery import scope_policy_exclusions
                for entry,receipt in scope_policy_exclusions(backend.repo.connection,approved,code,entries,owner,sha):
                    if entry['url'] not in cp.state['frontier']:continue
                    if backend.probe(entry,receipt)!='NOT_FOUND':raise ValueError('RECOVERY_SCOPE_SQL_NOT_PROVEN')
                    cp.quarantine_unrequested(receipt);isolated.append(receipt)
            def reconcile():
                receipts=[]
                approved_receipts={}
                if recovery_proof and recovery_proof['kind'] in ('post-stop','continuation'):
                    from .source_recovery import post_stop_receipts
                    approved_receipts=post_stop_receipts(code,owner,sha,cp.state)
                for e in entries:
                    url=e['url']
                    if url in cp.state['terminal']:
                        receipt=approved_receipts.get(url,cp.state['terminal'][url]['receipt'])
                        if receipt['state']=='HTTP_CAPTURED_NOT_COMMITTED' and not receipt.get('external_id') and e.get('source_external_id'):
                            receipt={**receipt,'external_id':e['source_external_id']}
                        receipts.append(receipt)
                    elif url in cp.state['frontier']:receipts.append({'url':url,'state':'NOT_REQUESTED','origin':{'source':code,'job_id':owner,'manifest_sha256':sha}})
                def probe(e,r):
                    if r and r['state']=='NOT_REQUESTED' and not r.get('wire_evidence'):return 'NOT_FOUND'
                    return backend.probe(e,r) if backend else 'UNKNOWN'
                classified=classify(entries,receipts,probe,source=code,parent_job_id=owner,manifest_sha256=sha)
                from . import automation_execution
                return classified,pending_manifest({'supplier_code':code,'entries':entries},classified,parent_job_id=owner,
                    parent_manifest_sha256=sha,
                    reauthorized_uncertain=automation_execution.reauthorized_uncertain(code,owner,sha))
            if mode=='RESUME':
                classified,plan=reconcile()
                if not plan['automatic_resume_allowed']:raise ValueError('UNCERTAIN_OR_FAILED_RESUME_REQUIRES_OPERATOR')
                if retry_network is not None:
                    if plan['offline_pending']:raise ValueError('MANUAL_NETWORK_RETRY_SCOPE_CHANGED')
                    cp.retry_network(retry_network)
                from . import automation_execution as _automation
                reauth=_automation.reauthorized_uncertain(code,owner,sha)
                if reauth:
                    uncertain_now=[u for u in sorted(reauth) if cp.state['terminal'].get(u,{}).get('state')=='UNCERTAIN']
                    if uncertain_now:cp.reauthorize_uncertain(uncertain_now)
                from .source_recovery import matching_only_receipts
                reused_matching=matching_only_receipts(approved,code,cp.state) if approved else {}
                reconciled_receipts=[]
                for r in classified:
                    if r['state']=='QUARANTINED' and cp.state['terminal'][r['entry']['url']]['state']!='QUARANTINED':
                        reconciled_receipts.append(r['receipt'])
                    if r['state']=='COMMITTED':
                        if r['receipt']['external_id'] in reused_matching:
                            r['receipt']={**r['receipt'],'matching_receipt':reused_matching[r['receipt']['external_id']]}
                        reconciled_receipts.append({**r['receipt'],'state':'COMMITTED','sql_verified':True})
                        if not r['receipt'].get('matching_receipt') and not (recovery_proof and recovery_proof['kind']=='matching-only'):matching_pending.extend(receipt_ids(r['receipt']))
                # Classification already verified every receipt; persist one
                # atomic checkpoint rather than rewriting the entire catalogue N times.
                if reconciled_receipts:cp.record_terminal(reconciled_receipts)
                offline=[r for r in classified if r['state']=='HTTP_CAPTURED_NOT_COMMITTED']
            else:offline=[]
            seen={}
            # USS family pages (several own articles at one URL) are written only
            # by ordinary manual/scheduled runs, never by signed batch/canary flows.
            family_allowed=(code=='uss_stanko' and not job.settings_snapshot.get('source_batch')
                            and not (backend and (getattr(backend,'commercial_only',False)
                                                  or getattr(backend,'release_canary',False))))
            def process(entry,record=None,receipt=None):
                nonlocal sql_seconds,parse_seconds,counts_known
                url=entry['url'];cap=capture_from_record(record) if record else restore_capture(receipt['original_capture_metadata'])
                began=time.perf_counter()
                body=Path(cap.evidence_ref).read_bytes()
                if hashlib.sha256(body).hexdigest()!=cap.evidence_sha256:raise ValueError('ARCHIVE_HASH_CHANGED')
                # A redirect to another page continues the same request, but the new
                # page must prove that it is the same product before anything is saved.
                moved=access is not None and bool(cap.redirects) and page_key(cap.final_url)!=page_key(url)
                if moved and source_access.address_bound_identity(entry.get('source_external_id')):
                    raise CardExtractionError(source_access.IDENTITY_NOT_STABLE,'identity')
                try:product=parse_existing(code,body.decode('utf-8'),cap.final_url)
                except (ValueError,UnicodeError) as error:
                    if not moved:return process_rejected(entry,cap,receipt,began,body,error)
                    raise CardExtractionError(source_access.NOT_PRODUCT,'parse') from error
                if moved:
                    shown=urlsplit(getattr(product,'canonical_url',None) or cap.final_url).path.rstrip('/')
                    if shown!=urlsplit(cap.final_url).path.rstrip('/'):
                        raise CardExtractionError(source_access.ADDRESS_CONFLICT,'identity')
                return save(entry,product,cap,receipt,began,moved)
            def process_rejected(entry,cap,receipt,began,body,error):
                try:raise error
                except IntervespCategoryPage as error:
                    raise CardExtractionError(str(error),'page_role') from error
                except (ValueError,UnicodeError) as error:
                    family=(parse_family(code,body.decode('utf-8'),cap.final_url,str(error))
                            if family_allowed and not isinstance(error,UnicodeError) else ())
                    if family:
                        return process_family(entry,family,cap,receipt,began)
                    if str(error).startswith('NON_PRODUCT_CATEGORY_PAGE:'):
                        # The adapter proved a section or multi-product page: skip
                        # the address without counting it as a broken card.
                        raise CardExtractionError(str(error),'page_role') from error
                    if any(marker in str(error).upper() for marker in ('CROSS_HOST','NAMESPACE','OUTSIDE_SCOPE','CHECKPOINT','CAPTURE','APPROVAL')):raise
                    raise CardExtractionError(str(error),'identity' if 'disagree' in str(error).lower() or 'model' in str(error).lower() else 'parse') from error
            def save(entry,product,cap,receipt,began,moved):
                nonlocal sql_seconds,parse_seconds,counts_known
                url=entry['url']
                if code in ('kami',*NATIVE_SOURCES):product=replace(product,requested_url=cap.requested_url,final_url=cap.final_url,redirect_urls=cap.redirects)
                from .source_jobs import frozen_identity
                product=frozen_identity(code,product,entry)
                external=product.external_id if code in ('kami',*NATIVE_SOURCES) else product.supplier_external_id or product.site_internal_id
                if not external or not product.name:raise CardExtractionError('SOURCE_IDENTITY_UNRESOLVED','identity')
                if cap.redirects:shown_ids[url]=external
                if moved and source_access.address_bound_identity(external):
                    raise CardExtractionError(source_access.IDENTITY_NOT_STABLE,'identity')
                if entry.get('source_external_id') and external!=entry['source_external_id']:raise CardExtractionError('SOURCE_EXTERNAL_ID_CHANGED','identity')
                if receipt and receipt.get('external_id') and receipt['external_id']!=external:raise CardExtractionError('RESUME_PARSER_ID_CHANGED','identity')
                if external in seen and seen[external]!=url:
                    if moved:raise CardExtractionError('SOURCE_ID_REUSED_BY_ANOTHER_URL','identity')
                    raise ValueError('SOURCE_ID_REUSED_BY_ANOTHER_URL')
                seen[external]=url
                try:card=product if code in ('kami',*NATIVE_SOURCES) else product_card_from_snapshot(product,cap)
                except ValueError as error:raise CardExtractionError(str(error)) from error
                validate_url(code,card.canonical_url)
                if card.supplier_code!=code:raise ValueError('SOURCE_NAMESPACE_CHANGED')
                if access:quality_fields[url]=[page_fields(card)]
                parse_seconds+=time.perf_counter()-began
                captured=receipt_for(url,'HTTP_CAPTURED_NOT_COMMITTED',cap,code,owner,sha,external)
                cp.record_terminal([captured])
                if backend:
                    reason=stopped()
                    if reason:
                        fetcher.stop(str(reason));raise RuntimeError(str(reason))
                    began=time.perf_counter();known_before=counts_known;counts_known=False
                    try:written=backend.persist(product,cap)
                    except SourceAddressRejected as error:
                        # Another card owns the address, or the old address is not proven.
                        counts_known=known_before
                        raise CardExtractionError(str(error),'identity') from error
                    except SourceUpdateRejected as error:
                        counts_known=known_before
                        raise CardExtractionError(str(error),'matching',error.proof) from error
                    finally:sql_seconds+=time.perf_counter()-began
                    count=(written or {}).get('ingest_counts')
                    if count is not None:
                        count=count if isinstance(count,dict) else vars(count)
                        for k in count_names:sql_counts[k]+=count.get(k,0)
                        counts_known=known_before
                    if backend.probe(entry,captured)!='COMMITTED':
                        counts_known=False;raise ValueError('SQL_COMMIT_NOT_PROVEN')
                    cp.record_terminal([{**captured,'state':'COMMITTED','sql_verified':True}]);committed.append(external)
                    matching_pending.append(external)
                rows.append({'url':url,'external_id':external,'status':'COMMITTED' if backend else 'HTTP_CAPTURED_NOT_COMMITTED','observed_at':cap.observed_at.isoformat()})
            def process_family(entry,members,cap,receipt,began):
                """One USS page, several own articles: one receipt, one SQL transaction."""
                nonlocal sql_seconds,parse_seconds,counts_known
                from universal_supplier.adapters.uss_family import family_id
                url=entry['url'];page=family_id(cap.final_url)
                ids=sorted(p.site_internal_id for p in members)
                if access is not None and cap.redirects and page_key(cap.final_url)!=page_key(url):
                    # The page address is a part of every family ID.
                    raise CardExtractionError(source_access.IDENTITY_NOT_STABLE,'identity')
                if not page or len(set(ids))!=len(ids) or any(not p.name for p in members):
                    raise CardExtractionError('SOURCE_IDENTITY_UNRESOLVED','identity')
                # A REFRESH entry names one saved member. A former single card at
                # this URL (ID == page) cannot silently become a family.
                if entry.get('source_external_id') and entry['source_external_id'] not in ids:
                    raise CardExtractionError('SOURCE_EXTERNAL_ID_CHANGED','identity')
                if receipt and (receipt.get('external_id') not in (None,page)
                                or receipt.get('family_external_ids') not in (None,ids)):
                    raise CardExtractionError('RESUME_PARSER_ID_CHANGED','identity')
                for external in ids:
                    if external in seen and seen[external]!=url:raise ValueError('SOURCE_ID_REUSED_BY_ANOTHER_URL')
                for external in ids:seen[external]=url
                for product in members:
                    try:card=product_card_from_snapshot(product,cap)
                    except ValueError as error:raise CardExtractionError(str(error)) from error
                    validate_url(code,card.canonical_url)
                    if card.supplier_code!=code:raise ValueError('SOURCE_NAMESPACE_CHANGED')
                    if access:quality_fields.setdefault(url,[]).append(page_fields(card))
                parse_seconds+=time.perf_counter()-began
                captured={**receipt_for(url,'HTTP_CAPTURED_NOT_COMMITTED',cap,code,owner,sha,page),'family_external_ids':ids}
                cp.record_terminal([captured])
                if backend:
                    reason=stopped()
                    if reason:
                        fetcher.stop(str(reason));raise RuntimeError(str(reason))
                    began=time.perf_counter();known_before=counts_known;counts_known=False
                    try:written=backend.persist_family(members,cap)
                    except SourceUpdateRejected as error:
                        counts_known=known_before
                        raise CardExtractionError(str(error),'matching',error.proof) from error
                    finally:sql_seconds+=time.perf_counter()-began
                    count=(written or {}).get('ingest_counts')
                    if count is not None:
                        for k in count_names:sql_counts[k]+=count.get(k,0)
                        counts_known=known_before
                    if backend.probe(entry,captured)!='COMMITTED':
                        counts_known=False;raise ValueError('SQL_COMMIT_NOT_PROVEN')
                    cp.record_terminal([{**captured,'state':'COMMITTED','sql_verified':True}])
                    committed.extend(ids);matching_pending.extend(ids)
                for external in ids:
                    rows.append({'url':url,'external_id':external,'status':'COMMITTED' if backend else 'HTTP_CAPTURED_NOT_COMMITTED',
                                 'observed_at':cap.observed_at.isoformat(),'family_external_id':page})
            def isolate(entry,error,record=None,receipt=None,category=None):
                nonlocal consecutive_card_errors
                if category=='http':
                    read_body(record)
                    value={'url':entry['url'],'state':'QUARANTINED','http_evidence':record,
                        'origin':{'source':code,'job_id':owner,'manifest_sha256':sha}}
                else:
                    cap=capture_from_record(record) if record else restore_capture(receipt['original_capture_metadata'])
                    external=None if error.category=='page_role' else entry.get('source_external_id')
                    value=receipt_for(entry['url'],'QUARANTINED',cap,code,owner,sha,external)
                value['isolation']={'format':'source-url-isolation/v1','before_ingest':True,
                    'category':category or error.category,'reason':str(error)}
                if error.proof is not None:value['isolation']['rejection_proof']=error.proof
                cp.record_terminal([value]);isolated.append(value)
                quarantine_reason = technical_code(str(error)) or type(error).__name__
                quarantine_counts[f"{value['isolation']['category']}:{quarantine_reason}"] += 1
                LOGGER.debug('source_card_quarantined source=%s job=%s category=%s reason=%s',
                             code, job.id, value['isolation']['category'], quarantine_reason)
                missing_card=manual and category=='http' and record['http_status'] in (404,410)
                semantic_card_issue = value['isolation']['category'] in ('identity','matching','page_role')
                if manual_launch and (missing_card or semantic_card_issue or category is None):
                    # A proven, isolated card failure cannot stop the manual queue.
                    consecutive_card_errors = 0
                    return
                consecutive_card_errors=0 if missing_card or semantic_card_issue else consecutive_card_errors+1
                if consecutive_card_errors>=rate.consecutive_error_threshold or (
                        not manual_launch and mass_identity_failure(cp.state['terminal'], gate_size)):
                    fetcher.stop('SOURCE_CARD_ERROR_THRESHOLD')
            for item in offline:
                if stopped():termination=str(stopped());break
                try:
                    process(item['entry'],receipt=item['receipt']);consecutive_card_errors=0
                except CardExtractionError as error:isolate(item['entry'],error,receipt=item['receipt'])
                if fetcher.aborted():break
            if matching_pending and ((approved and approved.get('continuation',{}).get('autonomous')) or job.settings_snapshot.get('automation')) and not termination and not fetcher.stop_reason:
                finish_pending_matching()
            if cp.state['frontier'] and not termination:
                if robot is None:robots()
                extra_robots_rules()
                fetched_count=0
                # A proven transport failure goes to the end of the same
                # queue. Both the original identities and attempt limits hold.
                dispatch_limit=limit*product_attempts if manual else limit
                if retry_network is not None:dispatch_limit=len(retry_network)
                while cp.state['frontier'] and fetched_count<dispatch_limit and not fetcher.aborted():
                    if clock.monotonic()>=deadline:fetcher.stop('MAX_RUN_DURATION_EXCEEDED');break
                    if fetcher.network_pause.is_set() and not wait_for_network():break
                    # Do not schedule card N+1 until the first N exact SQL
                    # receipts have passed. The SAME immutable job then continues.
                    gate_target=min(gate_size,len(entries))
                    verified=sum(x['state']=='COMMITTED' for x in cp.state['terminal'].values())
                    gate_passed=verified>=gate_target
                    # Quarantine is not SQL proof. Keep narrow dispatch until
                    # enough eligible cards have actual COMMITTED readbacks.
                    batch=min(rate.max_concurrency,dispatch_limit-fetched_count,1000)
                    if fetcher.network_probe or retry_network is not None:batch=1
                    elif not gate_passed:batch=min(batch,max(1,gate_target-verified))
                    urls=cp.claim_batch(batch)
                    if retry_network is not None:retry_target=urls[0]
                    outcomes=fetch(urls)
                    # A paused executor can return claimed addresses without
                    # starting a GET. Those claims do not consume HTTP budget.
                    fetched_count+=sum(o.transport_started is not False for o in outcomes) if manual else len(urls)
                    for outcome in outcomes:
                        if defer_transport_error(cp,outcome,product_attempts):continue
                        if defer_http_error(cp, outcome, product_attempts):continue
                        if (manual or access) and (outcome.error_diagnostics or {}).get('wire_outcome')=='REDIRECT_NOT_FOLLOWED':
                            receipt=manual_redirect_receipt(origin,outcome.url,job.id,error_files[outcome.url])
                            cp.record_terminal([receipt])
                            consecutive_card_errors=0
                            untrusted_streak=(untrusted_streak+1
                                if receipt['isolation']['reason']==source_access.UNTRUSTED else 0)
                            if untrusted_streak>=rate.consecutive_error_threshold:
                                # The whole site sends us to an unknown domain. More
                                # requests cannot help; the operator must check it.
                                fetcher.stop('SOURCE_DOMAIN_MOVED')
                            continue
                        untrusted_streak=0
                        if (manual and canary and original['mode']=='REFRESH' and backend is not None
                                and outcome.error==STOPPED_REQUEST and outcome.transport_started is True
                                and fetcher.stop_reason=='OPERATOR_STOP'):
                            receipt = manual_stop_receipt(origin, outcome.url, job.id, error_files[outcome.url])
                            if backend.probe(byurl[outcome.url], receipt) == 'NOT_FOUND':
                                cp.record_terminal([receipt])
                                continue
                        if outcome.scope_refusal or outcome.dispatch_refusal or outcome.timeout_refusal:
                            if (not scope_policy_active or original['mode']!='REFRESH' or backend is None or
                                    outcome.response is not None or outcome.transport_started is not True):
                                raise ValueError('RECOVERY_SCOPE_POLICY_NOT_APPROVED')
                            receipt={'url':outcome.url,'state':'UNCERTAIN',
                                'origin':{'source':code,'job_id':owner,'manifest_sha256':sha},'reason':outcome.error}
                            cp.record_terminal([receipt])
                            from .source_recovery import record_scope_policy_case
                            proposed=record_scope_policy_case(backend.repo.connection,approved,job,run_id,owner,sha,
                                byurl[outcome.url],cp.state['terminal'][outcome.url],outcome.scope_refusal or outcome.dispatch_refusal or outcome.timeout_refusal)
                            if backend.probe(byurl[outcome.url],proposed)!='NOT_FOUND':raise ValueError('RECOVERY_SCOPE_SQL_NOT_PROVEN')
                            cp.record_terminal([proposed]);isolated.append(proposed);continue
                        if outcome.error or outcome.response is None or outcome.response.status_code!=200:
                            if outcome.response is None and outcome.transport_started is False:
                                cp.return_not_requested({'url':outcome.url,'state':'NOT_REQUESTED','transport_started':False,'origin':{'source':code,'job_id':owner,'manifest_sha256':sha},'reason':outcome.error})
                                if not fetcher.network_pause.is_set():
                                    fetcher.stop(fetcher.stop_reason or 'SOURCE_REQUEST_NOT_DISPATCHED')
                                continue
                            receipt={'url':outcome.url,'state':'FAILED' if outcome.response else 'UNCERTAIN','origin':{'source':code,'job_id':owner,'manifest_sha256':sha},'reason':outcome.error or 'HTTP_'+str(outcome.response.status_code)}
                            if outcome.response is not None and not outcome.error and not fetcher.stop_reason and outcome.url in records:
                                isolate(byurl[outcome.url],CardExtractionError('HTTP_'+str(outcome.response.status_code)),record=records[outcome.url],category='http')
                            else:
                                cp.record_terminal([receipt]);errors.append(receipt);fetcher.stop(fetcher.stop_reason or 'SOURCE_CARD_HTTP_FAILED')
                            continue
                        # All successful responses are already durably captured.
                        if fetcher.stop_reason:continue
                        network_backoff=0
                        try:
                            process(byurl[outcome.url],records[outcome.url]);consecutive_card_errors=0
                        except CardExtractionError as error:isolate(byurl[outcome.url],error,record=records[outcome.url])
                    gate_passed=sum(x['state']=='COMMITTED' for x in cp.state['terminal'].values())>=gate_target
                    if backend:backend.progress({'collection_mode':mode,'phase':'PRODUCTS','safety_gate_passed':gate_passed,'approved_total_cap':limit,'found':len(entries),'processed':sum(x['state']!='NOT_REQUESTED' for x in cp.state['terminal'].values()),'parsed_this_job':len(rows),'remaining':len(cp.state['frontier']),'sql_committed_this_job':len(committed),'sql_committed':sum(x['state']=='COMMITTED' for x in cp.state['terminal'].values()),'deferred':deferred_count(cp)+deferred_count(discovery),'request_metrics':fetcher.metrics.as_metadata(),'http_seconds':http_seconds,'http_cards_per_minute':None if http_seconds<=0 else 60*sum(u in byurl for u in records)/http_seconds})
                termination=termination or fetcher.stop_reason or ('PRODUCT_BATCH_BUDGET' if cp.state['frontier'] else None)
            classified,plan=reconcile()
            if not plan['automatic_resume_allowed']:raise ValueError('UNCERTAIN_OR_FAILED_RESUME_REQUIRES_OPERATOR')
            resume_safe=plan['automatic_resume_allowed'] and bool(cp.state['frontier'] or plan['offline_pending'])
        else:
            plan={'uncertain':[],'failed_requires_decision':[]}
            discovery_pause=manual and termination in ('MAX_RUN_DURATION_EXCEEDED','SOURCE_NETWORK_RETRY_OUTSIDE_WINDOW')
            resume_safe=bool((termination=='DISCOVERY_PAGE_BUDGET' or discovery_pause)
                             and discovery.state['frontier'] and not discovery.state['inflight'])
        if matching_pending and not (termination and termination.startswith(('SOURCE_BLOCKED','OPERATOR','SQL_','UNCERTAIN','HOST_LEASE','AUTONOMOUS','AUTOMATION','COMMERCIAL_REFRESH_'))):
            finish_pending_matching()
    except Exception as e:
        termination=(fetcher.stop_reason if fetcher else None) or str(e) or type(e).__name__
        errors.append({'type':type(e).__name__,'reason':str(e)})
        resume_safe=False
        prior_plan=locals().get('plan') or {}
        plan={**prior_plan,'uncertain':sorted(set(cp.state['inflight'])|set(prior_plan.get('uncertain',[]))),
            'failed_requires_decision':prior_plan.get('failed_requires_decision',[])}
    finally:
        # Result always describes actual commits and checkpoints, even if SQL
        # raised after committing but before a local terminal receipt was saved.
        metrics=fetcher.metrics.as_metadata() if fetcher else {}
        skipped_sections=discovery.skipped_pagination_sections
        if original['mode']=='DISCOVERY':
            candidates={p['url']:p for r in discovery.state['discovery_receipts'].values() for p in r.get('products',[])}
            entries=[candidates[u] for u in sorted(candidates)[:limit]]
        product_urls={e['url'] for e in locals().get('entries',[])}
        remaining=len(cp.state['frontier'])+len(cp.state['inflight'])
        if original['mode']=='DISCOVERY' and not discovery.state['discovery_finished'] and termination:remaining=len(entries)
        manifest_path=folder/'manifest.json'
        if not manifest_path.is_file():
            manifest_path=folder/('manifest-partial-r'+str(discovery.state['revision'])+'.json')
            frozen_json(manifest_path,{'format':'source-discovered-manifest/v1','supplier_code':code,'input_sha256':sha,'entries':locals().get('entries',[]),'traversal_finished':False,'external_catalog_completeness':'NOT_PROVEN'})
        deferred_urls=[url for checkpoint in (cp,discovery) for url,item in checkpoint.state['terminal'].items()
                       if item['receipt'].get('isolation',{}).get('category') in RETRYABLE_CARD_ERRORS]
        deferred=len(deferred_urls)
        quarantined=[x['receipt'] for x in cp.state['terminal'].values() if x['state']=='QUARANTINED']
        # A proven non-card address (section, overview) is a final answer, not a problem.
        card_problems=[x for x in quarantined if x.get('isolation',{}).get('category')!='page_role']
        result={'status':'partial' if termination or errors or remaining or deferred or skipped_sections or (manual and card_problems) else 'succeeded','supplier_code':code,'collection_mode':mode,
            'crawl_run_id':run_id,'owner_job_id':owner,'input_sha256':sha,'checkpoint':str(cp.path),
            'manifest':str(manifest_path),'manifest_sha256':hashlib.sha256(manifest_path.read_bytes()).hexdigest(),'found':len(locals().get('entries',[])),
            'processed':sum(x['state']!='NOT_REQUESTED' for x in cp.state['terminal'].values()),'remaining':remaining,'discovery_visited':len(discovery.state['visited']),
            'discovery_remaining':len(discovery.state['frontier'])+len(discovery.state['inflight']),
            'discovered_urls_total':len(candidates) if original['mode']=='DISCOVERY' else len(entries),'selected_urls':len(entries),
            'discovery_complete':bool(original['mode']=='DISCOVERY' and discovery.state['discovery_finished']
                                      and not discovery.state['frontier'] and not deferred_count(discovery)
                                      and not skipped_sections),
            'external_catalog_completeness':'NOT_PROVEN','deactivation_allowed':False,
            'sql_committed':sum(x['state']=='COMMITTED' for x in cp.state['terminal'].values()),
            'deferred':deferred,'deferred_urls':deferred_urls,'network_pauses':network_pauses,
            'deferred_cards':deferred_count(cp),'discovery_deferred':deferred_count(discovery),
            'network_retry_count':len(retry_network) if retry_network is not None else None,
            'sql_committed_this_job':len(committed),'rows':rows,'errors':len(errors)+len(card_problems),'non_card_pages':len(quarantined)-len(card_problems),'error_details':errors,
            'quarantined':quarantined,
            'collection_complete':not termination and not errors and not remaining and not deferred and not skipped_sections
                                  and not any(x['state']!='COMMITTED' for x in cp.state['terminal'].values()),
            'sql_counts':sql_counts if counts_known else None,
            'parsed_this_job':len(rows),
            'request_metrics':metrics,'http_seconds':http_seconds,'http_cards_per_minute':None if http_seconds<=0 else 60*len(set(records)&product_urls)/http_seconds,
            'stage_timings':{'parsing_seconds_sum':parse_seconds,'sql_seconds':sql_seconds,'matching_seconds':matching_seconds},
            'effective_rate_policy':rate.snapshot(),'approved_total_cap':limit,'safety_gate_size':gate_size,'safety_gate_passed':sum(x['state']=='COMMITTED' for x in cp.state['terminal'].values())>=min(gate_size,len(entries)) if entries else False,'termination_reason':termination,'resume_available':locals().get('resume_safe',False),
            'resume_uncertain':locals().get('plan',{}).get('uncertain',[]),'matching_applied':identity.get('matching_applied',False),
            'robots_policy_exception_applied':robots_exception_applied,
            'identity_post_processing':identity}
        if skipped_sections:result['skipped_pagination_sections']=skipped_sections
        result['transport_errors']=[o.error_diagnostics for o in fetcher.outcomes if o.error_diagnostics] if fetcher else []
        result['request_issues'] = request_issues
        if access:
            from .redirect_report import build
            hops=fetcher.redirect_hops if fetcher else 0
            result['redirects']={'policy':access['redirects'],'access_sha256':access['sha256'],
                **build(cp.state['terminal'],entries,saved_ids=shown_ids)}
            result['redirect_hops']=hops
            result['http_requests_total']=(metrics.get('requests_total') or 0)+hops
            result['domain']={k:access['domains'][k] for k in ('active','active_reason','failed_host','preferred','official','trusted')}
            result['domain'].update(unavailable=unavailable_hosts,
                failure=domain_failure_of(fetcher,termination,rate.consecutive_error_threshold))
        result['request_issues_total'] = sum(issue_counts.values())
        # One line per run. Codes and counters only: no URLs, messages or paths.
        LOGGER.log(logging.WARNING if termination or errors else logging.INFO,
                   'source_collection_finished source=%s mode=%s job=%s run=%s status=%s reason=%s '
                   'requests=%s processed=%s committed=%s remaining=%s quarantined=%s deferred=%s '
                   'request_issues=%s card_issues=%s',
                   code, mode, job.id, run_id, result['status'],
                   (technical_code(termination) or 'UNCLASSIFIED') if termination else '-',
                   metrics.get('requests_total'), result['processed'], result['sql_committed_this_job'],
                   remaining, len(quarantined), deferred,
                   ','.join(f'{k}={v}' for k, v in issue_counts.most_common(8)) or '-',
                   ','.join(f'{k}={v}' for k, v in quarantine_counts.most_common(8)) or '-')
        if access:result['quality']=judge_quality(job,original,access,cp,result,folder,owner,quality_fields,backend)
        if robots_pacing is not None:result['robots_pacing']=robots_pacing
        if source_pacing is not None:result['source_pacing']=source_pacing
        from .source_failure import failure_scope
        from .automation_execution import stop_reason as global_stop_reason
        result['stop_scope']=failure_scope(termination,{'resume_uncertain':result['resume_uncertain'],'resume_available':result['resume_available']}) if termination else None
        result['global_stop_reason']=global_stop_reason()
        if override is not None:result['run_duration_budget_seconds']=seconds
        if new_discovery:result['new_product_search']=True
        if result['global_stop_reason']:result['stop_scope']='system'
        if canary:result['canary']={**canary,'product_requests':list(dispatch_budget.products) if dispatch_budget else [],'robots_requests':dispatch_budget.robots if dispatch_budget else 0}
        write_checkpoint(run_folder/'result.json',result,durable=True)
        if backend:
            try:backend.finish(result)
            finally:backend.close()
    return result

def page_key(url):
    """One page: www and the last slash do not make another address."""
    p=urlsplit(public_transport_url(url))
    return ((p.hostname or '').lower().removeprefix('www.'),p.path.rstrip('/'),p.query)


def judge_quality(job,original,access,cp,result,folder,owner,fields,backend):
    """Diagnostics after the cards are saved: a failure here never changes the run result."""
    from . import run_quality
    try:
        frozen_json(folder/f'{run_quality.FIELDS_FILE}{job.id}.json',fields)
        reason=run_quality.comparable(original,result,access)
        if reason:return {'status':'NOT_COMPARABLE','reason':reason}
        if not hasattr(backend,'observe_quality'):return {'status':'SKIPPED','reason':'NO_DATABASE'}
        summary=run_quality.summarize(original,cp.state['terminal'],run_quality.saved_fields(folder))
        answer=backend.observe_quality(job,owner,host_key('https://'+access['domains']['active']),summary)
        return {**answer,'gone':len(summary['gone']),'not_counted':summary['not_counted']}
    except Exception as error:
        LOGGER.warning('source_quality_not_recorded source=%s job=%s',job.supplier_code,job.id,exc_info=True)
        return {'status':'FAILED','reason':technical_code(str(error)) or type(error).__name__}


def reject_side_url():raise ValueError('ROBOTS_SCOPE_MISMATCH')


def domain_failure_of(fetcher,termination,threshold):
    """Technical failure of the whole domain at the end of a stopped run, or None.

    robots.txt without a connection is enough. A 5xx answer counts only when the
    last ``threshold`` addresses all gave it. A site refusal is never a failure.
    """
    if fetcher is None or not termination or termination.startswith(('SOURCE_BLOCKED','SOURCE_RETRY_AFTER','OPERATOR')):return None
    sent=[o for o in fetcher.outcomes if o.transport_started]
    kinds=[None if o.retry_after_seconds else source_access.domain_failure(o.error_diagnostics,
            o.response.status_code if o.response is not None else None) for o in sent[-threshold:]]
    if not kinds or not all(kinds):return None
    robots_failed=len(sent)==1 and sent[0].url==fetcher.robots_url and kinds[0]!='DOMAIN_HTTP_5XX'
    return kinds[-1] if robots_failed or len(kinds)>=threshold else None


def read_body(record):
    body=Path(record['file']).read_bytes()
    if hashlib.sha256(body).hexdigest()!=record['evidence_sha256']:raise ValueError('CAPTURE_ARCHIVE_HASH')
    return body

def capture_from_record(record):
    return HttpCapture(record['url'],record['final_url'],record['http_status'],record['content_type'],
        datetime.fromisoformat(record['observed_at']),record['response_sha256'],record['evidence_sha256'],record['file'],redirects=tuple(record['redirects']),
        diagnostics=('source-job:'+str(record['origin_job_id']),'source-input-sha256:'+record['input_sha256'],
            *capture_codes(record.get('redirect_statuses',()),record.get('stored_url'))) if 'origin_job_id' in record else ())

def restore_capture(value):
    fields=dict(value);fields['observed_at']=datetime.fromisoformat(fields['observed_at']);return HttpCapture(**fields)

def receipt_ids(receipt):
    """Product IDs one URL receipt stands for: a USS family page has several."""
    return list(receipt.get('family_external_ids') or [receipt.get('external_id')])

def receipt_for(url,state,capture,code,owner,sha,external=None):
    fields=asdict(capture);fields['observed_at']=capture.observed_at.isoformat()
    return {'url':url,'state':state,'capture_fingerprint':capture.fingerprint,'original_capture_metadata':fields,
        'external_id':external,'origin':{'source':code,'job_id':owner,'manifest_sha256':sha}}
