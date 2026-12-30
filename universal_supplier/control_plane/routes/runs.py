"""Operator panel routes: Collection runs and job/run progress API.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

from datetime import datetime
from urllib.parse import urlencode
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from ..collection_diagnostics import DOMAIN_FAILURES, QUALITY_REASONS, journal_rows, stop_summary
from ..collection_filters import COLLECTION_STATUSES, RUN_PAGE_SIZE, date_key, run_status, select_suppliers, supplier_filter
from ..list_query import with_query
from ..presentation import run_collection_progress
from ..web import is_id, MUTATING_ROLES, safe_http_url


def register(app, ctx) -> None:
    context = ctx.context
    guard = ctx.guard
    queue = ctx.queue
    signer = ctx.signer
    store = ctx.store
    templates = ctx.templates

    @app.get("/runs", response_class=HTMLResponse)
    def runs(request: Request):
        guard(request)
        query = request.query_params
        legacy_status = query.get("job_status")
        requested_order = query.get("order")
        saved_order = request.cookies.get("runs_order")
        order = requested_order if requested_order in ("oldest", "newest") else (
            saved_order if saved_order in ("oldest", "newest") else "oldest"
        )
        status = query.get("status", "")
        status = status if status in COLLECTION_STATUSES else ""
        supplier = supplier_filter(query.get("supplier"))
        raw_page = query.get("page", "")
        page = int(raw_page) if raw_page.isascii() and raw_page.isdecimal() and len(raw_page) <= 5 else 1
        page = max(1, page)
        offset = (page - 1) * RUN_PAGE_SIZE
        job_id = query.get("job_id")
        job_id = job_id if is_id(job_id) else None
        if legacy_status in ("queued", "running") and "status" not in query:
            rows = store.runs(job_status=legacy_status)
            rows.sort(key=lambda row: date_key(row.get("started_at") or row.get("created_at")),
                      reverse=order == "newest")
            status = legacy_status
            page = 1
            offset, total, has_next = 0, len(rows), False
        elif not getattr(type(store), "read_only", False) and callable(getattr(type(store), "filtered_runs", None)):
            rows = store.filtered_runs(status=status, supplier=supplier, oldest=order == "oldest",
                                       limit=RUN_PAGE_SIZE, offset=offset)
            total = store.filtered_runs_total(status=status, supplier=supplier)
            has_next = total > offset + RUN_PAGE_SIZE
        else:
            rows = [row for row in store.runs()
                    if (not status or status == run_status(row))
                    and (not supplier or supplier == row.get("supplier_code"))]
            rows.sort(key=lambda row: date_key(row.get("started_at") or row.get("created_at")),
                      reverse=order == "newest")
            total = len(rows)
            has_next = total > offset + RUN_PAGE_SIZE
            rows = rows[offset:offset + RUN_PAGE_SIZE]
        selection = {"status": status, "supplier": supplier, "order": order}
        if job_id:
            selection["job_id"] = job_id

        def page_url(number):
            return "/runs?" + urlencode({**selection, "page": number})

        response = templates.TemplateResponse(request, "runs.html", context(
            request, runs=rows, active="runs", job_id=job_id, run_filters=selection,
            collection_statuses=COLLECTION_STATUSES, supplier_options=select_suppliers(store),
            page=page, previous_page=page_url(page - 1) if page > 1 else None,
            next_page=page_url(page + 1) if has_next else None,
            export_query=with_query("", {"status": status, "supplier": supplier, "order": order}),
            total=total, first_row=offset + 1 if rows else 0, last_row=offset + len(rows) if rows else 0))
        if requested_order in ("oldest", "newest"):
            response.set_cookie("runs_order", order, max_age=31536000, httponly=True,
                                secure=request.url.scheme == "https", samesite="lax", path="/runs")
        return response

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_detail(request: Request, run_id: int, journal_page: int = 1, redirect_page: int = 1):
        from ..manual_collection import ManualRequest, TERMINAL, enabled as manual_enabled, resume_time_suggestion
        from ..presentation import MANUAL_RESUME_BLOCKERS
        from ..source_runtime import runtime_enabled
        from ..transport_diagnostics import safe_message
        user = guard(request); item = store.run(run_id)
        if not item: raise HTTPException(404, "Запуск не найден")
        parent_id = item.get('manual_job_id')
        if not parent_id and request.query_params.get('check_source_resume')=='1' and (item.get('metadata') or {}).get('source_runtime'):
            from copy import deepcopy
            item=deepcopy(item)
            try:
                queue.source_resume_status(item['metadata']['job_id'])
                item['metadata']['source_runtime']['resume_available']=True
                item['metadata']['source_runtime']['resume_check']='SQL и checkpoint сверены; повторная сверка перед enqueue'
            except (ValueError,PermissionError,KeyError,AttributeError) as error:
                item['metadata']['source_runtime']['resume_available']=False
                item['metadata']['source_runtime']['resume_check']='Продолжение заблокировано: '+str(error)
        metadata = item.get('metadata') or {}
        runtime = metadata.get('source_runtime') or {}
        manual_resume_available = None
        manual_resume_blocker = None
        manual_resume_time = None
        if (parent_id and item.get('latest_supplier_job_id', parent_id) == parent_id
                and item['status'] in TERMINAL and user.role in MUTATING_ROLES
                and not getattr(type(store), 'read_only', False) and manual_enabled() and runtime_enabled()):
            remaining = runtime.get('remaining') or runtime.get('discovery_remaining') or runtime.get('resume_available')
            retry_network = (item['status'] == 'partial' and runtime.get('remaining') == 0
                             and not runtime.get('termination_reason')
                             and bool(runtime.get('deferred_cards', runtime.get('deferred'))))
            if remaining or retry_network:
                approval = ManualRequest(user, signer.secret.decode('utf-8'), '', '', -1, 'RESUME',
                                         retry_network=not remaining)
                try:
                    queue.manual_resume_status(item['supplier_id'], parent_id, approval)
                except Exception as error:
                    code = str(error) if isinstance(error, (ValueError, PermissionError)) else ''
                    manual_resume_blocker = MANUAL_RESUME_BLOCKERS.get(
                        code, 'Не удалось подтвердить сохранённую очередь. Обновите страницу или обратитесь к администратору.')
                else:
                    manual_resume_available = 'retry_network' if approval.retry_network else 'continue'
                    if manual_resume_available=='continue' and user.role=='ADMIN':
                        started,finished=item.get('started_at'),item.get('finished_at')
                        elapsed=(finished-started).total_seconds() if isinstance(started,datetime) and isinstance(finished,datetime) else None
                        manual_resume_time=resume_time_suggestion(runtime,elapsed)
        rows = list(journal_rows(item, runtime))
        page_size = 50
        pages = max(1, (len(rows) + page_size - 1) // page_size)
        page = min(max(1, journal_page), pages)
        offset = (page - 1) * page_size
        issues = rows[offset:offset + page_size]
        for issue in issues:
            issue['url'] = safe_http_url(safe_message(issue.get('url') or ''))
            issue['linked_id'] = issue.get('linked_id') if is_id(issue.get('linked_id')) else None
        from ..redirect_report import OUTCOMES
        report = runtime.get('redirects') or {}
        chosen = request.query_params.get('redirects') if request.query_params.get('redirects') in OUTCOMES else ''
        found = [row for row in report.get('items') or () if not chosen or row.get('outcome') == chosen]
        redirect_pages = max(1, (len(found) + page_size - 1) // page_size)
        redirect_page = min(max(1, redirect_page), redirect_pages)
        return templates.TemplateResponse(request, "run_detail.html",
            context(request, item=item, redirect_outcomes=OUTCOMES, redirect_filter=chosen,
                    redirect_rows=found[(redirect_page - 1) * page_size:redirect_page * page_size],
                    redirect_page=redirect_page, redirect_pages=redirect_pages,
                    redirect_present={row.get('outcome'): True for row in report.get('items') or ()},
                    redirect_query=f'&redirects={chosen}' if chosen else '',
                    domain_failures=DOMAIN_FAILURES, quality_reasons=QUALITY_REASONS, active="runs", collection_progress=run_collection_progress(metadata),
                    collection_issues=issues, collection_issues_total=len(rows), journal_page=page,
                    journal_pages=pages, journal_offset=offset,
                    collection_stop=stop_summary(item, runtime, manual_resume_available=='continue', manual_resume_blocker),
                    manual_resume_available=manual_resume_available, manual_resume_blocker=manual_resume_blocker,
                    manual_resume_time=manual_resume_time))

    def progress_response(item):
        if item is None:raise HTTPException(404, "Запуск не найден")
        allowed={"run_id","supplier_name","run_status","job_status","phase","phase_label_ru","status",
                 "total","processed","succeeded","errors","percent","saved_percent","deferred","durable_progress","rate_per_second",
                 "matching_conflicts","other_card_issues",
                 "eta_seconds","eta_human_ru","elapsed_seconds","fetch_elapsed_seconds","updated_at"}
        return JSONResponse({key:value for key,value in item.items() if key in allowed},headers={'Cache-Control':'no-store'})

    @app.get("/api/jobs/{job_id}/progress")
    def job_progress(request: Request,job_id: int):
        guard(request)
        return progress_response(store.job_progress(job_id) if hasattr(store,'job_progress') else None)

    @app.get("/api/runs/{run_id}/progress")
    def run_progress(request: Request, run_id: int):
        guard(request)
        item = store.run_progress(run_id) if hasattr(store, "run_progress") else None
        return progress_response(item)
