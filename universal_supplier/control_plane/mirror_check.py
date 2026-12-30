"""Check of one mirror domain before an administrator may use it (ADR-040).

Diagnostics only: robots.txt, one catalogue page and up to three known cards are
read once, in order, at the supplier's own pace. Nothing is saved to products.
A refusal of the site ends the check; there is no second try and no way around it.
"""
from dataclasses import replace
from datetime import datetime, timezone
from urllib.parse import urlsplit

from universal_supplier import source_access
from universal_supplier.http_capture import UrllibPublicHttpClient, public_transport_url, sanitise_html
from universal_supplier.robots_rules import RobotsRules

MAX_CARDS = 3
MAX_SECONDS = 90
REASONS_RU = {
    'OK': 'Проверка пройдена', 'ADAPTER_DOES_NOT_KNOW_HOST': 'Сборщик не умеет разбирать этот домен. Нужна доработка кода',
    'HOST_CHECK_BUSY': 'Сейчас идёт сбор этого домена', 'NO_KNOWN_CARDS': 'Нет сохранённых карточек для сверки',
    'PACE_TOO_SLOW': 'Пауза поставщика слишком велика для проверки из панели',
    'ROBOTS_NOT_PROVEN': 'Не удалось прочитать правила сайта robots.txt',
    'ROBOTS_DISALLOW': 'Правила сайта запрещают эти адреса',
    'ROBOTS_REQUIRES_SLOWER_PROFILE': 'Правила сайта требуют более медленный сбор',
    'MIRROR_REDIRECTS_AWAY': 'Домен сам перенаправляет на другой адрес',
    'SITE_REFUSED': 'Сайт отказал в доступе', 'DOMAIN_UNAVAILABLE': 'Нет связи, ошибка DNS или сертификата',
    'CATALOGUE_NOT_AVAILABLE': 'Страница каталога недоступна', 'CARD_NOT_AVAILABLE': 'Карточка не открылась',
    'CARD_NOT_PARSED': 'Карточка имеет другой формат', 'IDENTITY_MISMATCH': 'У карточки другой ID товара',
    'CURRENCY_MISMATCH': 'У карточки другая валюта',
}


def verdict(ok, reason, *, requests=0, cards=(), now=None):
    return {'ok': ok, 'reason': reason, 'checked_at': (now or datetime.now(timezone.utc)).isoformat(),
            'requests': requests, 'cards': list(cards)}


def _page_id(code, product):
    return product.external_id if code in ('kami', 'partner_st', 'optimum') else (
        product.supplier_external_id or product.site_internal_id)


def _currency(product):
    price = getattr(product, 'price', None)
    return getattr(product, 'currency', None) if not hasattr(price, 'state') else getattr(price, 'currency', None)


