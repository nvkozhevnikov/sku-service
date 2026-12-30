from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
import logging
import os
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from universal_supplier.postgres import PostgresConfig
from universal_supplier.stage6e import InMemoryStage6EService, PostgresStage6EService
from universal_supplier.url_safety import is_http_url
from universal_supplier.xml_export import XmlExportService
from .admin_store import InMemoryAdminStore, PostgresAdminStore
from .commercial_qa import CommercialQaService
from .queue import InMemoryJobQueue, PostgresJobQueue
from .rate_control import DomainRatePolicy
from .security import AuthUser, LoginThrottle, PostgresLoginThrottle, SessionSigner, dummy_password_hash, hash_password, verify_password
from .store import MAX_PAGE, PostgresControlPlaneStore, ProductFilters, SnapshotControlPlaneStore, UnavailableControlPlaneStore

LOGGER = logging.getLogger(__name__)
PACKAGE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[2]
SUPPORTED_WEB_CRAWL_TYPES = frozenset({"full"})
MUTATING_ROLES = {"ADMIN", "OPERATOR"}
RU_LABELS = {
    "queued":"В очереди", "running":"Выполняется", "succeeded":"Успешно", "partial":"Частично",
    "failed":"Ошибка", "cancelled":"Отменён", "skipped_locked":"Пропущен: источник занят",
    "skipped_already_queued":"Пропущен: уже в очереди", "stale_failed":"Прерван после сбоя",
    "OPEN":"Открыто", "ASSIGNED":"Назначено", "POSTPONED":"Отложено", "RESOLVED":"Решено",
    "REOPENED_SOURCE_CHANGED":"Изменилось после проверки", "REVIEW_EXISTING":"Проверить существующий товар",
    "CONFLICT":"Противоречивые признаки", "INSUFFICIENT_IDENTITY":"Недостаточно данных",
    "SAFE_NEW_PRODUCT_CANDIDATE":"Возможно, новый товар", "ACCESSORY_OR_COMPATIBILITY_ITEM":"Аксессуар или совместимость",
    "EXACT_EXISTING":"Точное существующее совпадение", "HIGH_CONFIDENCE_EXISTING":"Надёжное существующее совпадение",
    "MANUAL_CONFIRMED":"Подтверждено вручную", "MANUAL_CONFIRMED_NEW":"Подтверждён новый товар",
    "MANUAL_ACCESSORY":"Подтверждён аксессуар", "MARKED_REVIEWED":"Просмотрено",
    "ADMIN":"Администратор", "OPERATOR":"Оператор", "VIEWER":"Наблюдатель",
    "USER_CREATED":"Создан пользователь", "USER_ACTIVE_CHANGED":"Изменено состояние пользователя", "USER_SESSIONS_REVOKED":"Завершены сессии пользователя",
    "SUPPLIER_ENABLED_CHANGED":"Изменено состояние поставщика", "SCHEDULE_CHANGED":"Изменено расписание",
    "REDIRECT_SETTINGS_CHANGED":"Изменено общее правило редиректов", "SUPPLIER_REDIRECTS_CHANGED":"Изменены редиректы поставщика",
    "SUPPLIER_DOMAINS_CHANGED":"Изменены домены и зеркала", "SUPPLIER_DOMAIN_CHECKED":"Проверен домен поставщика",
    "SUPPLIER_DOMAIN_ACTIVATED":"Изменён рабочий домен",
    "MANUAL_CRAWL_ENQUEUED":"Ручной сбор поставлен в очередь", "CANDIDATE_REJECTED":"Кандидат отклонён",
    "REVIEW_REQUIRED_SOURCE_CHANGED":"Требуется повторная проверка после изменения",
    "LOGIN_SUCCEEDED":"Успешный вход", "LOGIN_FAILED":"Неудачный вход",
}

