"""Admin-only Unisender forms using SKU's origin, session and CSRF checks."""
from urllib.parse import parse_qsl

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from psycopg import Error as DatabaseError
from starlette.concurrency import run_in_threadpool

from ..unisender.client import UnisenderError
from ..web import require_trusted_origin

HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


async def values(request):
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Ожидается форма настроек.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8192:
            raise HTTPException(413, "Форма слишком большая.")
        body.extend(chunk)
    try:
        return dict(parse_qsl(body.decode("utf-8"), max_num_fields=10, keep_blank_values=True))
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Некорректная форма.") from None


def number(raw):
    if not raw or not raw.isascii() or not raw.isdecimal() or len(raw) > 18:
        raise UnisenderError("Устаревшие параметры формы. Обновите страницу.")
    return int(raw)


def register(app, ctx, service):
    def render(request, error=None, status=200):
        try:
            view = service.store.view()
        except DatabaseError:
            view = None
            error = "Данные Unisender сейчас недоступны. Проверьте миграцию и подключение PostgreSQL."
            status = 503
        return ctx.templates.TemplateResponse(request, "unisender.html", ctx.context(
            request, active="unisender", title="Unisender", view=view, error=error,
            writes_enabled=service.writes_enabled), status_code=status, headers=HEADERS)

    @app.get("/unisender")
    def unisender(request: Request):
        ctx.guard(request, {"ADMIN"})
        return render(request)

    def handle(request, operator, fields):
        try:
            action = fields.get("action")
            if action in {"connect", "check", "disconnect"}:
                if action == "connect" and request.url.scheme != "https":
                    raise UnisenderError("Для ввода ключа откройте панель по HTTPS.")
                service.manage(operator, number(fields.get("revision")), action, fields.get("api_key", ""))
            elif action == "preview":
                service.enqueue(operator, "preview")
            elif action == "apply" and fields.get("approve") == "yes":
                service.enqueue(operator, "apply", number(fields.get("preview_id")))
            elif action == "reconcile":
                service.store.enqueue_reconciliation(operator, number(fields.get("run_id")))
            else:
                raise UnisenderError("Подтвердите цепочки рассылок и условия запуска.")
        except UnisenderError as error:
            return render(request, error=str(error), status=409)
        except DatabaseError:
            return render(request, error="Действие не подтверждено PostgreSQL. Проверьте журнал.", status=503)
        return RedirectResponse("/unisender", 303, headers=HEADERS)

    @app.post("/unisender")
    async def unisender_action(request: Request):
        operator = ctx.guard(request, {"ADMIN"})
        require_trusted_origin(request)
        fields = await values(request)
        ctx.check_csrf(request, fields)
        return await run_in_threadpool(handle, request, operator.id, fields)
