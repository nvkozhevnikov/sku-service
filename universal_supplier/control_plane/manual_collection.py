"""Authenticated one-click approval; native queue, parsers and worker unchanged."""
from copy import deepcopy
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess

from .supplier_automation import digest, settings_for, validate_settings, rate_for
from .host_fetch import MANUAL_POLICIES, host_key, policy_digest
from .rate_control import DomainRatePolicy
from universal_supplier.source_access import frozen_access, snapshot_domain
from universal_supplier.adapters import cnc1_metalcraft, delta_tehno, stanko_tech, yumz
from universal_supplier.adapters.ivstankomaster import CODE as IVSTANKOMASTER

KIND = 'authenticated-manual-collection/v1'
ROOT = Path(__file__).resolve().parents[2]
MANUAL_EXECUTION = ContextVar('manual_collection_execution', default=None)
TERMINAL = ('partial','failed','cancelled','stale_failed')
MAX_MANUAL_HOURS = 24
MANUAL_SOURCE_MINIMUMS = {
    IVSTANKOMASTER: 2, cnc1_metalcraft.CODE: cnc1_metalcraft.MIN_PAUSE,
    stanko_tech.CODE: stanko_tech.MIN_PAUSE,
    yumz.CODE: yumz.MIN_PAUSE,
    delta_tehno.CODE: delta_tehno.MIN_PAUSE,
}


def manual_form_defaults(supplier, settings):
    """Values shown in the launch form only. The submitted range is signed separately."""
    rate = DomainRatePolicy.from_mapping(supplier.get('rate_settings'))
    duration = (supplier.get('crawl_settings') or {}).get(
        'max_run_duration_seconds',rate.max_run_duration_seconds)
    hours = duration / 3600 if type(duration) in (int,float) and math.isfinite(duration) else 0
    return {
        'delay_min_seconds':settings['delay_min_seconds'],
        'delay_max_seconds':settings['delay_max_seconds'],
        'duration_hours':int(hours) if 1 <= hours <= MAX_MANUAL_HOURS and hours.is_integer() else None,
        'duration_minutes':duration / 60 if hours > 0 else None,
    }


def resume_time_suggestion(runtime, elapsed_seconds=None):
    """Estimate wall time for what remains, using observed SQL saves where useful."""
    def number(value):
        return value if type(value) in (int, float) and math.isfinite(value) and value>0 else 0

    def count(key):
        value=runtime.get(key)
        return value if type(value) is int and 0<value<=100000 else 0

    rate=runtime.get('effective_rate_policy') or {}
    pause=number(rate.get('min_request_interval_seconds')) + number(rate.get('jitter_max_seconds'))
    network_overhead=min(5,number(rate.get('request_timeout_seconds')) or 5)
    completed=count('sql_committed_this_job')
    elapsed=number(elapsed_seconds)
    measured=elapsed/completed if completed>=10 and elapsed else pause+network_overhead
    remaining=count('remaining')
    pages=count('discovery_remaining')
    if pages and not count('sql_committed'):
        remaining=max(remaining,count('approved_total_cap'))
    estimate=max(1,math.ceil(1.25*(remaining*max(pause,measured,1)+pages*(pause+network_overhead))/3600))
    return {'hours': min(estimate,MAX_MANUAL_HOURS), 'exceeds_cap': estimate>MAX_MANUAL_HOURS}


def resume_duration_override(snapshot):
    """Read just the signed continuation duration. The original host policy stays frozen."""
    resume=snapshot.get('manual_resume') or {}
    if 'duration_hours' not in resume:return None
    hours=resume['duration_hours']
    require((snapshot.get('crawl_settings') or {}).get('collection_mode')=='RESUME'
            and 'retry_network_urls' not in resume and type(hours) is int and 1<=hours<=MAX_MANUAL_HOURS,
            'Неверный лимит времени продолжения')
    return hours*3600


