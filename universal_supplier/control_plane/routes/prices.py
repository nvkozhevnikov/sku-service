"""Operator panel routes: supplier price lists («Обработка прайсов», ТЗ V5 §5).

Buttons only prepare files inside SKU.  Nothing here imports into or writes to
the Sterbrust site.  Permissions: prices.read (GET), prices.process (runs),
prices.manage (profile settings) — see access_policy.request_permission.
"""
from __future__ import annotations

import email.parser
import email.policy
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from ..list_query import price_rows_page
from ..web import form_values, require_trusted_origin

MAX_UPLOAD_BYTES = 20 * 1024 * 1024 + 64 * 1024


async def multipart_files(request: Request, limit: int = 4) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    """Like ``multipart_values`` but returns every uploaded ``file`` part (up to ``limit``)."""
    values, uploads = await _multipart(request, limit)
    return values, uploads


async def multipart_values(request: Request) -> tuple[dict[str, str], tuple[str, bytes] | None]:
    values, uploads = await _multipart(request, 1)
    return values, (uploads[0] if uploads else None)


async def _multipart(request: Request, limit: int) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    content_type = request.headers.get("content-type", "")
    if not content_type.startswith("multipart/form-data"):
        return {}, []  # no CSRF token can be read: the caller's CSRF check refuses the request
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Файл больше 20 МБ")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Файл больше 20 МБ")
    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + bytes(body))
    if not message.is_multipart():
        raise HTTPException(400, "Форма повреждена")
    values: dict[str, str] = {}
    uploads: list[tuple[str, bytes]] = []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        payload = part.get_payload(decode=True) or b""
        if part.get_filename() is not None:
            if name == "file" and len(uploads) < limit and payload:
                uploads.append((part.get_filename() or "upload.xlsx", payload))
        else:
            values[name] = payload.decode("utf-8", "replace")
    return values, uploads


def _download(filename: str, body: bytes) -> Response:
    ascii_name = "".join(ch if ch.isascii() and (ch.isalnum() or ch in "._-") else "_" for ch in filename)
    return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"})


