"""Operator panel routes: pilot of automatic matching for one supplier (ADR-034).

Everyone who sees suppliers may look.  Only an administrator changes the list or ends the pilot.
"""
from __future__ import annotations

from urllib.parse import parse_qs

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from universal_supplier.matching_pilot import MAX_PRODUCTS, PilotRefused, PilotStore

from ..web import require_trusted_origin


async def form_lists(request: Request) -> dict[str, list[str]]:
    """Every value of the form: the page sends one ``product`` per ticked row."""
    return parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True)


def register(app, ctx) -> None:
    def pilots() -> PilotStore:
        if getattr(type(ctx.store), "read_only", False) or not hasattr(ctx.store, "_connect"):
            raise HTTPException(404, "Проба сопоставления здесь недоступна")
        return PilotStore(ctx.store._connect)

    @app.get("/suppliers/{supplier_id}/matching-pilot", response_class=HTMLResponse)
    def matching_pilot_page(request: Request, supplier_id: int):
        user = ctx.guard(request)
        store = pilots()
        item = next((row for row in ctx.store.suppliers() if int(row["id"]) == supplier_id), None)
        if not item:
            raise HTTPException(404, "Поставщик не найден")
        return ctx.templates.TemplateResponse(request, "matching_pilot.html", ctx.context(
            request, title="Проба сопоставления", active="suppliers", item=item, pilot=store.view(supplier_id),
            max_products=MAX_PRODUCTS, can_change=user.role == "ADMIN"))

    @app.post("/suppliers/{supplier_id}/matching-pilot")
    def matching_pilot_save(request: Request, supplier_id: int, values: dict[str, list[str]] = Depends(form_lists)):
        user = ctx.guard(request, {"ADMIN"})
        require_trusted_origin(request)
        one = {key: items[-1] for key, items in values.items() if items}
        ctx.check_csrf(request, one)
        action = one.get("action", "")
        if action not in {"pilot", "full"}:
            return ctx.page_error(request, "Неизвестное действие.")
        if action == "full" and one.get("confirm") != "true":
            return ctx.page_error(request, "Подтвердите снятие ограничения.")
        revision = one.get("revision", "")
        if not revision.isdecimal():
            return ctx.page_error(request, "Обновите страницу и повторите.")
        products = [*values.get("product", []), *one.get("more", "").splitlines()]
        try:
            pilots().save(supplier_id, active=action == "pilot", products=products, revision=int(revision), user_id=user.id or None)
        except PilotRefused as error:
            return ctx.page_error(request, str(error), status_code=409)
        return RedirectResponse(f"/suppliers/{supplier_id}/matching-pilot?saved=1", 303)