def parallel_cap():
    """Server ceiling for simultaneous manual collections (each is a worker process).

    STERBRUST_MAX_PARALLEL_SUPPLIERS caps it below the number of sources; size it
    to the host memory. Unset or invalid means the number of sources.
    """
    from .source_jobs import RUNTIME_SOURCES
    raw = os.environ.get('STERBRUST_MAX_PARALLEL_SUPPLIERS', '')
    cap = int(raw) if raw.isdigit() and int(raw) >= 1 else len(RUNTIME_SOURCES)
    return min(cap, len(RUNTIME_SOURCES))


def parallel_limit(value):
    cap = parallel_cap()
    if type(value) is not int or not 1 <= value <= cap:
        raise ValueError(f'Укажите число одновременных сборов от 1 до {cap}')
    return value


def enabled():return os.environ.get('STERBRUST_MANUAL_COLLECTION_ENABLED') == 'YES'


def require(condition, message):
    if not condition:raise PermissionError(message)


def release_revision():
    """Use the checkout's HEAD locally or the revision baked into a release image."""
    try:
        if (ROOT / '.git').exists():
            revision = subprocess.check_output(['git','rev-parse','HEAD'], cwd=ROOT, text=True).strip()
        else:
            revision = (ROOT / '.release-revision').read_text(encoding='ascii').strip()
    except (OSError, UnicodeError, subprocess.CalledProcessError) as error:
        raise PermissionError('Не удалось определить версию приложения. Проверьте сборку панели.') from error
    require(re.fullmatch(r'[0-9a-f]{40}', revision), 'Неверная версия приложения. Проверьте сборку панели.')
    return revision


def signature(value, key):
    require(isinstance(key, str) and len(key) >= 32, 'Ключ авторизации панели не настроен')
    return hmac.new(key.encode(), (KIND + ':' + digest(value)).encode(), hashlib.sha256).hexdigest()


def running_manually(job):
    return MANUAL_EXECUTION.get()==job.id and bool(job.settings_snapshot.get('manual_collection'))


def host_policies(code, rate, reference, access, *, default=None):
    """Approval digests of one job: one per domain it may ask, never for an unlisted one."""
    rate=DomainRatePolicy.from_mapping(rate)
    hosts=[host_key('https://'+h) for h in access['domains']['trusted']] if access else [default]
    return {host:{code:policy_digest(code,host,rate,reference)} for host in hosts}


