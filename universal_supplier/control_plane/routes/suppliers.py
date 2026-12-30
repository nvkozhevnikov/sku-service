"""Operator panel routes: Supplier list and card, manual and parallel collection, source controls.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

import os
import uuid

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pathlib import Path
from starlette.concurrency import run_in_threadpool
from universal_supplier.stage6e import effective_crawl_settings
from ..collection_filters import COLLECTION_STATUSES, date_key, source_status
from ..collection_diagnostics import DOMAIN_FAILURES
from ..mirror_check import REASONS_RU
from ..web import (
    form_dependency,
    form_values,
    MUTATING_ROLES,
    optional_int,
    require_trusted_origin,
    SUPPORTED_WEB_CRAWL_TYPES,
)


def access_view(store, supplier_id):
    """Redirect and domain rules, or None for sources without them (offline, read-only, no collector)."""
    try:
        return store.source_access(supplier_id)
    except (AttributeError, KeyError, RuntimeError, ValueError):
        return None


def mirror_rows(values):
    indexes = sorted(int(k.removeprefix('mirror_host_')) for k in values
                     if k.startswith('mirror_host_') and k.removeprefix('mirror_host_').isdecimal() and len(k) < 16)
    return [{'host': values[f'mirror_host_{i}'], 'priority': values.get(f'mirror_priority_{i}'),
             'enabled': values.get(f'mirror_enabled_{i}')} for i in indexes]


def register(app, ctx) -> None:
    admin_store = ctx.admin_store
    check_csrf = ctx.check_csrf
    context = ctx.context
    guard = ctx.guard
    manual_launcher = ctx.manual_launcher
    page_error = ctx.page_error
    queue = ctx.queue
    signer = ctx.signer
    store = ctx.store
    templates = ctx.templates

    @app.get("/suppliers", response_class=HTMLResponse)
    def suppliers(request: Request):
        guard(request)
        statuses = {**COLLECTION_STATUSES, "never": "Сборов пока нет"}
        status = request.query_params.get("status", "")
        status = status if status in statuses else ""
        order = request.query_params.get("order", "oldest")
        order = order if order in {"oldest", "newest", "name"} else "oldest"
        rows = [row for row in store.suppliers() if not status or source_status(row) == status]
        if order != "name":
            rows.sort(key=lambda row: date_key(row.get("last_crawl") or row.get("last_successful_crawl")),
                      reverse=order == "newest")
        return templates.TemplateResponse(request, "suppliers.html", context(
            request, suppliers=rows, active="suppliers", collection_statuses=statuses,
            collection_status=status, collection_order=order))

    def parallel_collection_available():
        from ..manual_collection import enabled as manual_enabled
        from ..source_runtime import runtime_enabled
        from universal_supplier.partner_pilot import enabled as pilot_enabled

        if getattr(type(store), 'read_only', False) or not manual_enabled() or not runtime_enabled() or pilot_enabled():
            raise HTTPException(403, 'Параллельный сбор здесь недоступен')

    def parallel_collection_guard(request):
        user = guard(request, {'ADMIN'})
        parallel_collection_available()
        return user

    async def parallel_collection_post_guard(request):
        # Role, origin and CSRF come before any feature or business check,
        # as on every other mutating route (security review group 5).
        user = guard(request, {'ADMIN'})
        require_trusted_origin(request)
        raw = await form_values(request)
        check_csrf(request, raw)
        parallel_collection_available()
        return user, raw

    def parallel_collection_sources():
        from ..source_jobs import RUNTIME_SOURCES
        from ..supplier_automation import settings_for
        from universal_supplier.adapters.ivstankomaster import CODE as discovery_source

        sources = []
        for row in store.suppliers():
            if row['code'] not in RUNTIME_SOURCES:
                continue
            available = min(100000, row.get('products') or 0)
            busy = row.get('job_status') in ('queued', 'running') or row.get('has_queued_job') or row.get('has_running_job')
            sources.append(dict(id=row['id'], name=row.get('name') or row['code'],
                                mode='DISCOVERY' if row['code']==discovery_source or not available else 'REFRESH',
                                busy=bool(busy),limit=available or 20,
                                settings=settings_for(row)))
        return sources

    @app.get('/suppliers/manual-parallel', response_class=HTMLResponse)
    def parallel_collection_page(request: Request):
        parallel_collection_guard(request)
        sources = parallel_collection_sources()
        from ..manual_collection import parallel_cap
        cap = parallel_cap()
        count = min(len(sources), cap) if any(row['limit'] > 0 and not row['busy'] for row in sources) else 0
        resume_candidates = queue.manual_resume_candidates()
        return templates.TemplateResponse(request, 'manual_parallel.html',
            context(request, active='suppliers', sources=sources, parallel_options=range(1, count + 1),
                    resume_candidates=resume_candidates, resume_options=range(1, min(len(sources), cap) + 1)))

    def launch_parallel_jobs(planned, user_id, key):
        from ..manual_collection import launch
        from ..presentation import MANUAL_RESUME_BLOCKERS

        results = []
        for row,count,approval in planned:
            sid = row['id']
            try:
                result = queue.enqueue(sid, trigger_type='manual', crawl_type='full', requested_by_user_id=user_id,
                    source_mode=approval.mode, source_limit=count, resume_job_id=row.get('parent_job_id'),
                    manual_request=approval)
            except (ValueError, PermissionError, KeyError) as error:
                if approval.mode == 'RESUME':
                    message = MANUAL_RESUME_BLOCKERS.get(str(error),
                        'Очередь не прошла проверку. Откройте предыдущий запуск для подробностей.')
                else:
                    message = 'Запуск не подготовлен. Проверьте настройки поставщика.'
                results.append(dict(row, message=message))
                continue
            except Exception:
                results.append(dict(row, message='Не удалось подтвердить постановку в очередь. Проверьте задания поставщика.'))
                continue
            if not result.enqueued:
                results.append(dict(row, job_id=result.deduplicated_job_id,
                                    message='У поставщика уже есть активное задание.'))
                continue
            try:
                if manual_launcher is not None:
                    manual_launcher(result.job_id)
                else:
                    launch(result.job_id, key=key)
            except Exception:
                message = 'Задание сохранено. Его можно запустить со страницы поставщика.'
            else:
                message = 'В очереди.'
            results.append(dict(row, job_id=result.job_id, message=message))
        return results

    @app.post('/suppliers/manual-parallel', response_class=HTMLResponse)
    async def parallel_collection_start(request: Request):
        from ..manual_collection import ManualRequest, parallel_limit

        user, raw = await parallel_collection_post_guard(request)
        sources = {f"include_{row['id']}": row for row in await run_in_threadpool(parallel_collection_sources)}
        selected = {key for key,value in raw.items() if key.startswith('include_') and value == 'yes'}
        if not selected or not selected <= sources.keys():
            return page_error(request, 'Выберите доступных поставщиков')
        key = signer.secret.decode('utf-8')
        planned = []
        try:
            maximum = parallel_limit(optional_int(raw.get('max_parallel_suppliers'), 'Одновременных сборов'))
            if maximum > len(sources):
                raise ValueError('Число одновременных сборов превышает число доступных поставщиков')
            hours = optional_int(raw.get('duration_hours'), 'Лимит времени')
            group_mode=raw.get('collection_mode','')
            if group_mode not in ('','DISCOVERY'):
                raise ValueError('Выберите режим сбора')
            for field,row in sources.items():
                if field not in selected:
                    continue
                sid = row['id']
                count = optional_int(raw.get(f'limit_{sid}'), 'Количество карточек')
                cfg = row['settings']
                revision = optional_int(raw.get(f'revision_{sid}'), 'Версия настроек')
                if revision != cfg['revision'] or not row['limit']:
                    raise ValueError('Список или настройки изменились. Откройте форму заново')
                mode=group_mode or row['mode']
                # No range entered: the saved range applies and robots.txt may slow it down.
                approval = ManualRequest(user, key, '', '', revision, mode, hours,
                                         max_parallel_suppliers=maximum)
                approval.validate(sid, count, 'manual', mode)
                planned.append((row, count, approval))
        except (ValueError, PermissionError) as error:
            return page_error(request, str(error))

        results = await run_in_threadpool(launch_parallel_jobs, planned, user.id, key)
        return templates.TemplateResponse(request, 'manual_parallel.html',
            context(request, active='suppliers', results=results))

    @app.post('/suppliers/manual-parallel/resume', response_class=HTMLResponse)
    async def parallel_collection_resume(request: Request):
        from ..manual_collection import ManualRequest, parallel_limit

        user, raw = await parallel_collection_post_guard(request)
        selected = {key:value for key,value in raw.items() if key.startswith('resume_')}
        if not selected:
            return page_error(request, 'Выберите сборы для продолжения')
        candidates = {f"resume_{row['id']}": row
                      for row in await run_in_threadpool(queue.manual_resume_candidates)}
        if not selected.keys() <= candidates.keys():
            return page_error(request, 'Список незавершённых сборов изменился. Обновите страницу.')
        key = signer.secret.decode('utf-8')
        planned = []
        try:
            maximum = parallel_limit(optional_int(raw.get('max_parallel_suppliers'), 'Одновременных сборов'))
            for field,value in selected.items():
                row = candidates[field]
                if optional_int(value, 'Исходное задание') != row['parent_job_id']:
                    raise ValueError('Исходное задание изменилось. Обновите страницу.')
                hours=optional_int(raw.get(f"hours_{row['id']}"), 'Лимит времени')
                if hours is None:hours=row['time']['hours']
                approval = ManualRequest(user, key, '', '', -1, 'RESUME', duration_hours=hours,
                                         max_parallel_suppliers=maximum)
                approval.validate(row['id'], None, 'manual', 'RESUME')
                planned.append((row, None, approval))
        except (ValueError, PermissionError) as error:
            return page_error(request, str(error))

        results = await run_in_threadpool(launch_parallel_jobs, planned, user.id, key)
        return templates.TemplateResponse(request, 'manual_parallel.html',
            context(request, active='suppliers', results=results))

    @app.get('/scheduler/execution',response_class=HTMLResponse)
    def automation_executions(request: Request):
        guard(request)
        from ..automation_status import overview
        return templates.TemplateResponse(request,'automation_execution.html',context(request,sessions=overview(),active='scheduler'))

    @app.post('/scheduler/execution/{identifier}/stop')
    async def automation_execution_stop(request: Request,identifier:str):
        user=guard(request,MUTATING_ROLES);require_trusted_origin(request)
        values=await form_values(request);check_csrf(request,values)
        from ..automation_status import stop
        try:stop(identifier)
        except ValueError as error:return page_error(request,str(error))
        admin_store.audit(user.id,'AUTOMATION_STOP_REQUESTED','execution',identifier,None,{'stop_requested':True})
        return RedirectResponse('/scheduler/execution',303)

    @app.get("/suppliers/{supplier_id}", response_class=HTMLResponse)
    def supplier_detail(request: Request, supplier_id: int):
        guard(request); item = next((x for x in store.suppliers() if int(x["id"]) == supplier_id), None)
        if not item: raise HTTPException(404, "Поставщик не найден")
        policies = effective_crawl_settings(item.get("crawl_settings"))
        from ..manual_collection import manual_form_defaults
        from ..supplier_automation import public_settings
        parsing=public_settings(item)
        return templates.TemplateResponse(request, "supplier_detail.html", context(request, item=item,
            parsing=parsing, manual_defaults=manual_form_defaults(item,parsing['settings']),
            policies=policies, access=access_view(store, supplier_id), active="suppliers"))

    def save_access(request, supplier_id, values, save, target):
        user = guard(request, {'ADMIN'}); require_trusted_origin(request); check_csrf(request, values)
        if getattr(type(store), 'read_only', False): raise HTTPException(403, 'Источник доступен только для чтения')
        try: save(int(values['revision']), user.id or None)
        except (ValueError, KeyError, AttributeError, RuntimeError) as error: return page_error(request, f'Не сохранено: {error}')
        return RedirectResponse(f'/suppliers/{supplier_id}/parsing?{target}', 303)

    @app.post('/suppliers/{supplier_id}/redirects')
    def supplier_redirects(request: Request, supplier_id: int, values: dict[str, str] = Depends(form_dependency)):
        return save_access(request, supplier_id, values,
            lambda revision, actor: store.save_supplier_redirects(supplier_id, values, revision, actor), 'access_saved=1#redirects')

    @app.post('/suppliers/{supplier_id}/domains')
    def supplier_domains(request: Request, supplier_id: int, values: dict[str, str] = Depends(form_dependency)):
        data = {'official': values.get('official'), 'failover': values.get('failover'), 'mirrors': mirror_rows(values)}
        return save_access(request, supplier_id, values,
            lambda revision, actor: store.save_supplier_domains(supplier_id, data, revision, actor), 'access_saved=1#domains')

    @app.post('/suppliers/{supplier_id}/domains/activate')
    def supplier_domain_activate(request: Request, supplier_id: int, values: dict[str, str] = Depends(form_dependency)):
        return save_access(request, supplier_id, values,
            lambda revision, actor: store.activate_supplier_domain(supplier_id, values.get('host', ''), revision, actor), 'access_saved=1#domains')

    @app.post('/suppliers/{supplier_id}/domains/check')
    def supplier_domain_check(request: Request, supplier_id: int, values: dict[str, str] = Depends(form_dependency)):
        # Runs in the thread pool: up to five paced requests, only after this explicit click.
        from ..manual_collection import enabled as manual_enabled

        def run(revision, actor):
            if not manual_enabled(): raise ValueError('Ручные запросы к сайтам поставщиков выключены на сервере')
            store.check_supplier_domain(supplier_id, values.get('host', ''), revision, actor)
        return save_access(request, supplier_id, values, run, 'checked=1#domains')

    @app.post('/suppliers/{supplier_id}/manual-start')
    async def manual_start(request: Request,supplier_id: int):
        user=guard(request,MUTATING_ROLES);require_trusted_origin(request)
        raw=await form_values(request);check_csrf(request,raw)
        if getattr(type(store),'read_only',False):raise HTTPException(403,'Источник доступен только для чтения')
        from ..manual_collection import ManualRequest, launch
        result=None
        try:
            count=optional_int(raw.get('max_products'),'Количество карточек')
            mode=raw.get('collection_mode','REFRESH')
            parent_id=optional_int(raw.get('resume_job_id'),'Номер задания')
            hours=optional_int(raw.get('duration_hours'),'Лимит времени')
            approval=ManualRequest(user,signer.secret.decode('utf-8'),raw.get('delay_min_seconds',''),raw.get('delay_max_seconds',''),
                                   int(raw.get('revision','-1')),mode,hours,retry_network=raw.get('retry_network')=='yes')
            approval.validate(supplier_id,count,'manual',mode)
            result=queue.enqueue(supplier_id,trigger_type='manual',crawl_type='full',requested_by_user_id=user.id,
                source_mode=mode,source_limit=count,resume_job_id=parent_id,manual_request=approval)
            if result.enqueued:
                if manual_launcher is not None:manual_launcher(result.job_id)
                else:launch(result.job_id,key=signer.secret.decode('utf-8'))
        except (ValueError,PermissionError,KeyError,TypeError) as error:
            return page_error(request,str(error))
        except Exception:
            message = ('Задание сохранено. Откройте поставщика и нажмите «Запустить ожидающее задание».'
                       if result and result.enqueued else 'Не удалось подготовить сбор. Повторите попытку позже.')
            return page_error(request, message, 503)
        target=result.job_id if result.enqueued else (result.deduplicated_job_id or result.job_id)
        return RedirectResponse(f'/runs?job_id={target}&enqueue_status={result.status}',303)

    @app.post('/suppliers/{supplier_id}/recover-queued-job')
    async def recover_queued_job(request: Request, supplier_id: int):
        user = guard(request, MUTATING_ROLES)
        require_trusted_origin(request)
        values = await form_values(request)
        check_csrf(request, values)
        if getattr(type(store), 'read_only', False):
            raise HTTPException(403, 'Источник доступен только для чтения')
        from ..manual_collection import launch
        from ..source_runtime import runtime_enabled
        if not runtime_enabled():
            return page_error(request, 'SOURCE_RUNTIME_NOT_ENABLED', 403)
        try:
            job_id = optional_int(values.get('job_id'), 'Номер задания')
            action = values.get('action')
            if not job_id or job_id < 1 or action not in ('launch', 'cancel'):
                raise ValueError('Выберите ожидающее задание и действие')
            key = signer.secret.decode('utf-8')
            queue.recover_queued_manual_job(supplier_id, job_id, user, key, cancel=action=='cancel')
            if action == 'cancel':
                return RedirectResponse(f'/suppliers/{supplier_id}', 303)
            if manual_launcher is not None:
                manual_launcher(job_id)
            else:
                launch(job_id, key=key)
        except (PermissionError, ValueError) as error:
            return page_error(request, str(error))
        except Exception:
            return page_error(request, 'Не удалось восстановить задание. Обновите страницу поставщика.', 503)
        return RedirectResponse(f'/runs?job_id={job_id}', 303)

    @app.post("/suppliers/{supplier_id}/enabled")
    async def supplier_enabled(request: Request, supplier_id: int):
        user = guard(request, {"ADMIN"}); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        if getattr(type(store), 'read_only', False):raise HTTPException(403, 'Источник доступен только для чтения')
        before = next((x for x in store.suppliers() if int(x["id"]) == supplier_id), None); enabled = values.get("enabled") == "true"
        store.set_supplier_enabled(supplier_id, enabled); admin_store.audit(user.id, "SUPPLIER_ENABLED_CHANGED", "supplier", supplier_id, {"enabled": before.get("enabled") if before else None}, {"enabled": enabled}, values.get("comment") or None)
        return RedirectResponse(f"/suppliers/{supplier_id}" if values.get('return_to')=='source' else '/suppliers', 303)

    @app.get('/suppliers/{supplier_id}/parsing',response_class=HTMLResponse)
    def parsing_settings_page(request: Request,supplier_id: int):
        guard(request)
        if not hasattr(store,'parsing_settings'):raise HTTPException(503,'Настройки недоступны: подключён read-only snapshot')
        try:item=store.parsing_settings(supplier_id)
        except KeyError:raise HTTPException(404,'Поставщик не найден')
        return templates.TemplateResponse(request,'supplier_parsing.html',context(request,
            access=access_view(store,supplier_id),check_reasons=REASONS_RU,domain_failures=DOMAIN_FAILURES,
            parsing=item,item=item['supplier'],saved=request.query_params.get('saved'),active='suppliers'))

    @app.post('/suppliers/{supplier_id}/parsing')
    async def parsing_settings_save(request: Request,supplier_id: int):
        user=guard(request,{'ADMIN'});require_trusted_origin(request)
        raw=await form_values(request);check_csrf(request,raw)
        if getattr(store,'read_only',False) or not hasattr(store,'save_parsing_settings'):
            raise HTTPException(403,'Подключён read-only источник; настройки не сохранены')
        from ..supplier_automation import BOOLEAN_FIELDS,INTEGER_FIELDS,NUMBER_FIELDS
        try:
            values={k:raw[k] for k in set(INTEGER_FIELDS)|set(NUMBER_FIELDS)|{'start_time','timezone'} if k in raw}
            values.update({k:raw.get(k,'false') for k in BOOLEAN_FIELDS})
            store.save_parsing_settings(supplier_id,values,int(raw['revision']),user.id or None)
        except (KeyError,ValueError,TypeError) as error:
            return page_error(request,'Настройки не сохранены: '+str(error))
        target=f'/suppliers/{supplier_id}' if raw.get('return_to')=='source' else f'/suppliers/{supplier_id}/parsing'
        return RedirectResponse(target+'?saved=1',303)

    @app.post("/suppliers/{supplier_id}/data-quality-policy")
    async def supplier_data_quality_policy(request: Request,supplier_id:int):
        user=guard(request,{"ADMIN"}); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        try:
            policy={key:float(values[key]) for key in ("count_ratio_min","fill_rate_drop","fill_rate_min")}
            store.save_data_quality_policy(supplier_id,policy)
        except (ValueError,KeyError,AttributeError) as error: return page_error(request,f"Настройки качества не сохранены: {error}")
        admin_store.audit(user.id,"DATA_QUALITY_POLICY_CHANGED","supplier",supplier_id,None,policy)
        return RedirectResponse(f"/suppliers/{supplier_id}?saved=1",303)

    @app.post("/suppliers/{supplier_id}/missing-policy")
    async def supplier_missing_policy(request: Request,supplier_id:int):
        user=guard(request,{"ADMIN"}); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        try:
            policy={"warning_at":int(values["warning_at"]),"candidate_at":int(values["candidate_at"])}
            store.save_missing_policy(supplier_id,policy)
        except (ValueError,KeyError,AttributeError,TypeError) as error:
            return page_error(request,f"Политика отсутствующих товаров не сохранена: {error}")
        admin_store.audit(user.id,"MISSING_POLICY_CHANGED","supplier",supplier_id,None,policy)
        return RedirectResponse(f"/suppliers/{supplier_id}?saved=1",303)

    @app.get('/suppliers/{supplier_id}/source-canary',response_class=HTMLResponse)
    def preview_source_canary(request:Request,supplier_id:int):
        guard(request,MUTATING_ROLES)
        from ..source_runtime import runtime_enabled
        if not runtime_enabled():raise HTTPException(403,'Режим collectors не включён')
        if getattr(type(store),'read_only',False):raise HTTPException(403,'Источник доступен только для чтения')
        limit=optional_int(request.query_params.get('max_products'),'количество карточек')
        try:
            from ..source_canary import limit_value
            limit_value(limit)
            if not hasattr(queue,'preview_source_canary'):raise ValueError('Очередь не поддерживает безопасный preview canary')
            preview=queue.preview_source_canary(supplier_id,limit,request.query_params.get('collection_mode','REFRESH'))
        except (ValueError,PermissionError) as error:raise HTTPException(400,str(error))
        return templates.TemplateResponse(request,'source_canary.html',context(request,preview=preview,supplier_id=supplier_id,active='suppliers'))

    @app.post("/suppliers/{supplier_id}/start")
    async def start_now(request: Request, supplier_id: int):
        user = guard(request, MUTATING_ROLES); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        if values.get("crawl_type", "full") not in SUPPORTED_WEB_CRAWL_TYPES: raise HTTPException(400, "Можно поставить в очередь только полный сбор")
        from universal_supplier.partner_pilot import enabled,limit_value
        mode=values.get('launch_mode','full')
        if mode not in ('full','test','source','source_canary'):raise HTTPException(400,'Неизвестный режим запуска')
        if enabled() and mode!='test':raise HTTPException(403,'Разрешён только ограниченный тест Partner-ST')
        kwargs={}
        if mode=='source_canary':
            from ..source_runtime import runtime_enabled
            from ..source_canary import limit_value
            if not runtime_enabled():raise HTTPException(403,'Режим collectors не включён')
            try:
                limit=limit_value(optional_int(values.get('max_products'),'количество карточек'))
                if values.get('collection_mode') not in ('REFRESH','DISCOVERY') or values.get('resume_job_id'):raise ValueError('Нужен REFRESH или DISCOVERY; RESUME запускается из checkpoint')
                source=next((s for s in store.suppliers() if s['id']==supplier_id),None)
                if not source or not source.get('enabled'):raise ValueError('Поставщик выключен; запуск canary заблокирован. Нужно отдельное подтверждение временного включения.')
                kwargs.update(source_mode=values['collection_mode'],source_limit=limit,source_preview_sha256=values.get('source_preview_sha256',''))
            except (ValueError,PermissionError) as error:raise HTTPException(400,str(error))
        if mode=='source':
            from ..source_runtime import runtime_enabled
            if not runtime_enabled():raise HTTPException(403,'Режим collectors не включён')
            kwargs['source_mode']=values.get('collection_mode','')
            if kwargs['source_mode'] not in ('REFRESH','DISCOVERY','RESUME'):raise HTTPException(400,'Неизвестный режим collector')
            if kwargs['source_mode']=='RESUME':
                raw=values.get('resume_job_id','')
                if not raw.isascii() or not raw.isdecimal() or int(raw)<1:raise HTTPException(400,'Нужен исходный job')
                kwargs['resume_job_id']=int(raw)
            else:raise HTTPException(400,'Сначала подтвердите общий лимит и snapshot на странице подготовки сбора')
        if mode=='test':
            try:
                raw=values.get('max_products','')
                if not raw.isascii() or not raw.isdecimal():raise ValueError('Лимит должен быть целым числом от 1 до 50')
                kwargs['pilot_limit']=limit_value(int(raw))
                from universal_supplier.partner_pilot import rate_profile
                kwargs['pilot_profile']=values.get('pilot_profile','conservative')
                rate_profile(kwargs['pilot_profile'])
            except ValueError as error:raise HTTPException(400,str(error))
        try:result = queue.enqueue(supplier_id, trigger_type="manual", crawl_type="full", requested_by_user_id=user.id or None,**kwargs)
        except (ValueError,PermissionError) as error:raise HTTPException(400,str(error))
        admin_store.audit(user.id or None, "MANUAL_CRAWL_ENQUEUED", "crawl_job", result.job_id, None, {"supplier_id": supplier_id, "crawl_type": "full", "status": result.status, "deduplicated_job_id": result.deduplicated_job_id}, values.get("comment") or None, str(uuid.uuid4()))
        return RedirectResponse(f"/runs?enqueue_status={result.status}&job_id={result.job_id}", 303)

    @app.post('/suppliers/{supplier_id}/stop-source')
    async def stop_source(request:Request,supplier_id:int):
        guard(request,MUTATING_ROLES);require_trusted_origin(request)
        values=await form_values(request);check_csrf(request,values)
        try:
            raw=values.get('job_id','')
            if not raw.isascii() or not raw.isdecimal() or int(raw)<1:raise ValueError('Нужен активный job')
            queue.stop_source(supplier_id,int(raw))
        except (ValueError,PermissionError,AttributeError) as error:raise HTTPException(400,str(error))
        return RedirectResponse(f'/suppliers/{supplier_id}',303)

    @app.post('/suppliers/{supplier_id}/close-expired-job')
    async def close_expired_job(request: Request, supplier_id: int):
        user=guard(request,MUTATING_ROLES);require_trusted_origin(request)
        values=await form_values(request);check_csrf(request,values)
        if getattr(type(store),'read_only',False):raise HTTPException(403,'Источник доступен только для чтения')
        try:
            job_id=optional_int(values.get('job_id'),'Номер задания')
            if not job_id:raise ValueError('Укажите номер прерванного задания')
            queue.close_expired_manual_job(supplier_id,job_id,actor_id=user.id)
        except (ValueError,PermissionError,AttributeError) as error:raise HTTPException(400,str(error))
        return RedirectResponse(f'/suppliers/{supplier_id}',303)

    @app.post('/suppliers/{supplier_id}/stop-pilot')
    async def stop_pilot(request:Request,supplier_id:int):
        from universal_supplier.partner_pilot import enabled
        guard(request,MUTATING_ROLES);require_trusted_origin(request)
        values=await form_values(request);check_csrf(request,values)
        if not enabled():raise HTTPException(403,'Тестовый режим не включён')
        item=next((x for x in store.suppliers() if int(x['id'])==supplier_id),None)
        if not item or item.get('code')!='partner_st':raise HTTPException(403,'Только Partner-ST')
        stop_file=os.environ.get('PARTNER_PILOT_STOP_FILE','').strip()
        if not stop_file:raise HTTPException(503,'Не задан PARTNER_PILOT_STOP_FILE: остановка пилота не настроена')
        Path(stop_file).touch(exist_ok=True)
        return RedirectResponse('/runs',303)
