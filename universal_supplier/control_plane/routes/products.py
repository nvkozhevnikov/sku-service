"""Operator panel routes: Product list, product card, exports of the list and the manual review queue.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

from ..collection_filters import select_suppliers

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from universal_supplier.stage6e import csv_chunks, product_workbook, safe_export_filename
from ..web import (
    filters_from_request,
    form_values,
    is_id,
    MUTATING_ROLES,
    optional_int,
    require_trusted_origin,
)


def register(app, ctx) -> None:
    admin_store = ctx.admin_store
    check_csrf = ctx.check_csrf
    context = ctx.context
    guard = ctx.guard
    page_error = ctx.page_error
    store = ctx.store
    templates = ctx.templates

    @app.get("/products", response_class=HTMLResponse)
    def products(request: Request):
        guard(request); filters = filters_from_request(request)
        return templates.TemplateResponse(request, "products.html", context(request, result=store.products(filters), filters=filters, options=store.filter_options(), active="products", title="Товары"))

    @app.get("/products/{supplier_code}/{external_id}", response_class=HTMLResponse)
    def product_detail(request: Request, supplier_code: str, external_id: str):
        guard(request); item = store.product(supplier_code, external_id)
        if not item: raise HTTPException(404, "Товар не найден")
        item["history"] = store.product_history(supplier_code, external_id) if hasattr(store,"product_history") else []
        return templates.TemplateResponse(request, "product_detail.html", context(request, item=item, active="products"))

    @app.get("/products/export.csv")
    def products_csv(request: Request):
        user=guard(request); filters=filters_from_request(request); total=store.products(filters)["total"]
        rows=store.iter_export_rows(filters) if hasattr(store,"iter_export_rows") else store.export_rows(filters)
        admin_store.audit(user.id or None,"EXPORT_CREATED","products","csv",None,{"rows":total,"filters":dict(request.query_params),"streamed":True})
        return StreamingResponse(csv_chunks(rows),media_type="text/csv; charset=utf-8",headers={"Content-Disposition":f'attachment; filename="{safe_export_filename("products","csv",filters.supplier)}"'})

    @app.get("/products/export.xlsx")
    def products_xlsx(request: Request):
        user=guard(request); filters=filters_from_request(request); total=store.products(filters)["total"]
        rows=store.iter_export_rows(filters) if hasattr(store,"iter_export_rows") else store.export_rows(filters)
        if hasattr(store,"iter_export_detail"):
            details={kind:store.iter_export_detail(filters,kind) for kind in ("properties","images","documents","relations","matches","decisions")}
        else:
            materialized=list(rows); rows=materialized
            details=store.export_details([int(row["source_product_id"]) for row in materialized if is_id(row.get("source_product_id",""))])
        admin_store.audit(user.id or None,"EXPORT_CREATED","products","xlsx",None,{"rows":total,"filters":dict(request.query_params),"write_only":True,"chunk_size":500})
        return Response(product_workbook(rows,details),media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",headers={"Content-Disposition":f'attachment; filename="{safe_export_filename("products","xlsx",filters.supplier)}"'})

    def filtered_review_cases(request: Request):
        q = request.query_params; optional_int(q.get("assignee"), "исполнитель")
        try: return admin_store.review_cases(status=q.get("status", ""), supplier=q.get("supplier", ""), decision=q.get("decision", ""), assignee=q.get("assignee", ""), brand=q.get("brand", ""), category=q.get("category", ""), opened_from=q.get("opened_from", ""), opened_to=q.get("opened_to", ""))
        except ValueError as error: raise HTTPException(400, str(error)) from error

    @app.get("/review", response_class=HTMLResponse)
    def review(request: Request):
        guard(request); rows = filtered_review_cases(request)
        return templates.TemplateResponse(request, "review_queue.html", context(request, rows=rows, counts=admin_store.review_counts(), suppliers=select_suppliers(store), users=admin_store.list_users(), filters=request.query_params, active="review"))

    @app.get("/review/{case_id}", response_class=HTMLResponse)
    def review_case(request: Request, case_id: int):
        guard(request); item = admin_store.review_case(case_id)
        if not item: raise HTTPException(404, "Карточка проверки не найдена")
        return templates.TemplateResponse(request, "review_case.html", context(request, item=item, search_results=[], active="review"))

    @app.get("/review/{case_id}/search", response_class=HTMLResponse)
    def review_search(request: Request, case_id: int):
        guard(request); item = admin_store.review_case(case_id)
        if not item: raise HTTPException(404, "Карточка проверки не найдена")
        return templates.TemplateResponse(request, "review_case.html", context(request, item=item, search_results=admin_store.search_candidates(case_id, request.query_params.get("search", "")), active="review"))

    @app.post("/review/{case_id}/decision")
    async def review_decision(request: Request, case_id: int):
        user = guard(request, MUTATING_ROLES); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        if values.get("selection_mode") == "other" and not values.get("comment", "").strip():
            return page_error(request, "При выборе другого товара обязателен комментарий")
        try: admin_store.decide(case_id, user.id, values.get("decision_class", ""), sterbrust_product_id=values.get("sterbrust_product_id") or None, parent_sterbrust_product_id=values.get("parent_sterbrust_product_id") or None, comment=values.get("comment", ""))
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        next_rows = [row for row in admin_store.review_cases(limit=200)
                     if int(row["id"]) != case_id and row.get("lifecycle_status") in {"OPEN", "ASSIGNED", "REOPENED_SOURCE_CHANGED"}]
        target = f"/review/{next_rows[0]['id']}?saved=1" if next_rows else "/review?saved=1"
        return RedirectResponse(target, 303)

    @app.post("/review/{case_id}/reject")
    async def reject_candidate(request: Request, case_id: int):
        user = guard(request, MUTATING_ROLES); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        try: admin_store.reject_candidate(case_id, user.id, values.get("sterbrust_product_id", ""), values.get("comment", ""))
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        return RedirectResponse(f"/review/{case_id}?rejected=1", 303)

    @app.post("/review/bulk/assign")
    async def bulk_assign(request: Request):
        user = guard(request, MUTATING_ROLES); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        case_ids = [int(x) for x in values.get("case_ids", "").split(",") if is_id(x)]
        try: admin_store.assign(case_ids, optional_int(values.get("assigned_to_user_id"), "исполнитель"), user.id)
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        return RedirectResponse("/review?bulk_saved=1", 303)

    @app.post("/review/bulk")
    async def safe_bulk(request: Request):
        user = guard(request, MUTATING_ROLES); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        case_ids = [int(value) for key, value in values.items() if key.startswith("case_") and is_id(value)]
        if not case_ids: return page_error(request, "Выберите хотя бы одну карточку")
        action = values.get("bulk_action", "")
        skipped = 0
        try:
            if action == "assign":
                admin_store.assign(case_ids, optional_int(values.get("assigned_to_user_id"), "исполнитель"), user.id)
            else:
                skipped = int((admin_store.bulk_update(case_ids, action, user.id, values.get("comment", "")) or {}).get("skipped_resolved", 0))
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        return RedirectResponse(f"/review?bulk_saved=1&skipped_resolved={skipped}" if skipped else "/review?bulk_saved=1", 303)

    ctx.filtered_review_cases = filtered_review_cases