@dataclass
class ManualRequest:
    actor: object
    key: str = field(repr=False)
    minimum: str
    maximum: str
    revision: int
    mode: str = 'REFRESH'
    duration_hours: int | None = None
    retry_network: bool = False
    max_parallel_suppliers: int | None = None

    def validate(self, supplier_id, limit, trigger, mode):
        from .source_canary import limit_value
        from .access_policy import allowed
        require(enabled(), 'Ручной запуск на этой установке выключен')
        require(self.actor.id > 0 and self.actor.is_active and not self.actor.must_change_password
                and self.actor.role in ('ADMIN','OPERATOR') and allowed(self.actor,'supplier.manage'), 'Нет прав на запуск сбора')
        require(type(supplier_id) is int and supplier_id>0 and trigger=='manual'
                and mode==self.mode and mode in ('REFRESH','DISCOVERY','RESUME'), 'Недопустимый режим ручного сбора')
        require(not self.retry_network or mode=='RESUME', 'Повтор сетевых ошибок доступен из итогов завершённого сбора')
        if self.max_parallel_suppliers is not None:
            require(self.actor.role == 'ADMIN' and not self.retry_network,
                    'Параллельный сбор доступен администратору для новых запусков и продолжений')
            parallel_limit(self.max_parallel_suppliers)
        if mode!='RESUME':
            limit_value(limit)
        elif limit is not None:
            raise ValueError('Продолжение использует сохранённый список карточек')
        if self.duration_hours is not None:
            require(self.actor.role=='ADMIN', 'Изменить время может только администратор')
            require(not self.retry_network, 'Повтор сетевых ошибок использует исходное время')
            if type(self.duration_hours) is not int or not 1<=self.duration_hours<=MAX_MANUAL_HOURS:
                raise ValueError('Укажите целое число часов от 1 до 24')

    def preview(self, queue, connection, cursor, sid, supplier, limit):
        code, adapter, base, is_enabled, crawl, old_rate = supplier
        from .source_jobs import RUNTIME_SOURCES
        require(code in RUNTIME_SOURCES and code == adapter, 'Сбор для этого источника не поддерживается')
        cfg=settings_for({'rate_settings':old_rate,'crawl_settings':crawl})
        require(cfg['revision']==self.revision, 'Настройки изменились. Обновите страницу')
        # Pause priority: a range the administrator entered for this launch is
        # final, robots.txt does not change it. Without such a range the saved
        # range applies and the live robots.txt can only make it slower.
        entered=[str(value).strip() for value in (self.minimum,self.maximum)]
        admin_pace=self.actor.role=='ADMIN' and any(entered)
        if admin_pace:
            require(all(entered), 'Укажите паузу «От» и «До» или оставьте оба поля пустыми')
            changed=validate_settings({'delay_min_seconds':entered[0],'delay_max_seconds':entered[1]},cfg)
        elif any(entered):
            changed=validate_settings({'delay_min_seconds':entered[0],'delay_max_seconds':entered[1]},cfg)
        else:
            changed=deepcopy(cfg)
        if self.actor.role!='ADMIN':
            require(all(changed[n]==cfg[n] for n in ('delay_min_seconds','delay_max_seconds')), 'Изменить скорость может только администратор')
            saved=(crawl or {}).get('host_policy_approval') or {}
            require(saved.get('approved_rate_sha256')==digest(rate_for(cfg,old_rate)), 'Скорость должен сначала подтвердить администратор')
        rate=rate_for(changed,old_rate)
        if code==IVSTANKOMASTER:
            require(rate['max_concurrency']==1, 'Для Ивстанкомастер нужен один поток')
        if code==cnc1_metalcraft.CODE:
            require(rate['max_concurrency']==1, 'Для CNC1 нужен один поток')
        if code==delta_tehno.CODE:
            require(rate['max_concurrency']==1, 'Для Дельта-Техно нужен один поток')
        if code==yumz.CODE:
            require(rate['max_concurrency']==1, 'Для ЮМЗ нужен один поток')
        if code==stanko_tech.CODE:
            require(rate['max_concurrency']==1, 'Для Станко-Тех нужен один поток')
        self.nonce=secrets.token_hex(16)
        self.supplier_id=sid
        modified=deepcopy(crawl or {})
        modified.pop('respect_live_robots_pace',None);modified.pop('admin_pace_priority',None)
        modified['admin_pace_priority' if admin_pace else 'respect_live_robots_pace']=True
        if self.duration_hours is not None:
            rate['max_run_duration_seconds']=self.duration_hours*3600
            modified['max_run_duration_seconds']=rate['max_run_duration_seconds']
        from .source_access_state import freeze_for_job
        access=freeze_for_job(cursor,sid,code,crawl)
        host=host_key('https://'+access['domains']['active'])
        modified['host_policy_approval']={'host':host,'reference':'MANUAL:'+self.nonce,
            'approved_rate_sha256':digest(rate)}
        # Each trusted domain gets its own approval of the same shared pace.
        self.policy=host_policies(code,rate,modified['host_policy_approval']['reference'],access)
        token=MANUAL_POLICIES.set(self.policy)
        try:
            return queue._canary_preview(connection,cursor,sid,(code,adapter,base,is_enabled,modified,rate),
                                         limit,self.mode,discovery_new_only=self.mode=='DISCOVERY',access=access)
        finally:MANUAL_POLICIES.reset(token)

    def resume(self, config, sid, supplier, parent_id, previous):
        from .manual_saved_recovery import (ARCHIVE_ERROR, LTT_SOURCES, WIRE_ERROR, make_wire_receipt,
                                            optimum_archive_receipt)
        from .source_controls import verify_resume
        from .source_runtime import job_dir, read_input
        from .source_resume import (FROZEN_BATCH_REFUSAL, STOPPED_REQUEST, digest as source_input_digest, manual_redirect_receipt,
                                    manual_stop_receipt, manual_transport_receipt, retryable_network_urls)
        status, prior, metadata=previous
        require(status in TERMINAL, 'Дождитесь завершения исходного задания')
        prior_marker=authenticated_marker(prior,self.key)
        self.robots_attempts=prior_marker.get('robots_attempts',1)
        code=supplier[0]; result=(metadata or {}).get('source_runtime') or {}
        original=prior['source_input']; scope=original['canary']
        owner=result.get('owner_job_id'); sha=result.get('input_sha256')
        require(prior['supplier_code']==code and scope['supplier_id']==sid and
                type(owner) is int and 0<owner<=parent_id and sha==source_input_digest(original),
                'Сохранённое задание относится к другой партии')
        anchor=prior.get('manual_resume')
        require((anchor and owner==anchor['owner_job_id']) or (not anchor and owner==parent_id),
                'Изменился владелец сохранённой очереди')
        self.nonce=secrets.token_hex(16)
        # The continued job keeps the redirect and domain rules it was started with.
        access=frozen_access(original)
        ref=scope['host_policy_approval']['reference']
        self.policy=host_policies(code,original['rate_policy'],ref,access,default=host_key(supplier[2]))
        token=MANUAL_POLICIES.set(self.policy)
        try:
            read_input(code,owner,sha,previous_engine=original['engine_sha256'])
            folder=job_dir(code,owner)
            state=json.loads((folder/'checkpoint.json').read_text(encoding='utf-8'))
            receipt=None
            legacy_redirect=None
            legacy_stop=None
            recovered=None
            # Use only the last signed job's evidence. The checkpoint can
            # belong to the original job even if the failed request was in a child.
            reason=result.get('termination_reason')
            if original['mode']=='REFRESH' and reason in ('SOURCE_CARD_HTTP_FAILED',FROZEN_BATCH_REFUSAL,'OPERATOR_STOP'):
                uncertain=[r['receipt'] for r in state['terminal'].values() if r['state']=='UNCERTAIN']
                if len(uncertain)==1:
                    item=uncertain[0]
                    if item.get('reason'):
                        for path in (job_dir(code,parent_id)/'transport-errors').glob('*.json'):
                            try:
                                if code in LTT_SOURCES and reason=='SOURCE_CARD_HTTP_FAILED' and item['reason']==WIRE_ERROR:
                                    recovered=make_wire_receipt(item,parent_id,path)
                                elif reason==FROZEN_BATCH_REFUSAL:
                                    if item['reason']!='ValueError:'+FROZEN_BATCH_REFUSAL:break
                                    legacy_redirect=manual_redirect_receipt(item['origin'],item['url'],parent_id,path,legacy=True)
                                elif reason=='OPERATOR_STOP':
                                    if item['reason']!=STOPPED_REQUEST:break
                                    legacy_stop=manual_stop_receipt(item['origin'],item['url'],parent_id,path)
                                else:
                                    receipt=manual_transport_receipt(item['origin'],item['url'],parent_id,path,
                                                                     expected_error=item['reason'])
                            except (OSError,ValueError,KeyError,TypeError):continue
                            break
            if code=='optimum' and original['mode']=='REFRESH' and reason=='CAPTURE_ARCHIVE_FAILED':
                failed=[r['receipt'] for r in state['terminal'].values() if r['state']=='FAILED']
                if len(failed)==1 and failed[0].get('reason')==ARCHIVE_ERROR:
                    for path in (folder/'responses').glob('*.json'):
                        try:
                            candidate=optimum_archive_receipt(failed[0],path)
                        except (OSError,ValueError,KeyError,TypeError):
                            continue
                        if recovered is not None:
                            raise ValueError('Найдено несколько сохранённых ответов для этой карточки. Требуется сверка.')
                        recovered=candidate
            retries=[]
            if self.retry_network:
                require(not reason and not state['frontier'] and not state['inflight'],
                        'Сначала завершите оставшуюся очередь')
                retries=retryable_network_urls(state)
                require(bool(retries), 'В этом запуске нет сетевых ошибок для повторного сбора')
            plan=verify_resume(code,owner,sha,original,config,manual_isolation=legacy_redirect or legacy_stop or receipt or recovered,
                               require_pending=not self.retry_network)
            if self.retry_network:
                require(plan is not None and not plan['offline_pending'],'Сначала завершите оставшуюся очередь')
        finally:
            MANUAL_POLICIES.reset(token)
        snapshot=deepcopy(prior)
        snapshot.pop('manual_collection')
        snapshot['crawl_settings'].update(collection_mode='RESUME',resume_owner_job_id=owner,resume_input_sha256=sha)
        snapshot['manual_resume']={'parent_job_id':parent_id,'owner_job_id':owner,
                                   'previous_engine':original['engine_sha256'],
                                   'checkpoint_sha256':state['checksum'],'legacy_timeout':receipt}
        if self.duration_hours is not None:snapshot['manual_resume']['duration_hours']=self.duration_hours
        if legacy_redirect:snapshot['manual_resume']['legacy_redirect']=legacy_redirect
        if legacy_stop:snapshot['manual_resume']['legacy_stop']=legacy_stop
        if recovered:snapshot['manual_resume']['recovered_receipt']=recovered
        if retries:snapshot['manual_resume']['retry_network_urls']=retries
        return snapshot

    def seal(self, snapshot, cursor):
        from .source_canary import TARGET, same_database
        from .source_runtime import engine_fingerprint
        revision = release_revision()
        cursor.execute('SELECT id,catalog_product_id FROM source_products WHERE catalog_product_id IS NOT NULL ORDER BY id')
        # DB-API cursor.execute is not required to return the cursor.
        mappings=[list(row) for row in cursor.fetchall()]
        robots_attempts=getattr(self,'robots_attempts',min(2,snapshot['rate_settings']['max_attempts']))
        override=resume_duration_override(snapshot)
        now=datetime.now(timezone.utc)
        execution_seconds=override or snapshot['crawl_settings']['max_run_duration_seconds']
        start_by=None
        if override is not None:
            start_by=now+timedelta(hours=MAX_MANUAL_HOURS)
        elif self.duration_hours is not None:
            # Keep the existing claim window and give the signed execution
            # budget its own deadline, even if the job spends time queued.
            start_by=now+timedelta(seconds=execution_seconds+300)
        value={'format':KIND,'nonce':self.nonce,'target':TARGET,
            'actor_id':self.actor.id,'actor_role':self.actor.role,'actor_sv':self.actor.session_version,
            'head':revision,
            'engine':engine_fingerprint(),'snapshot_sha256':digest(snapshot),'policies':self.policy,
            'expires_at':((start_by or now)+timedelta(seconds=execution_seconds+300)).isoformat(),
            'matching_apply':False,'mappings':mappings,'robots_attempts':robots_attempts}
        if start_by is not None:value['start_by']=start_by.isoformat()
        if self.max_parallel_suppliers is not None:
            value['max_parallel_suppliers'] = parallel_limit(self.max_parallel_suppliers)
        return {**value,'signature':signature(value,self.key)}