PRODUCT_KIND_LABELS = {
    "accessory": "Аксессуар", "beveling_machine": "Кромкооблицовочный станок",
    "chuck": "Патрон", "collet": "Цанга", "controller": "Контроллер",
    "disk": "Диск", "drill_press": "Сверлильный станок", "fixture": "Оснастка",
    "grinder": "Заточной станок", "handle": "Ручка управления", "jaw": "Губки",
    "lathe": "Токарный станок", "machine": "Оборудование / станок",
    "manipulator": "Манипулятор", "milling_machine": "Фрезерный станок",
    "stand": "Подставка", "table": "Стол", "tool": "Инструмент",
    "unknown": "Другой тип", "vise": "Тиски",
}
RELATION_TYPE_LABELS = {
    "accessory": "Аксессуар", "related": "Связанный товар",
    "compatible": "Совместимый товар", "replacement": "Замена",
    "navigation": "Вариант товара", "parent_reference": "Родительский товар",
}


def russian_label(value):
    return RU_LABELS.get(str(value), str(value) if value not in {None, ""} else "—")


def product_kind_label(value):
    return PRODUCT_KIND_LABELS.get(str(value), "Другой тип") if value not in {None, ""} else "—"


def relation_type_label(value):
    return RELATION_TYPE_LABELS.get(str(value), "Другая связь") if value not in {None, ""} else "—"


async def form_values(request: Request) -> dict[str, str]:
    body = (await request.body()).decode("utf-8")
    return {key: values[-1] for key, values in parse_qs(body, keep_blank_values=True).items()}


async def form_dependency(request: Request) -> dict[str, str]:
    """Read the form on the event loop so a plain ``def`` handler can run in the threadpool."""
    return await form_values(request)


INTERACTIVE_MAX_ATTEMPTS = 2
INTERACTIVE_REQUEST_TIMEOUT_SECONDS = 15.0
INTERACTIVE_TOTAL_BUDGET_SECONDS = 60.0


def interactive_fetch_policy(policy: DomainRatePolicy) -> DomainRatePolicy:
    """Clamp a supplier policy for one operator-triggered fetch: a panel request must not hang for minutes."""
    return replace(policy,
        max_attempts=min(policy.max_attempts, INTERACTIVE_MAX_ATTEMPTS),
        request_timeout_seconds=min(policy.request_timeout_seconds, INTERACTIVE_REQUEST_TIMEOUT_SECONDS),
        max_run_duration_seconds=min(policy.max_run_duration_seconds, INTERACTIVE_TOTAL_BUDGET_SECONDS))


def interactive_transport(policy: DomainRatePolicy):
    from universal_supplier.http import HttpTransport
    return HttpTransport(domain_policy=interactive_fetch_policy(policy),
                         deadline=time.monotonic() + INTERACTIVE_TOTAL_BUDGET_SECONDS)


def safe_http_url(value) -> str:
    """Return the URL only for http(s) with a host; anything else (javascript:, data:, relative) renders no link."""
    return str(value).strip() if is_http_url(value) else ""


def allowed_hosts() -> list[str]:
    raw = os.environ.get("CONTROL_PLANE_ALLOWED_HOSTS", "127.0.0.1,localhost,testserver")
    values = [value.strip().lower() for value in raw.split(",") if value.strip()]
    return list(dict.fromkeys(values)) or ["127.0.0.1", "localhost", "testserver"]


def require_trusted_origin(request: Request) -> None:
    host = request.headers.get("host", "").split(":", 1)[0].lower()
    if host not in allowed_hosts():
        raise HTTPException(403, "Недоверенное имя узла")
    origin = request.headers.get("origin") or request.headers.get("referer")
    if origin:
        from urllib.parse import urlparse
        if (urlparse(origin).hostname or "").lower() not in allowed_hosts():
            raise HTTPException(403, "Недоверенный источник запроса")


def safe_next(value: str | None) -> str:
    """Only same-site absolute paths; anything with scheme/netloc or protocol-relative goes to '/'."""
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith(("//", "/\\")) or "\\" in value or any(ord(c) < 32 for c in value): return "/"
    parsed = urlparse(value)
    return "/" if parsed.scheme or parsed.netloc else value


# At most 18 digits: always fits PostgreSQL bigint.
_ID_RE = re.compile(r"[0-9]{1,18}")


def is_id(value) -> bool:
    """ASCII digits only: str.isdigit() also accepts '²' and other digits int() rejects."""
    return bool(_ID_RE.fullmatch(str(value).strip()))


