"""Pages «Публикации → Цены» (ТЗ E2.1 §3, §8).  The panel saves settings and queues work; it holds no webhook and sends nothing to the site.

Who may open a page or press a button is decided by ``access_policy.request_permission`` in the engine middleware;
``may`` only hides buttons a user cannot use.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from ..domain.thresholds import DEFAULT
from ..prices import codes, export
from ..prices.model import REGIONAL_GROUPS
from ..prices.store import ROW_FILTERS, PriceStageError

PAGE = 100
MODES = {"external": "Внешний импорт", "preview": "Предпросмотр", "rest_manual": "REST вручную", "rest_auto": "REST авто", "stopped": "Стоп"}
OWNERS = {"external": "EXTERNAL — пишет прежний импорт", "sku_rest": "SKU_REST — пишет SKU", "hold": "HOLD — не определён"}
PRICE_TYPES = {"RRP": "РРЦ", "retail": "розница", "wholesale": "опт", "dealer": "дилерская", "promo": "акция"}
SCHEDULES = {"off": "нет", "daily": "каждый день (МСК)", "after_success": "после успешного сбора или прайса"}
PLAN_STATUS = {"in_review": "ждёт решения", "approved": "подтверждён, в очереди", "applying": "записывается", "verified": "записан и проверен",
               "partially_failed": "выполнен не полностью", "failed": "не выполнен", "cancelled": "отменён"}
JOB_STATUS = {"queued": "в очереди", "running": "выполняется", "succeeded": "выполнено", "failed": "ошибка", "cancelled": "отменено", "interrupted": "прервано"}
RUN_STATUS = {"running": "выполняется", "succeeded": "успешно", "partially_failed": "частично", "failed": "не выполнен"}
# Suggestions of the ТЗ, shown in an empty form and saved only when the administrator saves the form.
SUGGESTED = {"freshness_hours": 48, "review_change_pct": 15, "max_changed_share": 50, "max_rows_drop_share": 30, "max_items_per_run": 200, "plan_ttl_minutes": 60}


def _number(values, name: str, label: str) -> Decimal | None:
    raw = values.get(name, "").strip().replace(",", ".").replace(" ", "")
    if not raw:
        return None
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise PriceStageError(f"{label}: нужно число") from None
    if not number.is_finite():
        raise PriceStageError(f"{label}: нужно число")
    return number


def _bounded(values, name: str, label: str, low, high, *, whole: bool = False, required: bool = False):
    number = _number(values, name, label)
    if number is None:
        if required:
            raise PriceStageError(f"{label}: заполните поле")
        return None
    if not low <= number <= high or (whole and number != int(number)):
        raise PriceStageError(f"{label}: от {low} до {high}{', целое' if whole else ''}")
    return int(number) if whole else number


def _choice(values, name: str, label: str, allowed) -> str:
    value = values.get(name, "")
    if value not in allowed:
        raise PriceStageError(f"{label}: выберите значение из списка")
    return value


def settings_from_form(values, *, supplier: bool) -> dict:
    share = {name: _bounded(values, name, label, Decimal("0.01"), 100) for name, label in (
        ("max_changed_share", "Доля массовых изменений, %"), ("max_rows_drop_share", "Падение числа строк, %"))}
    time_text = values.get("schedule_time", "").strip()
    if time_text and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time_text):
        raise PriceStageError("Время расписания: ЧЧ:ММ")
    result = {
        "title": values.get("title", "").strip()[:200], "mode": _choice(values, "mode", "Режим", MODES),
        "allow_partial": values.get("allow_partial") == "1", "min_change_pct": _bounded(values, "min_change_pct", "Игнорировать изменения меньше, %", 0, 100, required=True),
        "freshness_hours": _bounded(values, "freshness_hours", "Срок свежести, часов", 1, 8760, whole=True),
        "review_change_pct": _bounded(values, "review_change_pct", "Порог отдельного подтверждения, %", Decimal("0.001"), 999),
        "max_changed_share": None if share["max_changed_share"] is None else share["max_changed_share"] / 100,
        "max_rows_drop_share": None if share["max_rows_drop_share"] is None else share["max_rows_drop_share"] / 100,
        "max_items_per_run": _bounded(values, "max_items_per_run", "Записей за запуск", 1, 5000, whole=True),
        "plan_ttl_minutes": _bounded(values, "plan_ttl_minutes", "Срок плана, минут", 5, 1440, whole=True),
        "schedule_kind": _choice(values, "schedule_kind", "Расписание", SCHEDULES), "schedule_time": time_text or None,
        "regional_groups": [group for group in REGIONAL_GROUPS if values.get(f"regional_{group}") == "1"],
        "create_first_price": values.get("create_first_price") == "1"}
    if result["schedule_kind"] == "daily" and not time_text:
        raise PriceStageError("Время расписания: заполните поле")
    if supplier:                                 # a price list is already converted, taxed and rounded by its own module
        result |= {"price_type": _choice(values, "price_type", "Нужный тип цены", ("RRP", "retail")), "allow_fx": values.get("allow_fx") == "1",
                   "markup": _bounded(values, "markup", "Коэффициент", Decimal("0.01"), 100, required=True),
                   "vat_rate": _bounded(values, "vat_rate", "Ставка НДС, %", 0, 100, required=True) / 100,
                   "rounding": _bounded(values, "rounding", "Округление, ₽", Decimal("0.01"), 1000, required=True),
                   "max_fx_age_days": _bounded(values, "max_fx_age_days", "Возраст курса, дней", 0, 30, whole=True, required=True)}
    else:
        source_type = values.get("source_price_type", "")
        if source_type and source_type not in PRICE_TYPES:
            raise PriceStageError("Тип цены источника: выберите значение из списка")
        result |= {"source_price_type": source_type or None, "source_vat_included": {"yes": True, "no": False}.get(values.get("source_vat_included", ""))}
    return result


def register(app, ctx, switches) -> None:
    from universal_supplier.control_plane.access_policy import allowed
    from universal_supplier.control_plane.web import form_values, require_trusted_origin

    templates, guard, check_csrf, context = ctx.templates, ctx.guard, ctx.check_csrf, ctx.context
    roles = {"ADMIN", "OPERATOR", "VIEWER"}      # unknown roles stay out; the permission is checked by the middleware

    def store():
        value = getattr(app.state, "price_store", None)
        if value is None:
            raise HTTPException(503, "Раздел цен недоступен: нет подключения к PostgreSQL")
        return value

    def view(request, name, user, *, status_code=200, **values):
        may = {key: allowed(user, f"publisher.{name}") for key, name in (
            ("draft", "draft"), ("approve", "approve"), ("revert", "revert"), ("manage", "rules.manage"), ("auto", "standing_rules.manage"))}
        may["match"] = allowed(user, "matching.read")
        return templates.TemplateResponse(request, name, context(
            request, active="publisher_prices", may=may, codes=codes, modes=MODES, owners=OWNERS, price_types=PRICE_TYPES, regional_names=REGIONAL_GROUPS, schedules=SCHEDULES,
            plan_status=PLAN_STATUS, job_status=JOB_STATUS, run_status=RUN_STATUS, first_run=DEFAULT.first_run_items,
            notice=request.query_params.get("notice", ""), **values), status_code=status_code)

    async def act(request: Request, action, url):
        """One POST: origin, CSRF, the action, a redirect.  A refusal is shown as text on its own page."""
        user = guard(request, roles)
        require_trusted_origin(request)
        values = await form_values(request)
        check_csrf(request, values)
        try:
            result = await run_in_threadpool(action, user, values)
        except PriceStageError as error:
            return view(request, "publisher_prices_refused.html", user, status_code=409, title="Действие не выполнено", message=str(error),
                        back=url if isinstance(url, str) else "/publisher/prices")
        return RedirectResponse(url if isinstance(url, str) else url(result), 303)

    # ---- pages
    @app.get("/publisher/prices", response_class=HTMLResponse)
    def prices_page(request: Request):
        user = guard(request, roles)
        data = store().overview()
        return view(request, "publisher_prices.html", user, title="Цены на сайте", data=data, locks=store().locks(), candidates=store().scopes_without_rule(),
                    write_on=bool(data["worker"]["info"].get("write")))

    @app.get("/publisher/prices/rules/{rule_id}", response_class=HTMLResponse)
    def rule_page(request: Request, rule_id: int):
        user = guard(request, roles)
        data = store().rule(rule_id)
        if data is None:
            raise HTTPException(404, "Профиль не найден")
        return view(request, "publisher_price_rule.html", user, title=data["rule"].title, data=data, rule=data["rule"], row=data["row"], suggested=SUGGESTED,
                    match_url=match_url(data["rule"]))

    def match_url(rule) -> str:
        return "/review" if rule.is_supplier else f"/prices/{rule.code}"

    def filters_of(request: Request) -> dict:
        return {name: request.query_params.get(name, "").strip()[:200] for name in (*ROW_FILTERS, "q") if request.query_params.get(name, "").strip()}

    @app.get("/publisher/prices/plans/{plan_id}", response_class=HTMLResponse)
    def plan_page(request: Request, plan_id: int):
        user = guard(request, roles)
        plan = store().plan(plan_id)
        if plan is None:
            raise HTTPException(404, "План не найден")
        if plan["kind"] == "revert":
            return view(request, "publisher_price_run.html", user, title=f"Откат: план №{plan_id}", plan=plan, run=plan["run"], items=store().items(plan_id),
                        journal=store().journal(plan["run"]["id"]) if plan["run"] else [])
        filters = filters_of(request)
        page = min(max(int(p), 1), 100000) if (p := request.query_params.get("page", "1")).isdigit() else 1
        rows, total = store().plan_rows(plan_id, filters, limit=PAGE, offset=(page - 1) * PAGE)

        def link(**change) -> str:
            merged = {k: v for k, v in {**filters, **change}.items() if v}
            return f"/publisher/prices/plans/{plan_id}?{urlencode(merged)}"
        return view(request, "publisher_price_plan.html", user, title=f"Проверка цен №{plan_id}", plan=plan, rule=plan["rule"], rows=rows, total=total, page=page,
                    pages=max(1, -(-total // PAGE)), filters=filters, link=link, query=urlencode(filters), sheets=export.SHEETS, match_url=match_url(plan["rule"]),
                    open=plan["status"] == "in_review" and not plan["expired"] and not plan["summary"]["blockers"] and plan["rule"].mode in ("rest_manual", "rest_auto"))

    @app.get("/publisher/prices/plans/{plan_id}/export")
    def plan_export(request: Request, plan_id: int):
        guard(request, roles)
        if store().plan(plan_id) is None:
            raise HTTPException(404, "План не найден")
        rows = store().all_rows(plan_id, filters_of(request))
        sheet = request.query_params.get("sheet", "")
        if sheet:
            if sheet not in export.SHEETS:
                raise HTTPException(404, "Такого листа нет")
            return StreamingResponse(export.csv_lines(rows, sheet), media_type="text/csv; charset=utf-8",
                                     headers={"Content-Disposition": f'attachment; filename="prices_plan{plan_id}_{sheet}.csv"', "Cache-Control": "no-store"})
        body = export.xlsx(rows)
        return StreamingResponse(iter(lambda: body.read(65536), b""), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                 headers={"Content-Disposition": f'attachment; filename="prices_plan{plan_id}.xlsx"', "Cache-Control": "no-store"})

    @app.get("/publisher/prices/runs/{run_id}")
    def run_page(request: Request, run_id: int):
        user = guard(request, roles)
        run = store()._one("SELECT plan_id FROM publisher.apply_runs WHERE id = %s", (run_id,))
        plan = store().plan(run["plan_id"]) if run else None
        if plan is None:
            raise HTTPException(404, "Запуск не найден")
        return view(request, "publisher_price_run.html", user, title=f"Запись цен №{run_id}", plan=plan, run=plan["run"], items=store().items(plan["id"]),
                    journal=store().journal(run_id))

    # ---- connection, target, order of sources, manual locks
    @app.post("/publisher/prices/connection/check")
    async def connection_check(request: Request):
        return await act(request, lambda u, v: store().request_check(u.id), "/publisher/prices?notice=check")

    @app.post("/publisher/prices/target/enable")
    async def target_enable(request: Request):
        return await act(request, lambda u, v: store().set_target_enabled(True, u.id), "/publisher/prices?notice=target_on")

    @app.post("/publisher/prices/target/disable")
    async def target_disable(request: Request):
        return await act(request, lambda u, v: store().set_target_enabled(False, u.id), "/publisher/prices?notice=target_off")

    @app.post("/publisher/prices/target/rate")
    async def target_rate(request: Request):
        return await act(request, lambda u, v: store().set_rate(_bounded(v, "rps", "Частота запросов", Decimal("0.1"), 2, required=True), u.id),
                         "/publisher/prices?notice=saved")

    @app.post("/publisher/prices/priority")
    async def priority(request: Request):
        return await act(request, lambda u, v: store().set_priority(v.get("order", "").splitlines(), u.id), "/publisher/prices?notice=saved")

    @app.post("/publisher/prices/locks")
    async def lock(request: Request):
        return await act(request, lambda u, v: store().lock(v.get("kind", ""), v.get("ref_id", "").strip(), v.get("reason", ""), u.id), "/publisher/prices?notice=saved")

    @app.post("/publisher/prices/locks/{lock_id}/remove")
    async def unlock(request: Request, lock_id: int):
        return await act(request, lambda u, v: store().unlock(lock_id, u.id), "/publisher/prices?notice=saved")

    # ---- profiles
    @app.post("/publisher/prices/rules")
    async def rule_create(request: Request):
        return await act(request, lambda u, v: store().create_rule(v.get("scope", ""), u.id), lambda rule_id: f"/publisher/prices/rules/{rule_id}?notice=created")

    @app.post("/publisher/prices/rules/{rule_id}/settings")
    async def rule_settings(request: Request, rule_id: int):
        def action(user, values):
            data = store().rule(rule_id)
            if data is None:
                raise PriceStageError("Профиль не найден")
            store().update_rule(rule_id, settings_from_form(values, supplier=data["rule"].is_supplier), user.id)
        return await act(request, action, f"/publisher/prices/rules/{rule_id}?notice=saved")

    @app.post("/publisher/prices/rules/{rule_id}/owner")
    async def rule_owner(request: Request, rule_id: int):
        return await act(request, lambda u, v: store().set_owner(rule_id, v.get("owner", ""), v.get("note", ""), v.get("confirmed") == "1", u.id),
                         f"/publisher/prices/rules/{rule_id}?notice=saved")

    @app.post("/publisher/prices/rules/{rule_id}/check")
    async def rule_check(request: Request, rule_id: int):
        return await act(request, lambda u, v: store().request_plan(rule_id, u.id), f"/publisher/prices/rules/{rule_id}?notice=check")

    @app.post("/publisher/prices/rules/{rule_id}/stop")
    async def rule_stop(request: Request, rule_id: int):
        return await act(request, lambda u, v: store().stop_rule(rule_id, u.id), f"/publisher/prices/rules/{rule_id}?notice=stopped")

    @app.post("/publisher/prices/rules/{rule_id}/auto")
    async def rule_auto(request: Request, rule_id: int):
        def action(user, values):
            if values.get("confirmed") != "1":
                raise PriceStageError("Отметьте подтверждение автозаписи")
            store().allow_auto(rule_id, _bounded(values, "max_per_day", "Лимит в сутки", 1, DEFAULT.standing_rule_items_per_day, whole=True, required=True),
                               _bounded(values, "days", "Срок, дней", 1, 90, whole=True, required=True), user.id)
        return await act(request, action, f"/publisher/prices/rules/{rule_id}?notice=saved")

    @app.post("/publisher/prices/rules/{rule_id}/auto/revoke")
    async def rule_auto_revoke(request: Request, rule_id: int):
        return await act(request, lambda u, v: store().revoke_auto(rule_id, u.id), f"/publisher/prices/rules/{rule_id}?notice=saved")

    # ---- plan and run
    def picked(values) -> list[int]:
        return [int(name[5:]) for name in values if re.fullmatch(r"item_[0-9]{1,18}", name)]

    @app.post("/publisher/prices/plans/{plan_id}/approve")
    async def plan_approve(request: Request, plan_id: int):
        def action(user, values):
            if values.get("confirmed") != "1":
                raise PriceStageError("Отметьте подтверждение записи на сайт")
            ids = None if values.get("which") == "green" else picked(values)
            store().approve(plan_id, ids, values.get("content_sha256", ""), user.id)
        return await act(request, action, f"/publisher/prices/plans/{plan_id}?notice=approved")

    @app.post("/publisher/prices/plans/{plan_id}/cancel")
    async def plan_cancel(request: Request, plan_id: int):
        return await act(request, lambda u, v: store().cancel(plan_id, u.id), f"/publisher/prices/plans/{plan_id}?notice=cancelled")

    @app.post("/publisher/prices/runs/{run_id}/revert")
    async def run_revert(request: Request, run_id: int):
        def action(user, values):
            if values.get("confirmed") != "1":
                raise PriceStageError("Отметьте подтверждение отката")
            return store().request_revert(run_id, None if values.get("which") == "all" else picked(values), user.id)
        return await act(request, action, lambda plan_id: f"/publisher/prices/plans/{plan_id}" if plan_id else f"/publisher/prices/runs/{run_id}?notice=reverted")

    @app.post("/publisher/prices/runs/{run_id}/reconcile")
    async def run_reconcile(request: Request, run_id: int):
        return await act(request, lambda u, v: store().request_reconcile(run_id, u.id), f"/publisher/prices/runs/{run_id}?notice=check")

    @app.post("/publisher/prices/rows/{row_id}/accept")
    async def row_accept(request: Request, row_id: int):
        return await act(request, lambda u, v: store().request_accept_site_price(row_id, u.id), "/publisher/prices?notice=check")