def check(code, host, samples, rate, *, client_factory=None, clock=None):
    """``samples``: [{'external_id','url','currency'}] of known cards. The caller holds the host lock."""
    from .host_fetch import MANUAL_POLICIES, BoundedHostFetcher, policy_digest
    from .source_discovery import root_urls
    from .source_jobs import parse_existing, validate_url
    if not source_access.adapter_accepts(code, host):
        return verdict(False, 'ADAPTER_DOES_NOT_KNOW_HOST')
    if not samples:
        return verdict(False, 'NO_KNOWN_CARDS')
    pause = rate.min_request_interval_seconds + rate.jitter_max_seconds
    count = min(MAX_CARDS, len(samples), int(MAX_SECONDS // pause) - 2 if pause else MAX_CARDS)
    if count < 1:
        return verdict(False, 'PACE_TOO_SLOW')
    rate = replace(rate, max_concurrency=1, max_attempts=1, request_timeout_seconds=min(15., rate.request_timeout_seconds),
                   max_run_duration_seconds=min(float(MAX_SECONDS) * 2, rate.max_run_duration_seconds))
    key = source_access.host_key(host)
    approval = {'host': key, 'reference': 'DOMAIN_CHECK'}
    base = 'https://' + host
    robots_url = base + '/robots.txt'
    rules = None
    sent = []
    allowed_urls = {robots_url}

    def validator(url):
        if url not in allowed_urls:
            raise ValueError('CHECK_URL_NOT_PLANNED')
        return url

    token = MANUAL_POLICIES.set({key: {code: policy_digest(code, key, rate, approval['reference'])}})
    try:
        fetcher = BoundedHostFetcher(host, rate, client_factory or UrllibPublicHttpClient, validator=validator,
            robots_allowed=lambda u: u == robots_url or (rules is not None and rules.can_fetch('UniversalSupplierReadOnly/1.0', u)),
            robots_delay_seconds=0, lease_acquired=True, source=code, approval=approval, defer_first_start=True,
            robots_url=robots_url, clock=clock, redirect_rule={'follow': False, 'max_hops': 0})

        def read(url, scope='product'):
            allowed_urls.add(url)
            allowed_urls.add(public_transport_url(url))
            sent.append(url)
            # Read to the end: leaving the iterator early counts as a stop by the caller.
            outcome, = fetcher.fetch([url], limit=MAX_CARDS + 2, seconds=rate.max_run_duration_seconds, request_scope=scope)
            response = outcome.response
            if response is None:
                exception = (outcome.error_diagnostics or {}).get('original_exception') or {}
                away = exception.get('type') == 'UnfollowedProductRedirect'
                return None, 'MIRROR_REDIRECTS_AWAY' if away else 'DOMAIN_UNAVAILABLE'
            if response.status_code in (401, 403, 429) or outcome.error or fetcher.stop_reason:
                return None, 'SITE_REFUSED'
            return (response, None) if response.status_code == 200 else (None, 'NOT_200')

        def failed(reason, cards=()):
            return verdict(False, reason, requests=len(sent), cards=cards)

        response, reason = read(robots_url, 'robots')
        if reason:
            return failed('ROBOTS_NOT_PROVEN' if reason == 'NOT_200' else reason)
        text = response.body.decode('utf-8', errors='replace')
        if '<html' in text.lower():
            return failed('ROBOTS_NOT_PROVEN')
        rules = RobotsRules(text.splitlines(), 'UniversalSupplierReadOnly/1.0')
        every = rules.request_rate('UniversalSupplierReadOnly/1.0')
        if max(rules.crawl_delay('UniversalSupplierReadOnly/1.0') or 0,
               every.seconds / every.requests if every else 0) > rate.min_request_interval_seconds:
            return failed('ROBOTS_REQUIRES_SLOWER_PROFILE')
        catalogue = source_access.swap_host(root_urls(code)[0], host)
        cards = [{**s, 'url': source_access.swap_host(s['url'], host)} for s in samples[:count]]
        if not all(rules.can_fetch('UniversalSupplierReadOnly/1.0', u) for u in (catalogue, *(c['url'] for c in cards))):
            return failed('ROBOTS_DISALLOW')
        _, reason = read(catalogue, 'discovery')
        if reason:
            return failed('CATALOGUE_NOT_AVAILABLE' if reason == 'NOT_200' else reason)
        results = []
        for sample in cards:
            validate_url(code, sample['url'])
            response, reason = read(sample['url'])
            if reason:
                return failed('CARD_NOT_AVAILABLE' if reason == 'NOT_200' else reason, results)
            try:
                product = parse_existing(code, _text(code, response), response.final_url)
            except (ValueError, UnicodeError):
                return failed('CARD_NOT_PARSED', results)
            shown = _page_id(code, product)
            results.append({'path': urlsplit(sample['url']).path, 'expected': sample['external_id'], 'shown': shown})
            if shown != sample['external_id']:
                return failed('IDENTITY_MISMATCH', results)
            currency = _currency(product)
            if sample.get('currency') and currency and currency != sample['currency']:
                return failed('CURRENCY_MISMATCH', results)
        return verdict(True, 'OK', requests=len(sent), cards=results)
    finally:
        MANUAL_POLICIES.reset(token)


def _text(code, response):
    from universal_supplier.ltt_uss_capture import charset_from_response, sanitise_for_charset
    if code.startswith('ltt_') or code == 'uss_stanko':
        return sanitise_for_charset(response.body, charset_from_response(response)).decode('utf-8')
    return sanitise_html(response.body, response.content_type).decode('utf-8')
