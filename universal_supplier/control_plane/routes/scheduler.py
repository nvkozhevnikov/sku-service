"""Operator panel routes: Scheduler page, host approval and schedule saving.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from ..rate_control import DomainRatePolicy
from ..scheduler import controls_to_schedule, schedule_to_controls, validate_schedule
from ..web import form_values, require_trusted_origin, SUPPORTED_WEB_CRAWL_TYPES


def register(app, ctx) -> None:
    admin_store = ctx.admin_store
    check_csrf = ctx.check_csrf
    context = ctx.context
    guard = ctx.guard
    page_error = ctx.page_error
    store = ctx.store
    templates = ctx.templates

    def scheduler_sources():
        if not getattr(type(store), "read_only", False) and callable(getattr(type(store), "scheduler_suppliers", None)):
            return store.scheduler_suppliers()
        return store.suppliers()

    @app.get("/scheduler", response_class=HTMLResponse)
    def scheduler_page(request: Request):
        guard(request)
        advanced = request.query_params.get("advanced") == "1"
        suppliers = scheduler_sources()
        for supplier in suppliers: supplier["schedule_controls"] = schedule_to_controls(supplier.get("cron_expression"))
        return templates.TemplateResponse(request, "scheduler.html", context(request, suppliers=suppliers, active="scheduler", advanced=advanced, saved=request.query_params.get("saved")))

    @app.post('/suppliers/{supplier_id}/parsing/approve-host')
    async def parsing_host_approval(request: Request,supplier_id: int):
        user=guard(request,{'ADMIN'});require_trusted_origin(request)
        raw=await form_values(request);check_csrf(request,raw)
        if getattr(store,'read_only',False) or not hasattr(store,'approve_parsing_host'):raise HTTPException(403,'Read-only источник')
        try:store.approve_parsing_host(supplier_id,int(raw['revision']),raw['policy_sha256'],user.id or None)
        except (KeyError,ValueError) as error:return page_error(request,'Профиль не утверждён: '+str(error))
        target=f'/suppliers/{supplier_id}' if raw.get('return_to')=='source' else f'/suppliers/{supplier_id}/parsing'
        return RedirectResponse(target+'?host_saved=1',303)

    @app.post("/scheduler/{supplier_id}")
    async def scheduler_save(request: Request, supplier_id: int):
        user = guard(request, {"ADMIN"}); require_trusted_origin(request); raw = await form_values(request); check_csrf(request, raw)
        try:
            timezone_name = raw.get("timezone") or "UTC"; enabled = raw.get("enabled") == "true"
            weekdays = [value for key,value in raw.items() if key.startswith("weekday_")]
            expression = controls_to_schedule(raw.get("schedule_mode","custom"), raw.get("schedule_time","02:00"), weekdays, raw.get("cron_expression", ""))
            if raw.get("crawl_type", "full") not in SUPPORTED_WEB_CRAWL_TYPES: raise ValueError("доступен только полный сбор")
            if enabled: validate_schedule(expression, timezone_name)
            values = {"enabled":enabled,"cron_expression":expression,"timezone":timezone_name,"crawl_type":"full",
                "max_concurrency":int(raw.get("max_concurrency","1")),"min_request_interval_seconds":float(raw.get("min_request_interval_seconds","0.2")),
                "jitter_min_seconds":float(raw.get("jitter_min_seconds","0")),"jitter_max_seconds":float(raw.get("jitter_max_seconds","0.1")),
                "request_timeout_seconds":float(raw.get("request_timeout_seconds","40")),"max_attempts":int(raw.get("max_attempts","3")),
                "backoff_base_seconds":float(raw.get("backoff_base_seconds","0.5")),"backoff_max_seconds":float(raw.get("backoff_max_seconds","8")),
                "respect_retry_after":raw.get("respect_retry_after","true")=="true","consecutive_error_threshold":int(raw.get("consecutive_error_threshold","5")),
                "cooldown_seconds":float(raw.get("cooldown_seconds","30")),"max_run_duration_seconds":float(raw.get("max_run_duration_seconds","7200"))}
            from ..source_jobs import SOURCES
            source=next((r for r in scheduler_sources() if r['id']==supplier_id),None)
            if source and source['code'] in SOURCES:
                if not raw.get('min_request_interval_seconds'):raise HTTPException(400,'Укажите интервал утверждённой host policy')
                from ..host_fetch import compile_policy
                from ..source_discovery import HOSTS
                try:compile_policy(source['code'],source.get('base_url') or 'https://'+HOSTS[source['code']],values,approval=(source.get('crawl_settings') or {}).get('host_policy_approval'))
                except PermissionError as error:raise ValueError('Профиль host не утверждён: '+str(error))
            DomainRatePolicy.from_mapping(values)
        except (TypeError, ValueError) as error:
            suppliers = scheduler_sources()
            for supplier in suppliers: supplier["schedule_controls"] = schedule_to_controls(supplier.get("cron_expression"))
            return templates.TemplateResponse(request, "scheduler.html", context(request, suppliers=suppliers, active="scheduler", advanced=True, validation_error=f"Настройки не сохранены: {error}"), status_code=400)
        store.save_schedule(supplier_id, values); admin_store.audit(user.id, "SCHEDULE_CHANGED", "supplier_schedule", supplier_id, None, values)
        return RedirectResponse("/scheduler?saved=1", 303)
