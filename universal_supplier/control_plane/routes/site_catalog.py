"""Operator panel routes: refresh of the product registry from the site («Каталог сайта»).

The site is only read.  Permissions: catalog.read (GET), supplier.manage (read, cancel), administrator (load).
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from universal_supplier.site_catalog.registry import COMPARED
from universal_supplier.site_catalog.service import MAX_AGE_HOURS, STAGE_LABELS, schedule_enabled
from universal_supplier.site_catalog.store import RefreshBusy, RefreshRefused

from ..access_policy import allowed
from ..web import MUTATING_ROLES, form_dependency, require_trusted_origin


def register(app, ctx) -> None:
    def service():
        value = getattr(ctx, "site_catalog_service", None)
        if value is None:
            raise HTTPException(404, "Раздел «Каталог сайта» выключен")
        return value

    def writer(request: Request, values: dict, roles=MUTATING_ROLES):
        user = ctx.guard(request, roles)
        require_trusted_origin(request)
        ctx.check_csrf(request, values)
        return user

    @app.get("/site-catalog", response_class=HTMLResponse)
    def site_catalog_page(request: Request):
        user = ctx.guard(request)
        store = service().store
        runs = store.runs()
        return ctx.templates.TemplateResponse(request, "site_catalog.html", ctx.context(
            request, title="Каталог сайта", active="site_catalog", summary=store.summary(), runs=runs, run=runs[0] if runs else None,
            stage_labels=STAGE_LABELS, field_labels=dict(COMPARED), schedule=schedule_enabled(), max_age=MAX_AGE_HOURS,
            can_read=user.role in MUTATING_ROLES and allowed(user, "supplier.manage"), can_apply=user.role == "ADMIN"))

    @app.post("/site-catalog/read")
    def site_catalog_read(request: Request, values: dict[str, str] = Depends(form_dependency)):
        user = writer(request, values)
        try:
            run_id = service().start_read(user.id)
        except RefreshBusy as error:
            return ctx.page_error(request, str(error), status_code=409)
        ctx.admin_store.audit(user.id, "SITE_CATALOG_READ_STARTED", "site_catalog", run_id, None, None)
        return RedirectResponse("/site-catalog", 303)

    @app.post("/site-catalog/{run_id}/cancel")
    def site_catalog_cancel(request: Request, run_id: int, values: dict[str, str] = Depends(form_dependency)):
        user = writer(request, values)
        if not service().cancel(run_id):
            return ctx.page_error(request, "Этот снимок уже нельзя отменить.", status_code=409)
        ctx.admin_store.audit(user.id, "SITE_CATALOG_CANCELLED", "site_catalog", run_id, None, None)
        return RedirectResponse("/site-catalog", 303)

    @app.post("/site-catalog/{run_id}/load")
    def site_catalog_apply(request: Request, run_id: int, values: dict[str, str] = Depends(form_dependency)):
        user = writer(request, values, {"ADMIN"})
        if values.get("confirm") != "true":
            return ctx.page_error(request, "Подтвердите загрузку каталога.")
        try:
            service().start_apply(run_id)
        except (RefreshBusy, RefreshRefused) as error:
            return ctx.page_error(request, str(error), status_code=409)
        ctx.admin_store.audit(user.id, "SITE_CATALOG_APPLY_STARTED", "site_catalog", run_id, None, None)
        return RedirectResponse("/site-catalog", 303)
