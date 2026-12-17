"""Pages of the channel layer: /publisher, /publisher/channels, /publisher/channels/{id}/profile (ТЗ 11).

From E1 the pages follow the permissions ``publisher.*`` / ``channels.*`` (engine ``access_policy``); a user with no explicit profile sees nothing.  Nothing here writes to a site.
Text that came from a supplier file is shown escaped by the template engine and in a «внешний текст» cell.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import ChoiceLoader, FileSystemLoader
from starlette.concurrency import run_in_threadpool

from supply_channels.errors import ChannelError

from ..clients import ClientError
from ..permissions import AGENT_SCOPES
from supply_channels.passport import (CONNECTORS, CURRENCIES, FORMATS, FREQUENCY_HOURS, KINDS, PRICE_TYPES,
                                      WRITER_MODES, build_passport)
from supply_channels.profiles.model import FIELDS

from . import TEMPLATES, labels

STARTER_MAPPING = {
    "format": "xlsx", "sheet": None, "header_row": "auto", "encoding": "auto", "delimiter": "auto",
    "columns": {"article": "Артикул", "brand": "Бренд", "name": "Наименование", "price": "Цена", "stock": "Остаток"},
    "constants": {"currency": "RUB"},
}
# Who may open a page is decided by ``access_policy.request_permission`` in the engine middleware; the roles here only
# keep out an unknown role.  ADMIN passes every permission, the others only with an explicit profile.
ADMIN = {"ADMIN", "OPERATOR", "VIEWER"}


def register(app, ctx, switches) -> None:
    from universal_supplier.control_plane.routes.prices import multipart_values
    from universal_supplier.control_plane.web import form_values, require_trusted_origin

    templates, guard, check_csrf, context, page_error = ctx.templates, ctx.guard, ctx.check_csrf, ctx.context, ctx.page_error
    loader = templates.env.loader
    templates.env.loader = ChoiceLoader([FileSystemLoader(str(TEMPLATES)), loader])

    def service():
        value = getattr(app.state, "channel_service", None)
        if value is None:
            raise HTTPException(503, "Слой источников недоступен: нет подключения к PostgreSQL")
        return value

    def loading_enabled() -> bool:
        return switches.supply_channels_enabled

    def view(request, name, **values):
        return templates.TemplateResponse(request, name, context(
            request, active="publisher", labels=labels, loading_enabled=loading_enabled(), **values))

    def back(url, notice=""):
        return RedirectResponse(url + (f"?notice={notice}" if notice else ""), 303)

    @app.get("/publisher", response_class=HTMLResponse)
    def publisher_index(request: Request):
        guard(request, ADMIN)
        return RedirectResponse("/publisher/channels", 303)

    @app.get("/publisher/channels", response_class=HTMLResponse)
    def channels_page(request: Request):
        guard(request, ADMIN)
        svc = service()
        rows = svc.store.channels()
        for row in rows:
            row["stale"] = svc.is_stale(row)
        return view(request, "publisher_channels.html", title="Каналы поставщиков", channels=rows,
                    kinds=KINDS, connectors=CONNECTORS, formats=FORMATS, price_types=PRICE_TYPES, currencies=CURRENCIES,
                    writer_modes=WRITER_MODES, frequencies=list(FREQUENCY_HOURS), notice=request.query_params.get("notice", ""))

    @app.post("/publisher/channels")
    async def channel_create(request: Request):
        guard(request, ADMIN); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        svc = service()
        try:
            fields = build_passport(values)
            supplier = svc.store.supplier_by_code(values.get("supplier_code", "").strip())
            if supplier is None:
                raise ChannelError("SUPPLIER_NOT_FOUND", values.get("supplier_code", "")[:60])
            if fields["channel_kind"] != "SITE_CRAWL" and svc.store.has_page_origin_products(supplier["id"]):
                raise ChannelError("SUPPLIER_HAS_PAGE_CARDS", "file cards would double the page cards (ADR-029)")
            await run_in_threadpool(svc.store.create_channel, supplier["id"], fields)
        except ChannelError as error:
            return page_error(request, f"Паспорт не сохранён: {error}")
        except Exception as error:  # noqa: BLE001 - duplicate passport and similar database refusals
            return page_error(request, f"Паспорт не сохранён: {type(error).__name__}")
        return back("/publisher/channels", "created")

    @app.post("/publisher/channels/{channel_id}/passport")
    async def channel_update(request: Request, channel_id: int):
        guard(request, ADMIN); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        try:
            await run_in_threadpool(service().store.update_channel, channel_id, build_passport(values))
        except ChannelError as error:
            return page_error(request, f"Паспорт не сохранён: {error}")
        return back("/publisher/channels", "saved")

    def need_loading():
        if not loading_enabled():
            raise HTTPException(409, "Загрузка файлов выключена (SUPPLY_CHANNELS_ENABLED=NO)")

    @app.post("/publisher/channels/{channel_id}/fetch")
    async def channel_fetch(request: Request, channel_id: int):
        guard(request, ADMIN); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        need_loading()
        try:
            result = await run_in_threadpool(lambda: service().poll(channel_id, trigger="manual", force=True))
        except ChannelError as error:
            return page_error(request, f"Источник не прочитан: {error}")
        return back("/publisher/channels", result.outcome.lower())

    @app.post("/publisher/channels/{channel_id}/upload")
    async def channel_upload(request: Request, channel_id: int):
        guard(request, ADMIN); require_trusted_origin(request)
        values, upload = await multipart_values(request)
        check_csrf(request, values)
        need_loading()
        if not upload or not upload[1]:
            return page_error(request, "Выберите файл")
        import io
        modified = None
        if values.get("file_date", "").strip():
            try:
                modified = datetime.fromisoformat(values["file_date"].strip()).replace(tzinfo=timezone.utc)
            except ValueError:
                return page_error(request, "Дата файла: формат ГГГГ-ММ-ДД")
        try:
            file_id = await run_in_threadpool(lambda: service().upload(channel_id, io.BytesIO(upload[1]), upload[0],
                                                                       modified_at=modified))
        except ChannelError as error:
            return page_error(request, f"Файл не принят: {error}")
        return back("/publisher/channels", "uploaded" if file_id else "unchanged")

    @app.get("/publisher/channels/{channel_id}/profile", response_class=HTMLResponse)
    def profile_page(request: Request, channel_id: int):
        guard(request, ADMIN)
        svc = service()
        channel = svc.store.channel(channel_id)
        if channel is None:
            raise HTTPException(404, "Канал не найден")
        files = svc.store.files(channel_id, 20)
        versions = svc.store.profiles(channel_id)
        base = (versions[0]["mapping"] if versions else STARTER_MAPPING)
        return view(request, "publisher_profile.html", title="Профиль файла", channel=channel, files=files,
                    versions=versions, mapping_text=json.dumps(base, ensure_ascii=False, indent=2), probe=None,
                    fields=FIELDS, selected_file=files[0]["id"] if files else None,
                    notice=request.query_params.get("notice", ""))

    @app.post("/publisher/channels/{channel_id}/profile/probe", response_class=HTMLResponse)
    async def profile_probe(request: Request, channel_id: int):
        guard(request, ADMIN); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        svc = service()
        channel = svc.store.channel(channel_id)
        if channel is None:
            raise HTTPException(404, "Канал не найден")
        mapping_text, error, probe = values.get("mapping", ""), "", None
        file_id = int(values["file_id"]) if values.get("file_id", "").isdigit() else None
        try:
            if file_id is None:
                raise ChannelError("FILE_NOT_SELECTED")
            _, probe = await run_in_threadpool(lambda: svc.trial_parse(channel_id, json.loads(mapping_text), file_id))
        except (ChannelError, ValueError) as exc:
            error = str(exc)
        return view(request, "publisher_profile.html", title="Профиль файла", channel=channel,
                    files=svc.store.files(channel_id, 20), versions=svc.store.profiles(channel_id),
                    mapping_text=mapping_text, probe=probe, probe_error=error, fields=FIELDS, selected_file=file_id,
                    is_complete=values.get("is_complete") == "on", notice="")

    @app.post("/publisher/channels/{channel_id}/profile/save")
    async def profile_save(request: Request, channel_id: int):
        user = guard(request, ADMIN); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        file_id = int(values["file_id"]) if values.get("file_id", "").isdigit() else None
        try:
            if file_id is None:
                raise ChannelError("FILE_NOT_SELECTED")
            await run_in_threadpool(lambda: service().propose_profile(
                channel_id, json.loads(values.get("mapping", "")), file_id, is_complete=values.get("is_complete") == "on",
                user_id=user.id))
        except (ChannelError, ValueError) as error:
            return page_error(request, f"Версия профиля не сохранена: {error}")
        return back(f"/publisher/channels/{channel_id}/profile", "saved")

    @app.post("/publisher/channels/{channel_id}/profile/{profile_id}/approve")
    async def profile_approve(request: Request, channel_id: int, profile_id: int):
        user = guard(request, ADMIN); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        try:
            profile = service().store.profile(profile_id)
            if profile is None or profile["channel_id"] != channel_id:
                raise ChannelError("PROFILE_NOT_FOUND")
            queued = await run_in_threadpool(service().approve_profile, profile_id, user.id)
        except ChannelError as error:
            return page_error(request, f"Версия не утверждена: {error}")
        return back(f"/publisher/channels/{channel_id}/profile", f"approved{queued}")

    # ------------------------------------------------------------------ MCP clients (ТЗ 10.1: the administrator issues tokens in the panel)

    def client_store():
        value = getattr(app.state, "client_store", None)
        if value is None:
            raise HTTPException(503, "Клиенты MCP недоступны: нет подключения к PostgreSQL")
        return value

    def clients_view(request, issued=None):
        response = view(request, "publisher_clients.html", title="Клиенты MCP", clients=client_store().list(),
                        scopes=AGENT_SCOPES, issued=issued, notice=request.query_params.get("notice", ""))
        response.headers["Cache-Control"] = "no-store"          # a page that shows a token once is never cached
        return response

    @app.get("/publisher/clients", response_class=HTMLResponse)
    async def clients_page(request: Request):
        guard(request, ADMIN)
        return await run_in_threadpool(clients_view, request)

    @app.post("/publisher/clients", response_class=HTMLResponse)
    async def client_issue(request: Request):
        guard(request, ADMIN); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        picked = [name for name in AGENT_SCOPES if values.get(f"scope_{name}") == "1"]
        name = values.get("name", "").strip()
        try:
            client_id, token = await run_in_threadpool(client_store().issue, name, picked or ["read"])
        except ClientError as error:
            return page_error(request, f"Клиент не создан: {error}")
        except Exception as error:  # noqa: BLE001 - a database refusal must not echo its text
            return page_error(request, f"Клиент не создан: {type(error).__name__}")
        return await run_in_threadpool(clients_view, request, {"id": client_id, "name": name, "token": token})

    @app.post("/publisher/clients/{client_id}/{action}")
    async def client_switch(request: Request, client_id: int, action: str):
        guard(request, ADMIN); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        if action not in ("disable", "enable"):
            raise HTTPException(404)
        await run_in_threadpool(client_store().set_enabled, client_id, action == "enable")
        return back("/publisher/clients", action + "d")

    @app.post("/publisher/files/{file_id}/requeue")
    async def file_requeue(request: Request, file_id: int):
        guard(request, ADMIN); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        need_loading()
        try:
            row = service().store.file(file_id)
            if row is None:
                raise ChannelError("FILE_NOT_FOUND")
            await run_in_threadpool(lambda: service().store.requeue(file_id, override_gate=values.get("accept") == "1"))
        except ChannelError as error:
            return page_error(request, f"Версия не поставлена в очередь: {error}")
        return back(f"/publisher/channels/{row['channel_id']}/profile", "requeued")