def optional_int(value: str | None, label: str) -> int | None:
    if value in {None, ""}: return None
    if not is_id(value): raise HTTPException(400, f"Некорректное значение: {label}")
    return int(str(value).strip())


def session_cookie_secure() -> bool:
    """Secure by default; plain HTTP must be opted into explicitly."""
    return os.environ.get("CONTROL_PLANE_INSECURE_HTTP") != "YES"


PUBLIC_COMPONENT_STATES = frozenset({"ok", "stale", "failing"})
HEALTHY_DATABASE_STATES = frozenset({"ok", "demo_snapshot"})


def public_health(status: dict) -> tuple[dict, int]:
    """Unauthenticated /health body: states only. Versions, errors, DB identity go to the log."""
    healthy = status.get("postgresql") in HEALTHY_DATABASE_STATES
    body: dict = {"application": "ok" if status.get("application") == "ok" else "error",
                  "postgresql": "ok" if healthy else "error"}
    components = status.get("components")
    degraded = bool(status.get("degraded")) or components == "unavailable"
    if isinstance(components, dict):
        public = {}
        for name, item in components.items():
            state = item.get("status") if isinstance(item, dict) else None
            # not_running: the loop is silent, which is what "stale" means publicly.
            public[str(name)] = state if state in PUBLIC_COMPONENT_STATES else ("stale" if state == "not_running" else "failing")
        body["components"] = public
        degraded = degraded or any(state != "ok" for state in public.values())
    body["degraded"] = degraded
    if not healthy or degraded:
        LOGGER.warning("health check not ok: %s", status)
    return body, 200 if healthy else 503


def filters_from_request(request: Request, *, forced_decision: str = "") -> ProductFilters:
    q = request.query_params
    try:
        return ProductFilters(supplier=q.get("supplier", ""), brand=q.get("brand", ""),
            decision=forced_decision or q.get("decision", ""), product_kind=q.get("product_kind", ""),
            category=q.get("category", ""), availability=q.get("availability", ""), content=q.get("content", ""),
            media=q.get("media", ""), search=q.get("search", ""), quality_issue=q.get("quality_issue", ""), page=int(q.get("page", "1")),
            page_size=int(q.get("page_size", "50")))
    except (ValueError, TypeError) as error:
        raise HTTPException(400, str(error)) from error