def register(app, ctx) -> None:
    check_csrf = ctx.check_csrf
    context = ctx.context
    guard = ctx.guard
    page_error = ctx.page_error
    templates = ctx.templates

    def service():
        value = getattr(ctx, "price_list_service", None)
        if value is None:
            raise HTTPException(404, "Раздел «Обработка прайсов» выключен")
        return value

    def errors():
        from universal_supplier.price_lists.service import PriceListError
        from universal_supplier.price_lists.store import ProfileBusy
        return PriceListError, ProfileBusy

    @app.get("/prices", response_class=HTMLResponse)
    def prices_index(request: Request):
        guard(request)
        svc = service()
        svc.ensure_default_profiles()
        cards = [svc.overview(row["code"]) for row in svc.store.profiles()]
        from ..access_policy import allowed
        user = guard(request)
        cards.sort(key=lambda c: ((c["row"].get("brand_name") or c["row"].get("supplier_code") or "").lower(), c["row"]["code"]))
        return templates.TemplateResponse(request, "prices.html", context(
            request, title="Прайсы поставщиков", active="prices", cards=cards, can_manage=allowed(user, "prices.manage"),
            can_process=allowed(user, "prices.process"), notice=request.query_params.get("notice", ""),
            brands=svc.store.brands() if hasattr(svc.store, "brands") else []))

    from . import prices_wizard
    prices_wizard.register(app, ctx)

    @app.get("/prices/{code}", response_class=HTMLResponse)
    def price_profile(request: Request, code: str):
        user = guard(request)
        svc = service()
        PriceListError, _ = errors()
        try:
            overview = svc.overview(code)
        except PriceListError as error:
            raise HTTPException(404, str(error))
        from ..access_policy import allowed
        from universal_supplier.price_lists.service import STATUS_LABELS, TRIGGER_LABELS
        if getattr(overview["profile"], "kind", "") == "generic":
            return templates.TemplateResponse(request, "price_generic.html", context(
                request, title=overview["profile"].title, active="prices", o=overview, p=overview["profile"], status_labels=STATUS_LABELS,
                trigger_labels=TRIGGER_LABELS, can_process=allowed(user, "prices.process"), can_manage=allowed(user, "prices.manage"),
                notice=request.query_params.get("notice", ""), step=0, steps=(), code=code))
        return templates.TemplateResponse(request, "price_profile.html", context(
            request, title=overview["profile"].title, active="prices", o=overview, status_labels=STATUS_LABELS,
            trigger_labels=TRIGGER_LABELS, can_process=allowed(user, "prices.process"),
            can_manage=allowed(user, "prices.manage"), notice=request.query_params.get("notice", "")))

    @app.get("/prices/{code}/runs/{run_id}", response_class=HTMLResponse)
    def price_run(request: Request, code: str, run_id: int):
        user = guard(request)
        svc = service()
        overview = svc.overview(code)
        run = svc.store.run(run_id)
        if not run or run["profile_id"] != overview["row"]["id"]:
            raise HTTPException(404, "Запуск не найден")
        from ..access_policy import allowed
        from universal_supplier.price_lists.service import STATUS_LABELS, TRIGGER_LABELS
        if getattr(overview["profile"], "kind", "") == "generic":
            return templates.TemplateResponse(request, "price_generic_run.html", context(
                request, title=f"Запуск {run_id}", active="prices", o=overview, p=overview["profile"], wizard=False, step=0, steps=(), code=code,
                can_process=allowed(user, "prices.process"), can_manage=allowed(user, "prices.manage"), notice="",
                **prices_wizard.run_view_for(svc, overview, run, request)))
        from universal_supplier.price_lists.merge import STATUS_LABELS as ROW_LABELS
        from universal_supplier.price_lists.output import REASON_LABELS, WARNING_LABELS
        selected = request.query_params.get("status", "UPDATE")
        selected = "" if selected == "ALL" else selected
        # Links drop empty values, and no status means UPDATE here: «all rows» needs a name.
        listing = price_rows_page(request, {"status": selected or "ALL"}, lambda: svc.store.run_row_count(run_id, selected),
                                  lambda **page: svc.store.run_rows(run_id, selected, **page))
        return templates.TemplateResponse(request, "price_run.html", context(
            request, title=f"Запуск {run_id}", active="prices", o=overview, run=run, files=svc.store.run_files(run_id),
            status_labels=STATUS_LABELS, trigger_labels=TRIGGER_LABELS, can_process=allowed(user, "prices.process"),
            **listing, selected=selected, row_labels=ROW_LABELS,
            reason_labels=REASON_LABELS, warning_labels=WARNING_LABELS))

    @app.get("/prices/{code}/runs/{run_id}/files/{kind}")
    def price_file(request: Request, code: str, run_id: int, kind: str):
        guard(request)
        svc = service()
        PriceListError, _ = errors()
        run = svc.store.run(run_id)
        if not run or run["profile_id"] != svc.profile_row(code)["id"]:
            raise HTTPException(404, "Запуск не найден")
        try:
            filename, body = svc.file(run_id, kind)
        except (PriceListError, ValueError, OSError):
            raise HTTPException(404, "Файл не найден или не прошёл проверку SHA-256")
        return _download(filename, body)

    def _after(code: str, run: dict) -> RedirectResponse:
        return RedirectResponse(f"/prices/{quote(code)}/runs/{run['id']}", 303)

    @app.post("/prices/{code}/fetch")
    async def price_fetch(request: Request, code: str):
        user = guard(request); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        PriceListError, ProfileBusy = errors()
        try:
            run = await run_in_threadpool(service().fetch_and_process, code, user.id)
        except ProfileBusy:
            return RedirectResponse(f"/prices/{quote(code)}?notice=busy", 303)
        except PriceListError as error:
            return page_error(request, str(error))
        return _after(code, run)

    @app.post("/prices/{code}/upload")
    async def price_upload(request: Request, code: str):
        user = guard(request); require_trusted_origin(request)
        values, upload = await multipart_values(request)
        check_csrf(request, values)
        if not upload or not upload[1]:
            return page_error(request, "Выберите файл")
        PriceListError, ProfileBusy = errors()
        try:
            run = await run_in_threadpool(service().upload_and_process, code, upload[0], upload[1], user.id)
        except ProfileBusy:
            return RedirectResponse(f"/prices/{quote(code)}?notice=busy", 303)
        except PriceListError as error:
            return page_error(request, str(error))
        if values.get("wizard") == "1":
            return RedirectResponse(f"/prices/{quote(code)}/step/2?run={run['id']}", 303)
        return _after(code, run)

    @app.post("/prices/{code}/runs/{run_id}/reprocess")
    async def price_reprocess(request: Request, code: str, run_id: int):
        user = guard(request); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        PriceListError, ProfileBusy = errors()
        try:
            run = await run_in_threadpool(lambda: service().reprocess(code, run_id, user.id, new_rate=values.get("new_rate") == "1"))
        except ProfileBusy:
            return RedirectResponse(f"/prices/{quote(code)}?notice=busy", 303)
        except PriceListError as error:
            return page_error(request, str(error))
        return _after(code, run)

    @app.post("/prices/{code}/settings")
    async def price_settings(request: Request, code: str):
        user = guard(request); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        PriceListError, _ = errors()
        reason = values.get("reason", "").strip()
        if not reason:
            return page_error(request, "Укажите причину изменения")
        changes = {"schedule_enabled": values.get("schedule_enabled") == "on",
                   "schedule_time": values.get("schedule_time", "").strip(),
                   "kda_profiles_confirmed": values.get("kda_profiles_confirmed") == "on"}
        for name in ("kda_product_profile_id", "kda_offer_profile_id"):
            raw = values.get(name, "").strip()
            changes[name] = int(raw) if raw.isdigit() else None
        for name in ("min_change_ratio", "jump_ratio", "supplier_site_mismatch_ratio", "rounding_step"):
            raw = values.get(name, "").strip().replace(",", ".")
            if raw:
                changes[name] = raw
        try:
            await run_in_threadpool(lambda: service().update_profile(code, user.id, reason, **changes))
        except (PriceListError, ValueError) as error:
            return page_error(request, f"Настройки не сохранены: {error}")
        return RedirectResponse(f"/prices/{quote(code)}?notice=saved", 303)
