"""Operator panel routes: Product list, product card, exports of the list and the manual review queue.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

from ..collection_filters import select_suppliers
from ..list_query import DEFAULT_PAGE_SIZE, PAGE_SIZES, QUALITY_ISSUES, pager, position, product_scope, review_scope, with_query
from ..store import MAX_PAGE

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
        result = store.products(filters); scope = product_scope(filters)
        return templates.TemplateResponse(request, "products.html", context(request, result=result, filters=filters, options=store.filter_options(), active="products", title="Товары",
            quality_issues=QUALITY_ISSUES, has_filters=bool(scope), export_query=with_query("", scope), card_query=with_query("", scope, position(filters.page, filters.page_size)),
            pager=pager("/products", scope, page=result["page"], pages=result["pages"], page_size=result["page_size"], total=result["total"], shown=len(result["items"]))))

    @app.get("/products/{supplier_code}/{external_id}", response_class=HTMLResponse)
    def product_detail(request: Request, supplier_code: str, external_id: str):
        guard(request); item = store.product(supplier_code, external_id)
        if not item: raise HTTPException(404, "Товар не найден")
        item["history"] = store.product_history(supplier_code, external_id) if hasattr(store,"product_history") else []
        filters = filters_from_request(request)
        back = with_query("/products", product_scope(filters), position(filters.page, filters.page_size))
        return templates.TemplateResponse(request, "product_detail.html", context(request, item=item, active="products", back_url=back))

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
        """The whole filtered queue: exports have no page limit."""
        return with_review_scope(request, admin_store.review_cases)

    def with_review_scope(request: Request, read, *args, **options):
        scope = review_scope(request.query_params); optional_int(scope.get("assignee"), "исполнитель")
        try: return read(*args, **options, **scope)
        except ValueError as error: raise HTTPException(400, str(error)) from error

    def review_position(request: Request) -> dict:
        page = optional_int(request.query_params.get("page"), "страница")
        size = optional_int(request.query_params.get("page_size"), "размер страницы")
        page = 1 if page is None else page; size = DEFAULT_PAGE_SIZE if size is None else size
        if not 1 <= page <= MAX_PAGE or size not in PAGE_SIZES: raise HTTPException(400, "Некорректная страница")
        return {"page": page, "page_size": size}

    def review_url(request: Request, path: str = "/review", **extra) -> str:
        """``path`` with the filters and the page of the queue the operator came from."""
        return with_query(path, review_scope(request.query_params), position(**review_position(request)), extra)

    def review_card(request: Request, item: dict, search_results: list):
        fields = {k: v for k, v in {**review_scope(request.query_params), **position(**review_position(request))}.items() if v}
        return templates.TemplateResponse(request, "review_case.html", context(request, item=item, search_results=search_results, active="review",
            back_url=review_url(request), scope_query=review_url(request, ""), scope_fields=fields))

    @app.get("/review", response_class=HTMLResponse)
    def review(request: Request):
        guard(request); result = with_review_scope(request, admin_store.review_page, **review_position(request)); scope = review_scope(request.query_params)
        return templates.TemplateResponse(request, "review_queue.html", context(request, rows=result["items"], has_filters=bool(scope), page_size=result["page_size"],
            export_query=with_query("", scope), card_query=with_query("", scope, position(result["page"], result["page_size"])),
            pager=pager("/review", scope, page=result["page"], page_size=result["page_size"], pages=result["pages"], total=result["total"], shown=len(result["items"])), counts=admin_store.review_counts(), suppliers=select_suppliers(store), users=admin_store.list_users(), filters=request.query_params, active="review"))

    @app.get("/review/{case_id}", response_class=HTMLResponse)
    def review_case(request: Request, case_id: int):
        guard(request); item = admin_store.review_case(case_id)
        if not item: raise HTTPException(404, "Карточка проверки не найдена")
        return review_card(request, item, [])

    @app.get("/review/{case_id}/search", response_class=HTMLResponse)
    def review_search(request: Request, case_id: int):
        guard(request); item = admin_store.review_case(case_id)
        if not item: raise HTTPException(404, "Карточка проверки не найдена")
        return review_card(request, item, admin_store.search_candidates(case_id, request.query_params.get("search", "")))

    @app.post("/review/{case_id}/decision")
    async def review_decision(request: Request, case_id: int):
        user = guard(request, MUTATING_ROLES); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        if values.get("selection_mode") == "other" and not values.get("comment", "").strip():
            return page_error(request, "При выборе другого товара обязателен комментарий")
        # Before the decision: it moves the case, and a bad filter must fail before anything is written.
        saved_queue = review_url(request, saved=1); next_id = with_review_scope(request, admin_store.next_review_case, case_id)
        try: admin_store.decide(case_id, user.id, values.get("decision_class", ""), sterbrust_product_id=values.get("sterbrust_product_id") or None, parent_sterbrust_product_id=values.get("parent_sterbrust_product_id") or None, comment=values.get("comment", ""))
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        return RedirectResponse(review_url(request, f"/review/{next_id}", saved=1) if next_id else saved_queue, 303)

    @app.post("/review/{case_id}/reject")
    async def reject_candidate(request: Request, case_id: int):
        user = guard(request, MUTATING_ROLES); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        target = review_url(request, f"/review/{case_id}", rejected=1)
        try: admin_store.reject_candidate(case_id, user.id, values.get("sterbrust_product_id", ""), values.get("comment", ""))
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        return RedirectResponse(target, 303)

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
        skipped = 0; review_url(request)  # a bad page or filter fails before anything is written
        try:
            if action == "assign":
                admin_store.assign(case_ids, optional_int(values.get("assigned_to_user_id"), "исполнитель"), user.id)
            else:
                skipped = int((admin_store.bulk_update(case_ids, action, user.id, values.get("comment", "")) or {}).get("skipped_resolved", 0))
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        return RedirectResponse(review_url(request, bulk_saved=1, skipped_resolved=skipped or None), 303)

    ctx.filtered_review_cases = filtered_review_cases