def create_app(*, store=None, queue=None, admin_store=None, stage6e_service=None,
               session_secret: str | None = None, auth_required: bool | None = None,
               commercial_qa_service=None, competitor_service=None, competitor_collection=None,
               release_dispatch=None,cabinet_service=None,content_studio_options=None,manual_launcher=None,
               price_list_service=None, site_catalog_service=None) -> FastAPI:
    injected = store is not None; config = None
    if store is None:
        if os.environ.get("CONTROL_PLANE_DEMO_SNAPSHOT") == "YES":
            store = SnapshotControlPlaneStore(ROOT / "reports"); queue = queue or InMemoryJobQueue()
        else:
            config = PostgresConfig.from_env(); store = PostgresControlPlaneStore(config); queue = queue or PostgresJobQueue(config)
    queue = queue or InMemoryJobQueue(); auth_required = (not injected) if auth_required is None else auth_required
    if admin_store is None:
        admin_store = PostgresAdminStore(config or store.config) if auth_required and hasattr(store, "config") else InMemoryAdminStore()
    preview_password = os.environ.get("PREVIEW_ADMIN_PASSWORD")
    if preview_password and not injected and hasattr(admin_store, "users_exist") and not admin_store.users_exist():
        admin_store.create_user("preview", "Preview Admin", hash_password(preview_password), "ADMIN")
    if stage6e_service is None:
        stage6e_service = PostgresStage6EService(config or store.config) if isinstance(store,PostgresControlPlaneStore) else InMemoryStage6EService()
    commercial_qa_service = commercial_qa_service or CommercialQaService.from_env()
    xml_service = XmlExportService(store)
    preview_root=Path(os.environ.get('CONTROL_PLANE_EXPORT_ROOT',str(ROOT/'reports/xml-previews')))
    if session_secret:
        signer = SessionSigner(session_secret)
    elif auth_required:
        signer = SessionSigner.from_env()
    else:
        signer = SessionSigner("stage6d-test-only-session-secret-32bytes")
    app = FastAPI(title="Универсальный поставщик — операторская панель", docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts())
    app.state.store = store; app.state.queue = queue; app.state.admin_store = admin_store; app.state.stage6e_service = stage6e_service
    app.state.auth_required = auth_required; app.state.direct_crawl_executions = 0
    app.state.commercial_qa_service = commercial_qa_service
    from universal_supplier.price_lists import runtime as price_lists_runtime
    if price_list_service is None and price_lists_runtime.enabled() and hasattr(store, "config"):
        price_list_service = price_lists_runtime.build_service(store.config, getattr(store, "connection_factory", None))
    app.state.price_list_service = price_list_service
    if price_list_service is not None and price_lists_runtime.schedule_enabled():
        app.state.price_list_scheduler_stop = price_lists_runtime.start_scheduler_thread(price_list_service)
    from universal_supplier.site_catalog import service as site_catalog
    if site_catalog_service is None and site_catalog.enabled() and hasattr(store, "config"):
        site_catalog_service = site_catalog.build_service(store.config, getattr(store, "connection_factory", None))
    if site_catalog_service is not None and site_catalog.schedule_enabled():
        app.state.site_catalog_scheduler_stop = site_catalog.start_scheduler_thread(site_catalog_service)
    app.state.competitor_monitoring_available = competitor_service is not None
    login_throttle = app.state.login_throttle = PostgresLoginThrottle(admin_store.config,connection_factory=getattr(admin_store,'connection_factory',None)) if isinstance(admin_store, PostgresAdminStore) else LoginThrottle()
    app.mount("/static", StaticFiles(directory=PACKAGE / "static"), name="static")
    templates = Jinja2Templates(directory=PACKAGE / "templates")
    templates.env.filters["ru"] = russian_label
    templates.env.globals['safe_http_url']=safe_http_url
    templates.env.filters["product_kind_ru"] = product_kind_label
    from .presentation import phase_summary, price_label, duration_label, display_timestamp, moscow_datetime, supplier_display_name, supplier_status, job_message
    from .collection_filters import source_status
    templates.env.globals.update(phase_summary=phase_summary,price_label=price_label,duration_label=duration_label)
    templates.env.filters['msk'] = display_timestamp
    from .presentation import compact_number, collection_notice, error_presentation
    from .presentation import run_collection_progress
    templates.env.globals['run_collection_progress'] = run_collection_progress
    templates.env.filters['number'] = compact_number
    templates.env.globals['collection_notice'] = collection_notice
    templates.env.globals.update(supplier_display_name=supplier_display_name, supplier_status=supplier_status, moscow_datetime=moscow_datetime, job_message=job_message)
    templates.env.globals["source_collection_status"] = source_status
    templates.env.filters["relation_ru"] = relation_type_label
    templates.env.filters["safe_http_url"] = safe_http_url

    def payload(request: Request):
        return signer.read(request.cookies.get(signer.cookie_name)) if auth_required else {"uid": 0, "role": "ADMIN", "csrf": "test-csrf"}
    def current_user(request: Request):
        data = payload(request)
        if not data: return None
        if not auth_required:
            return AuthUser(0,'local','Локальный просмотр','VIEWER') if getattr(type(store),'local_monitoring_review',False) else AuthUser(0, "test", "Тестовый администратор", "ADMIN")
        user = admin_store.user_by_id(int(data["uid"]))
        # A session is valid only while its session_version matches the user's (bumped on logout/revocation).
        return user if user and user.is_active and user.role == data.get("role") and data.get("sv") == user.session_version else None
    def guard(request: Request, roles: set[str] | None = None):
        user = current_user(request)
        if not user: raise HTTPException(401, "Требуется вход")
        if roles and user.role not in roles: raise HTTPException(403, "Недостаточно прав для этого действия")
        return user
    def check_csrf(request: Request, values: dict[str, str]):
        if auth_required and not signer.csrf_matches(payload(request), values.get("csrf_token")):
            raise HTTPException(403, "Защитный токен формы недействителен. Обновите страницу")
    def context(request: Request, **values):
        data = payload(request)
        read_only_source = bool(getattr(type(store), "read_only", False))
        local_review = getattr(type(store), 'local_monitoring_review', False)
        return {"request": request, "csp_nonce":getattr(request.state,'csp_nonce',''), "current_user": current_user(request), "csrf_token": data.get("csrf", "") if data else "",
            "safety_banner": "СИНТЕТИЧЕСКАЯ QA-БАЗА · НЕ LIVE · СБОР ЗАБЛОКИРОВАН" if os.environ.get('CONTROL_PLANE_QA_INSTANCE')=='YES'
                else "ЛОКАЛЬНЫЙ ПРОСМОТР · ИЗМЕНЕНИЯ И ФОНОВЫЙ СБОР ВЫКЛЮЧЕНЫ" if local_review
                else "ИМПОРТ В STERBRUST ОТКЛЮЧЁН — КОНТРАКТ ИМПОРТА НЕ ПОДТВЕРЖДЁН",
            "local_monitoring_review": local_review,
            "fixture_preview": getattr(type(store), 'fixture_preview', False),
            "commercial_qa_available": bool(getattr(commercial_qa_service, "enabled", False)),
            "final_rc_available": bool(os.environ.get("FINAL_RC_ARTIFACTS_DIR")),
            "monitoring_available": competitor_service is not None,
            "price_lists_available": price_list_service is not None,
            "site_catalog_available": site_catalog_service is not None,
            "cabinet_available":cabinet_service is not None,
            "release_replay_available": release_dispatch is not None,
            "control_plane_read_only": read_only_source,
            "partner_pilot_enabled":__import__('universal_supplier.partner_pilot',fromlist=['enabled']).enabled(),
            "manifest_sources":__import__('universal_supplier.control_plane.source_jobs',fromlist=['RUNTIME_SOURCES']).RUNTIME_SOURCES,
            "source_runtime_enabled":__import__('universal_supplier.control_plane.source_runtime',fromlist=['runtime_enabled']).runtime_enabled(),
            "manual_collection_enabled":__import__('universal_supplier.control_plane.manual_collection',fromlist=['enabled']).enabled(),
            "source_wrappers":__import__('universal_supplier.control_plane.source_jobs',fromlist=['SOURCES']).SOURCES, **values}

    @app.get('/automatic-matching', response_class=HTMLResponse)
    def automatic_matching(request: Request):
        guard(request)
        import json
        from universal_supplier.automatic_matching import runtime_matching_policy, service_matching_approval, POLICY_VERSION
        # Show the mode the launched workers get, not the web process's own reset value.
        policy = runtime_matching_policy(config or vars(store).get('config'), approval=service_matching_approval())
        report = None
        report_path = os.environ.get('AUTOMATIC_MATCHING_REPORT')
        if report_path:
            try:
                report = json.loads(Path(report_path).read_text(encoding='utf-8'))
                if report.get('policy_version') != POLICY_VERSION:
                    report = None
            except (OSError, ValueError):
                report = None
        from .presentation import matching_run_summary
        try:
            native_runs = not getattr(type(store), "read_only", False) and callable(getattr(type(store), "matching_runs", None))
            summary = matching_run_summary(store.matching_runs() if native_runs else store.runs(limit=60))
            summary_error = None
        except Exception as error:  # the page must stay readable when SQL is unavailable
            LOGGER.warning('automatic_matching_runs_unavailable error=%s', type(error).__name__)
            summary, summary_error = matching_run_summary([]), 'Не удалось прочитать запуски из базы.'
        return templates.TemplateResponse(request, 'automatic_matching.html', context(request,
            title='Автоматическое сопоставление', active='automatic_matching', policy=policy, report=report,
            summary=summary, summary_error=summary_error))

    if competitor_service is not None:
        app.state.monitoring_templates = templates
        app.state.monitoring_template_context = context
        from .competitor_ui import register_monitoring
        register_monitoring(app, templates, context, guard, competitor_service,
                            competitor_collection, check_csrf)

    if release_dispatch is not None:
        @app.get('/release-jobs', response_class=HTMLResponse)
        def release_jobs(request: Request):
            guard(request)
            return templates.TemplateResponse(request, 'release_jobs.html', context(request,
                title='Проверка сохранённых данных', active='release_jobs',
                sources=release_dispatch.sources(), jobs=release_dispatch.history()))

        @app.post('/release-jobs/enqueue')
        async def release_enqueue(request: Request):
            guard(request, MUTATING_ROLES); require_trusted_origin(request)
            values=await form_values(request); check_csrf(request, values)
            try: result=release_dispatch.enqueue(values.get('source_key',''),'OPERATOR_UI')
            except ValueError as e: raise HTTPException(400,str(e))
            if result['status']=='queued' and 'text/html' in request.headers.get('accept',''):
                return RedirectResponse('/release-jobs',status_code=303)
            return JSONResponse(result,status_code=202 if result['status']=='queued' else 409)

    @app.middleware("http")
    async def block_qa_source_writes(request: Request, call_next):
        from universal_supplier.partner_pilot import enabled
        if enabled() and request.method in {'POST','PUT','PATCH','DELETE'} and request.url.path not in {'/login','/logout'} and not (request.method=='POST' and request.url.path.startswith('/suppliers/') and (request.url.path.endswith('/start') or request.url.path.endswith('/stop-pilot'))):
            return PlainTextResponse('Разрешён только тестовый запуск Partner-ST',status_code=403)
        allowed_posts = {"/login", "/logout", "/commercial-qa/runs"}
        if competitor_collection is not None:
            allowed_posts.add('/competitor-monitoring/runs')
        if release_dispatch is not None:
            allowed_posts.add('/release-jobs/enqueue')
        if getattr(type(store), "read_only", False) and request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path not in allowed_posts and not request.url.path.startswith('/content-studio/'):
            if request.url.path.startswith("/suppliers/") and request.url.path.endswith("/start") and commercial_qa_service.enabled:
                return HTMLResponse(
                    "<h1>Обычный запуск недоступен</h1>"
                    "<p>Источник доступен только для чтения; обычные изменения поставщика заблокированы. "
                    "Для коммерческих источников используйте отдельный защищённый ручной сбор.</p>"
                    '<p><a href="/commercial-qa">Открыть ручной сбор</a></p>', status_code=403)
            return PlainTextResponse("Источник доступен только для чтения; обычные изменения заблокированы.", status_code=403)
        return await call_next(request)
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        request.state.csp_nonce=secrets.token_urlsafe(24)
        from .access_policy import allowed, request_permission
        path = request.url.path
        public = path in {"/login", "/health", "/ready", "/favicon.ico"} or path.startswith("/static/")
        user = current_user(request) if auth_required and not public else None
        if auth_required and path.startswith('/content-studio') and not user:
            response=JSONResponse({'error':'Требуется вход Unified RC.'},401) if '/api/' in path else RedirectResponse('/login?next='+quote(path),303)
        elif user and user.must_change_password and path not in {"/account/password", "/logout"}:
            response = RedirectResponse("/account/password", 303)
        elif user and path not in {"/account/password", "/logout"} and not allowed(user, request_permission(path, request.method)):
            response = PlainTextResponse("Недостаточно прав для этого раздела", status_code=403)
        else:
            response=await call_next(request)
        studio_policy=response.headers.get('Content-Security-Policy') if path.startswith('/content-studio/') else None
        response.headers.update({
            'X-Frame-Options':'DENY','X-Content-Type-Options':'nosniff',
            # Chromium otherwise sends Origin:null on same-origin form POSTs.
            # Keep the origin guard strict and suppress referrers off-site.
            'Referrer-Policy':'same-origin','Cache-Control':'no-store',
            'Content-Security-Policy':"default-src 'self'; script-src 'self' 'nonce-"+request.state.csp_nonce+"'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        if studio_policy:
            response.headers['Content-Security-Policy']=studio_policy
            if '/api/previews/' in path or '/preview-window/' in path:
                response.headers['X-Frame-Options']='SAMEORIGIN'
        return response

    from .account_routes import register_accounts
    register_accounts(app, templates, context, guard, check_csrf, signer,
                      login_throttle, form_values, require_trusted_origin)
    from .content_studio import attach as attach_content_studio
    from .access_policy import allowed as content_allowed
    attach_content_studio(app,current_user,payload,content_allowed,content_studio_options)

    def page_error(request: Request, message: str, status_code=400, details=""):
        user = current_user(request)
        error = error_presentation(message, request.url.path)
        return templates.TemplateResponse(request, "error.html", context(request, message=error['title'], error=error,
            details=(details or message) if user and user.role == "ADMIN" else "", active="suppliers"), status_code=status_code)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        if exc.status_code == 401 and request.method == "GET":
            return RedirectResponse("/login?next=" + quote(request.url.path), status_code=303)
        return page_error(request, str(exc.detail), exc.status_code)

    @app.exception_handler(PermissionError)
    async def runtime_guard_error(request,exc):
        if exc.errno is not None:
            # OS-level permission error (file/directory), not a runtime guard.
            LOGGER.error("filesystem permission error on %s: %s", request.url.path, exc)
            return PlainTextResponse('Нет доступа к файлу или папке на сервере; подробности в журнале.',status_code=500)
        text=str(exc)
        return PlainTextResponse(text if text.startswith(('CANARY_','AUTOMATION_','PANEL_')) else 'SQL safety guard blocked this action',status_code=503)

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        if current_user(request): return RedirectResponse("/", 303)
        try: users_exist = admin_store.users_exist()
        except Exception: users_exist = False
        return templates.TemplateResponse(request, "login.html", context(request, users_exist=users_exist, error="", active=""))

    @app.post("/login")
    async def login(request: Request):
        require_trusted_origin(request); values = await form_values(request)
        throttle_key = (values.get("username", "").strip().lower(), request.client.host if request.client else "")
        def audit_login(action: str, user_id, reason: str) -> None:
            # Never the password; a failed audit write must not break login.
            try: admin_store.audit(user_id, action, "user", user_id if user_id is not None else throttle_key[0][:150], None,
                                   {"username": throttle_key[0][:150], "client": throttle_key[1], "reason": reason})
            except Exception: LOGGER.warning("could not audit %s", action, exc_info=True)
        try: locked = login_throttle.locked(throttle_key)
        except PermissionError as error:
            return PlainTextResponse(str(error), status_code=503)
        if locked:
            audit_login("LOGIN_FAILED", None, "throttled")
            return templates.TemplateResponse(request, "login.html", context(request, users_exist=admin_store.users_exist(), error="Слишком много неудачных попыток входа. Повторите позже", active=""), status_code=429)
        found = admin_store.user_by_username(values.get("username", ""))
        # Always run scrypt so unknown usernames cost the same as wrong passwords.
        password_ok = verify_password(values.get("password", ""), found[1] if found else dummy_password_hash())
        if not found or not found[0].is_active or not password_ok:
            login_throttle.failure(throttle_key)
            audit_login("LOGIN_FAILED", found[0].id if found else None,
                        "unknown_user" if not found else "inactive" if not found[0].is_active else "bad_password")
            return templates.TemplateResponse(request, "login.html", context(request, users_exist=admin_store.users_exist(), error="Неверное имя пользователя или пароль", active=""), status_code=401)
        login_throttle.reset(throttle_key)
        user, _ = found; admin_store.touch_login(user.id); token, _ = signer.issue(user)
        audit_login("LOGIN_SUCCEEDED", user.id, "password")
        response = RedirectResponse(safe_next(values.get("next")), 303)
        response.set_cookie(signer.cookie_name, token, httponly=True, samesite="lax", secure=session_cookie_secure(), max_age=signer.ttl_seconds, path="/")
        return response

    @app.post("/logout")
    async def logout(request: Request):
        user = guard(request); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        if auth_required: admin_store.revoke_sessions(user.id, user.id, "logout")
        response = RedirectResponse("/login", 303); response.delete_cookie(signer.cookie_name, path="/"); return response

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        guard(request); suppliers = store.dashboard(); counts = admin_store.review_counts()
        counts["errors"] = sum(int(row.get("errors_30d") or 0) for row in suppliers)
        counts["queued"] = sum(row.get("has_queued_job",row.get("job_status") == "queued") for row in suppliers)
        counts["running"] = sum(row.get("has_running_job",row.get("job_status") == "running") for row in suppliers)
        return templates.TemplateResponse(request, "dashboard.html", context(request, suppliers=suppliers, review_counts=counts, active="dashboard"))

    # Shared state for route groups in routes/; registration order is significant.
    ctx = SimpleNamespace(
        admin_store=admin_store, check_csrf=check_csrf, commercial_qa_service=commercial_qa_service,
        context=context, current_user=current_user, guard=guard, login_throttle=login_throttle,
        manual_launcher=manual_launcher, page_error=page_error, preview_root=preview_root, queue=queue,
        signer=signer, stage6e_service=stage6e_service, store=store, templates=templates,
        xml_service=xml_service, price_list_service=price_list_service, site_catalog_service=site_catalog_service,
    )
    from .routes import products, suppliers, commercial_qa, runs, scheduler, previews, settings, exports, parser_tools, users, site_catalog as site_catalog_routes, matching_pilot, prices, publisher_mount
    # products must run first: it publishes ctx.filtered_review_cases for exports.
    for group in (products, suppliers, commercial_qa, runs, scheduler, previews, settings, exports, parser_tools, users, site_catalog_routes, matching_pilot, prices, publisher_mount):
        group.register(app, ctx)

    def final_release_store():
        from .final_release_store import FinalReleaseStore
        directory=os.environ.get("FINAL_RC_ARTIFACTS_DIR")
        if not directory: raise HTTPException(503,"Финальный RC пакет не подключён")
        try: return FinalReleaseStore(directory,os.environ.get("FINAL_RC_MANIFEST_SHA256",""))
        except (ValueError,OSError): raise HTTPException(503,"Проверка SHA финального RC пакета не пройдена")

    @app.get("/rc-final", response_class=HTMLResponse)
    def final_release_page(request:Request):
        guard(request)
        try:
            data=final_release_store().page(request.query_params.get("classification",""),
                                           request.query_params.get("supplier",""),min(MAX_PAGE,int(request.query_params.get("page","1"))))
        except ValueError as error: raise HTTPException(400,str(error))
        return templates.TemplateResponse(request,"final_release.html",context(request,release=data,active="rc_final"))

    @app.get("/rc-final/files/{filename}")
    def final_release_file(request:Request,filename:str):
        guard(request)
        if not filename.endswith((".xml",".csv",".xlsx")): raise HTTPException(404,"Файл не найден")
        try: body=final_release_store().file(filename)
        except ValueError: raise HTTPException(404,"Файл не прошёл SHA/allowlist проверку")
        except OSError: raise HTTPException(404,"Файл не найден")
        return Response(body,media_type="application/octet-stream",headers={"Content-Disposition":f'attachment; filename="{filename}"'})

    @app.get("/health")
    def health():
        body, status_code = public_health(store.health()); return JSONResponse(body, status_code=status_code)
    @app.get("/ready")
    def ready():
        status = store.health(); ok = status.get("postgresql") in HEALTHY_DATABASE_STATES; return JSONResponse({"ready":ok}, status_code=200 if ok else 503)
    if cabinet_service is not None:
        from .cabinet import register_cabinet
        register_cabinet(app,templates,context,guard,cabinet_service,check_csrf,preserve_supplier_landing=True)
    return app


def create_unavailable_app(message: str) -> FastAPI:
    """Fail closed: no auth bypass when configuration is broken; only health probes answer."""
    store = UnavailableControlPlaneStore(message)
    app = FastAPI(title="Универсальный поставщик — недоступно", docs_url=None, redoc_url=None)
    app.state.store = store; app.state.auth_required = True

    @app.get("/health")
    def health(): return JSONResponse(public_health(store.health())[0], status_code=503)
    @app.get("/ready")
    def ready(): return JSONResponse({"ready": False}, status_code=503)
    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    def unavailable(path: str): return PlainTextResponse("Сервис недоступен: конфигурация не загружена", status_code=503)
    return app


if os.environ.get('CONTROL_PLANE_SKIP_DEFAULT_APP')=='YES':
    app = None  # Explicit local factory launcher; no default supplier DB bootstrap.
else:
    try:
        app = create_app()
    except RuntimeError as error:
        app = create_unavailable_app(str(error))
