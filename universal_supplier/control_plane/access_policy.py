"""Application permissions layered on the existing users/sessions, never DB roles."""
import re
from urllib.parse import urlsplit

PERMISSIONS = {
    "catalog.read": "Каталог и наличие",
    "supplier.manage": "Управление поставщиками и заданиями",
    "matching.read": "Просмотр сопоставлений",
    "matching.manage": "Решения по сопоставлению",
    "xml.read": "Просмотр XML",
    "xml.generate": "Формирование XML",
    "competitor.read": "Новости, статьи, акции и конкуренты",
    "competitor.collect": "Разрешённые задания мониторинга",
    "reports.read": "История и отчёты",
    "settings.read": "Просмотр настроек",
    "applications.read": "Приложения",
    "content.read": "Контент-студия: просмотр своих материалов",
    "content.edit": "Контент-студия: создание и редактирование",
    "content.media": "Контент-студия: загрузка фотографий",
    "content.export": "Контент-студия: скачивание пакетов",
    "content.rules.manage": "Контент-студия: редакционные правила",
    "content.ai.use": "Контент-студия: явная генерация ИИ",
    "content.vk.publish": "Контент-студия: подготовка и подтверждение ВК",
    "content.site.export": "Контент-студия: HTML для сайта",
    "prices.read": "Прайсы поставщиков: просмотр и скачивание файлов",
    "prices.process": "Прайсы поставщиков: получение, загрузка и обработка",
    "prices.manage": "Прайсы поставщиков: бренды, профили, правила обработки, связи и настройки",
    "publisher.read": "Публикации: просмотр",
    "publisher.draft": "Публикации: черновики планов",
    "publisher.approve": "Публикации: утверждение планов",
    "publisher.revert": "Публикации: откат записанных цен",
    "publisher.rules.manage": "Публикации: правила цены, наличия, плашек",
    "publisher.standing_rules.manage": "Публикации: постоянные правила",
    "publisher.mcp.manage": "Публикации: клиенты MCP",
    "channels.manage": "Каналы поставщиков: паспорта и профили файлов",
    "channels.upload": "Каналы поставщиков: ручная загрузка файла",
}
SECTION_EXPORT_PERMISSIONS = {
    "review": "matching.read", "suppliers": "catalog.read", "runs": "catalog.read",
    "quality": "catalog.read", "properties": "catalog.read",
}
# Explicit-only sections: never granted implicitly to users without a permission list.
EXPLICIT_ONLY_PREFIXES = ('content.', 'prices.', 'publisher.', 'channels.')
LEGACY_READ = frozenset(k for k in PERMISSIONS if k.endswith(".read") and not k.startswith(EXPLICIT_ONLY_PREFIXES))


PRICE_PROCESS_ROUTE = re.compile(
    r"/prices/(?:[a-z][a-z0-9_-]{1,63}/(?:fetch|upload|test)|[a-z][a-z0-9_-]{1,63}/runs/[0-9]+/reprocess|brands/[0-9]+/(?:upload|fetch))")

# Price stage of the publisher (ADR-030).  Settings, ownership, locks and the target need publisher.rules.manage: a new
# write route under /publisher/prices is manage-only until it is listed here.
PUBLISHER_PRICE_ROUTES = tuple((re.compile(f"/publisher/prices/(?:{pattern})"), permission) for pattern, permission in (
    (r"connection/check|rules/[0-9]+/check|plans/[0-9]+/cancel", "publisher.draft"),
    (r"plans/[0-9]+/approve|rules/[0-9]+/stop|rules/[0-9]+/auto/revoke|target/disable|runs/[0-9]+/reconcile|rows/[0-9]+/accept", "publisher.approve"),
    (r"runs/[0-9]+/revert", "publisher.revert"),
    (r"rules/[0-9]+/auto", "publisher.standing_rules.manage"),
))


def allowed(user, permission):
    if user.role == "ADMIN":
        return True
    configured = getattr(user, "permissions", None)
    permissions = (LEGACY_READ | ({"supplier.manage", "matching.manage", "xml.generate", "competitor.collect"}
                                  if user.role == "OPERATOR" else set())
                   if configured is None else configured)
    return permission in permissions