def authenticated_marker(snapshot,key):
    from .source_canary import TARGET, same_database
    marker=deepcopy(snapshot.get('manual_collection') or {})
    signed=marker.pop('signature', '')
    require(marker.get('format')==KIND and hmac.compare_digest(signed,signature(marker,key)), 'Подтверждение запуска повреждено')
    require(same_database(marker.get('target')) and marker.get('matching_apply') is False,'Неверная база или режим сопоставления')
    plain={k:v for k,v in snapshot.items() if k!='manual_collection'}
    require(digest(plain)==marker.get('snapshot_sha256'),'Параметры запуска изменились')
    return marker


def verify(snapshot, key, *, now=None):
    from .source_canary import validate_input
    from .source_runtime import engine_fingerprint
    from .source_jobs import RUNTIME_SOURCES
    from .source_resume import digest as source_input_digest
    marker=authenticated_marker(snapshot,key)
    require(marker.get('engine')==engine_fingerprint() and marker.get('head')==release_revision(),'Код изменился. Создайте новый запуск')
    clock=now or datetime.now(timezone.utc)
    require(clock < datetime.fromisoformat(marker['expires_at']), 'Время запуска истекло')
    code=snapshot['supplier_code'];canary=snapshot['source_input']['canary']
    mode=snapshot['source_input']['mode']
    resume=snapshot.get('manual_resume')
    settings=snapshot['crawl_settings']
    override=resume_duration_override(snapshot)
    new_start_deadline='start_by' in marker and settings.get('collection_mode') in ('REFRESH','DISCOVERY')
    if override is not None or new_start_deadline:
        execution_seconds=override or settings['max_run_duration_seconds']
        require(marker.get('actor_role')=='ADMIN' and 'start_by' in marker
                and datetime.fromisoformat(marker['expires_at'])-datetime.fromisoformat(marker['start_by'])
                    ==timedelta(seconds=execution_seconds+300), 'Лимит времени сбора не подтверждён')
    else:
        require('start_by' not in marker,'Лимит ожидания запуска не подтверждён')
    if settings.get('collection_mode')=='RESUME':
        require(resume and resume['owner_job_id']==settings['resume_owner_job_id']
                and resume['previous_engine']==snapshot['source_input']['engine_sha256']
                and settings['resume_input_sha256']==source_input_digest(snapshot['source_input']), 'Изменилась область продолжения')
        retries=resume.get('retry_network_urls')
        if retries is not None:
            require(isinstance(retries,list) and 0<len(retries)<=canary['max_products']
                    and all(isinstance(url,str) for url in retries) and len(set(retries))==len(retries)
                    and not any(resume.get(a) for a in ('legacy_redirect','legacy_timeout','legacy_stop','recovered_receipt')),
                    'Изменился список повторных запросов')
    else:
        require(not resume and snapshot['source_input']['engine_sha256']==marker['engine'], 'Изменился исходный запуск')
    if 'max_parallel_suppliers' in marker:
        require(marker.get('actor_role') == 'ADMIN' and not (resume or {}).get('retry_network_urls'),
                'Параллельный сбор не подтверждён')
        parallel_limit(marker['max_parallel_suppliers'])
    require(code in RUNTIME_SOURCES and mode in ('REFRESH','DISCOVERY')
            and snapshot['source_input']['supplier_code']==code and snapshot['adapter_name']==code
            and type(canary['max_products']) is int and 1<=canary['max_products']<=100000,'Область запуска изменилась')
    access=frozen_access(snapshot['source_input'])
    require(snapshot['domain']==snapshot_domain(snapshot,snapshot['domain']),'Домен запуска изменился')
    rate=DomainRatePolicy.from_mapping(snapshot['rate_settings'])
    robots_attempts=marker.get('robots_attempts',1)
    require(type(robots_attempts) is int and 1<=robots_attempts<=min(2,rate.max_attempts),
            'Лимит проверки правил сайта изменился')
    expected=host_policies(code,snapshot['rate_settings'],snapshot['crawl_settings']['host_policy_approval']['reference'],
                           access,default=snapshot['domain'])
    require(marker['policies']==expected,'Профиль скорости изменился')
    token=MANUAL_POLICIES.set(expected)
    try:validate_input(snapshot['source_input'],snapshot['crawl_settings'])
    finally:MANUAL_POLICIES.reset(token)
    return marker


def worker_environment(environ, *, key=None):
    """Environment of a launched manual worker.

    The web process holds STERBRUST_RC_MATCHING_APPLY_APPROVED=NO for itself;
    the worker gets the deployment's approval saved before that reset.
    """
    from universal_supplier.automatic_matching import APPLY_APPROVAL_ENV, service_matching_approval
    env=dict(environ)
    env[APPLY_APPROVAL_ENV]=service_matching_approval(environ)
    if key is not None:env['SESSION_SIGNING_SECRET']=key
    return env


def launch(job_id, *, key=None):
    """No shell, secret arguments, background daemon or unrelated queue claims."""
    import sys
    require(type(job_id) is int and job_id>0,'Неверный номер задания')
    env=worker_environment(os.environ,key=key)
    subprocess.Popen([sys.executable,'-B','-m','universal_supplier.control_plane.manual_worker','--job-id',str(job_id)],
        cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=None,  # stderr -> container log
        close_fds=True,env=env)
