"""Page «UniSender → Списки».  ADMIN only: ``access_policy`` refuses an unknown path to everyone else, the guard repeats it."""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import ChoiceLoader, FileSystemLoader
from psycopg import Error as DatabaseError
from starlette.concurrency import run_in_threadpool

from .. import UnisenderError
from ..matrix import CANCELLABLE
from ..service import Service, enabled
from ..store import PAGE, Operator
from . import labels

LOGGER = logging.getLogger("unisender")
TEMPLATES = Path(__file__).resolve().parent / "templates"
URL = "/unisender/lists"
BODY_LIMIT = 8192


def build_service(ctx) -> Service | None:
    config = getattr(getattr(ctx, "store", None), "config", None)
    if not enabled() or config is None:
        return None
    from universal_supplier.partner_pilot import connect_postgres
    return Service.from_env(config, getattr(ctx.store, "connection_factory", None) or connect_postgres)


def mount(app, ctx) -> None:
    service = build_service(ctx)
    app.state.unisender_service = service
    if service is not None:
        register(app, ctx, service)


async def _form(request: Request) -> dict[str, str]:
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Ожидается форма.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > BODY_LIMIT:
            raise HTTPException(413, "Форма слишком большая.")
    try:
        return dict(parse_qsl(body.decode("utf-8"), max_num_fields=12, keep_blank_values=True))
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Некорректная форма.") from None


def _number(raw: str | None) -> int:
    if not raw or not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        raise UnisenderError("Параметры формы устарели. Обновите страницу.")
    return int(raw)


def register(app, ctx, service: Service) -> None:
    from universal_supplier.control_plane.web import require_trusted_origin

    env = ctx.templates.env
    env.loader = ChoiceLoader([FileSystemLoader(str(TEMPLATES)), env.loader])

    def render(request: Request, *, error: str | None = None, status: int = 200, found: list | None = None):
        query, view = request.query_params, None
        outcome = query.get("outcome", "") if query.get("outcome", "") in labels.OUTCOMES else ""
        member = query.get("list", "")
        page = int(query["page"]) if query.get("page", "").isdigit() and 0 < int(query["page"][:9]) < 100_000 else 1
        filters = {"outcome": outcome, "member": int(member) if member.isascii() and member.isdigit() and len(member) <= 18 else None}
        try:
            view = service.view(**filters, page=page)
        except DatabaseError as problem:
            LOGGER.error("unisender_view_failed error=%s", type(problem).__name__)
            error, status = "Данные UniSender недоступны. Проверьте миграцию и подключение к базе.", 503
        except UnisenderError as problem:
            error, status = str(problem), 503

        def link(number: int) -> str:
            chosen = {"outcome": outcome, "list": member if filters["member"] is not None else "", "page": number}
            return URL + "?" + urlencode({name: value for name, value in chosen.items() if value != ""})
        return ctx.templates.TemplateResponse(request, "unisender_lists.html", ctx.context(
            request, active="unisender", title="UniSender: списки", view=view, error=error, found=found, labels=labels,
            filters=filters, page=page, pages=max(1, -(-view["total"] // PAGE)) if view else 1, page_link=link,
            cancellable=CANCELLABLE, secure=request.url.scheme == "https"), status_code=status)

    @app.get("/unisender")
    def unisender_root(request: Request):
        ctx.guard(request, {"ADMIN"})
        return RedirectResponse(URL, 303)

    @app.get(URL, response_class=HTMLResponse)
    def unisender_lists(request: Request):
        ctx.guard(request, {"ADMIN"})
        return render(request)

    def act(request: Request, operator: Operator, fields: dict[str, str]):
        action, reason = fields.get("action"), fields.get("reason", "")
        try:
            if action == "connect":
                if request.url.scheme != "https":
                    raise UnisenderError("Для ввода ключа откройте панель по HTTPS.")
                service.connect(operator, _number(fields.get("revision")), fields.get("api_key", ""), reason)
            elif action == "check":
                service.check(operator, _number(fields.get("revision")))
            elif action == "disconnect":
                service.disconnect(operator, _number(fields.get("revision")), reason)
            elif action == "run":
                service.store.request_run(operator)
            elif action == "schedule":
                service.schedule(operator, fields.get("enabled") == "yes", fields.get("time", ""), reason)
            elif action == "resolve":
                service.resolve(operator, _number(fields.get("decision")), fields.get("choice", ""), reason)
            elif action == "cancel_refusal":
                service.cancel_refusal(operator, _number(fields.get("refusal")), reason)
            elif action == "find":
                return render(request, found=service.find_refusals(fields.get("query", "")))
            else:
                raise UnisenderError("Неизвестное действие. Обновите страницу.")
        except UnisenderError as error:
            return render(request, error=str(error), status=409)
        except DatabaseError as error:
            LOGGER.error("unisender_action_failed action=%s error=%s", action if action in labels.EVENTS else "?", type(error).__name__)
            return render(request, error="База не подтвердила действие. Проверьте журнал событий.", status=503)
        return RedirectResponse(URL, 303)

    @app.post(URL)
    async def unisender_action(request: Request):
        user = ctx.guard(request, {"ADMIN"})
        require_trusted_origin(request)
        fields = await _form(request)
        ctx.check_csrf(request, fields)
        return await run_in_threadpool(act, request, Operator(user.id, user.username), fields)