def request_permission(path, method):
    write = method not in {"GET", "HEAD", "OPTIONS"}
    if method in {"GET", "HEAD"} and re.fullmatch(r"/api/(?:jobs|runs)/[0-9]+/progress", path):
        return "catalog.read"
    if path.startswith('/content-studio'):
        return 'content.read'  # child adapter enforces exact action + project ACL
    if path.startswith(("/users", "/roles", "/settings/users")):
        return "accounts.admin"
    if path.startswith("/applications"):
        return "applications.read"
    if path == "/prices" or path.startswith("/prices/"):
        if not write:
            return "prices.read"
        # Only getting, uploading and re-processing a file are operator actions.  Everything else that changes
        # something (brands, profiles, source, columns, matching, rules, links, snapshot refresh, settings) needs
        # prices.manage; a new route is manage-only until it is listed here (fail closed).
        return "prices.process" if PRICE_PROCESS_ROUTE.fullmatch(path) else "prices.manage"
    if path == "/publisher" or path.startswith("/publisher/"):
        if path.startswith("/publisher/clients"):
            return "publisher.mcp.manage"
        if re.fullmatch(r"/publisher/channels/[0-9]+/upload", path):
            return "channels.upload"
        if path.startswith(("/publisher/channels", "/publisher/files/")):
            return "channels.manage" if write else "publisher.read"
        if path == "/publisher/prices" or path.startswith("/publisher/prices/"):
            if not write:
                return "publisher.read"
            return next((name for route, name in PUBLISHER_PRICE_ROUTES if route.fullmatch(path)), "publisher.rules.manage")
        return "accounts.admin" if write else "publisher.read"   # a new write page fails closed
    if path == "/site-catalog" or path.startswith("/site-catalog/"):
        if not write:
            return "catalog.read"
        # Reading the site and dropping a snapshot change nothing in the catalog.  Loading it does: administrators only.
        return "supplier.manage" if re.fullmatch(r"/site-catalog/(?:read|[0-9]+/cancel)", path) else "accounts.admin"
    if path.startswith(("/competitor-monitoring", "/news", "/api/competitor-monitoring", "/cabinet/competitor-runs")):
        return "competitor.collect" if write else "competitor.read"
    # Section exports carry the permission of the section they export, not xml.read.
    section = re.fullmatch(r"/exports/(review|suppliers|runs|quality|properties)\.[A-Za-z0-9]+", path)
    if section:
        return SECTION_EXPORT_PERMISSIONS[section.group(1)]
    if path.startswith("/changes/export."):
        return "reports.read"
    if path.startswith(("/exports", "/rc-final", "/xml", "/sterbrust-preview")):
        return "xml.generate" if write else "xml.read"
    if path.startswith(("/review", "/automatic-matching", "/matching")):
        return "matching.manage" if write else "matching.read"
    if path.startswith(("/scheduler", "/settings", "/rules")):
        return "supplier.manage" if write else "settings.read"
    if path == "/" or path.startswith((
        "/suppliers", "/products", "/runs", "/data-quality", "/properties",
        "/reparse", "/commercial-qa", "/live11", "/source-", "/parser-", "/release-jobs",
        "/api/commercial-qa", "/api/live11", "/cabinet/sources", "/api/cabinet/", "/cabinet/quality",
    )):
        return "supplier.manage" if write else "catalog.read"
    return "accounts.admin"  # new/unclassified endpoints fail closed for limited profiles


def validate_profile(code, name, permissions):
    code, name = str(code).strip().upper(), str(name).strip()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{2,47}", code) or not 1 <= len(name) <= 100:
        raise ValueError("Код роли: 3–48 символов A–Z/0–9/_; название: 1–100 символов")
    values = sorted(set(permissions))
    if not values or any(value not in PERMISSIONS for value in values):
        raise ValueError("Выберите известные разрешения; полные права выдаются только роли ADMIN")
    base_role = "OPERATOR" if any(not x.endswith(".read") for x in values) else "VIEWER"
    return code, name, values, base_role


def validate_new_password(password, confirmation):
    if password != confirmation:
        raise ValueError("Новые пароли не совпадают")
    if not 12 <= len(password) <= 128:
        raise ValueError("Пароль: 12–128 символов")
    groups = (any(c.islower() for c in password), any(c.isupper() for c in password),
              any(c.isdigit() for c in password), any(not c.isalnum() for c in password))
    if sum(groups) < 3:
        raise ValueError("Используйте хотя бы три типа: строчные, прописные, цифры, специальные символы")
    return password


def application_link(value):
    """Only an explicitly configured HTTPS endpoint; no synthesized SSO contract."""
    value = str(value or "").strip()
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        return ""
    return value
