"""Query state of the panel lists: links keep the filters, unknown parameters are dropped.

Links are built only from the parameters named here, so a page never needs a return URL
taken from the request (no open redirect).
"""
from __future__ import annotations

from dataclasses import fields
from urllib.parse import urlencode

PAGE_SIZES = (25, 50, 100)
DEFAULT_PAGE_SIZE = 50
PRICE_PAGE_SIZE = 500
REVIEW_FILTERS = ("status", "supplier", "decision", "assignee", "brand", "category", "opened_from", "opened_to")
QUALITY_ISSUES = {
    "without_price": "Без цены", "zero_price": "Нулевая цена", "without_currency": "Без валюты",
    "without_sku": "Без артикула", "without_brand": "Без бренда", "without_model": "Без модели",
    "without_description": "Без описания", "without_properties": "Без характеристик",
    "without_images": "Без изображений", "without_category": "Без категории",
    "without_availability": "Без наличия",
}


def with_query(path: str, *parts: dict) -> str:
    """``path`` with the non-empty values of ``parts``; a later part overrides an earlier one."""
    merged = {}
    for part in parts:
        merged.update(part)
    query = urlencode({key: value for key, value in merged.items() if value not in ("", None)})
    return f"{path}?{query}" if query else path


def position(page: int, page_size: int) -> dict:
    """The page of a list for links back to it; the defaults stay out of the address."""
    return {"page": page if page > 1 else None, "page_size": page_size if page_size != DEFAULT_PAGE_SIZE else None}


def product_scope(filters) -> dict:
    """The set filters of a ``ProductFilters`` without the page position."""
    return {f.name: getattr(filters, f.name) for f in fields(filters)
            if f.name not in ("page", "page_size") and getattr(filters, f.name)}


def review_scope(query) -> dict:
    return {key: query.get(key) for key in REVIEW_FILTERS if query.get(key)}


def pager(path: str, scope: dict, *, page: int, pages: int, page_size: int, total: int, shown: int) -> dict:
    """Links and the «shown X–Y of N» numbers for ``_pager.html``."""
    def link(number):
        return with_query(path, scope, {"page": number, "page_size": page_size if page_size in PAGE_SIZES else None})

    start = (page - 1) * page_size + 1 if shown else 0
    return {"page": page, "pages": pages, "total": total, "start": start, "end": start + shown - 1 if shown else 0,
            "first": link(1) if page > 1 else None, "previous": link(page - 1) if page > 1 else None,
            "next": link(page + 1) if page < pages else None, "last": link(pages) if page < pages else None}


def price_rows_page(request, scope: dict, count, read) -> dict:
    """One page of price-list run rows: ``count()`` is the exact total, ``read(limit, offset)`` reads the page.
    A bad page number is the first page, a page past the end is the last one."""
    raw = request.query_params.get("page", "")
    page = max(1, int(raw)) if raw.isascii() and raw.isdecimal() and len(raw) <= 6 else 1
    total = count(); pages = max(1, -(-total // PRICE_PAGE_SIZE)); page = min(page, pages)
    rows = read(limit=PRICE_PAGE_SIZE, offset=(page - 1) * PRICE_PAGE_SIZE) if total else []
    return {"rows": rows, "pager": pager(request.url.path, scope, page=page, pages=pages, page_size=PRICE_PAGE_SIZE, total=total, shown=len(rows))}
