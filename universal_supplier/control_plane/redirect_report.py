"""What happened to every address of one queue: moved, refused, gone (ADR-040).

Built from the checkpoint, so it covers the whole queue including its earlier
parts. One source URL is counted once. Nothing here changes a card.
"""
from collections import Counter
from urllib.parse import urlsplit

from universal_supplier import source_access as access
from universal_supplier.source_address import CONFLICT, move_of, redirect_statuses
from universal_supplier.source_access import safe_location

MAX_ITEMS = 500
OUTCOMES = {
    'moved': ('Перенесена: адрес обновлён', 'Действий не нужно. Старый адрес сохранён как перенаправление.'),
    'moved_temporary': ('Временный перенос: адрес не менялся', 'Действий не нужно. Данные обновлены, основной адрес прежний.'),
    'not_product': ('Ведёт в раздел или не на товар', 'Проверьте карточку у поставщика. Данные карточки не менялись.'),
    'identity': ('Другой товар или конфликт ID', 'Сверьте старую и новую карточку. Ничего не перезаписано.'),
    'duplicate': ('Ведёт на другую карточку', 'Возможен дубль у поставщика. Сверьте обе карточки.'),
    'untrusted': ('Неизвестный домен', 'Запрос туда не отправлен. Если домен принадлежит поставщику, добавьте и проверьте его.'),
    'limit': ('Лимит переходов или петля', 'Проверьте адрес у поставщика. Лишний запрос не отправлен.'),
    'refused': ('Переход запрещён правилами', 'Робот-правила, замок домена или небезопасный адрес не дали перейти.'),
    'outside_batch': ('Переход вне очереди (старые правила)', 'Запустите новый сбор: он применит правила редиректов.'),
    'gone': ('Не найдена (404/410)', 'Проверьте карточку у поставщика. Товар не выключен.'),
    'technical': ('Временная проблема', 'Адрес можно повторить позже.'),
}
_REFUSED = {access.LIMIT: 'limit', access.LOOP: 'limit', access.DISABLED: 'limit', access.UNTRUSTED: 'untrusted',
            access.NOT_PRODUCT: 'not_product', access.IN_QUEUE: 'duplicate', access.KNOWN: 'duplicate',
            'PRODUCT_REDIRECT_OUTSIDE_BATCH': 'outside_batch', 'CANARY_URL_OUTSIDE_FROZEN_BATCH': 'outside_batch'}


def _outcome(row):
    from .source_resume import MANUAL_REDIRECT, RETRYABLE_CARD_ERRORS, MANUAL_TLS_EOF
    receipt = row['receipt']
    isolation = receipt.get('isolation') or {}
    category, reason = isolation.get('category'), str(isolation.get('reason') or '')
    metadata = receipt.get('original_capture_metadata') or {}
    evidence = receipt.get('http_evidence') or {}
    if category == MANUAL_REDIRECT:
        return _REFUSED.get(reason, 'refused'), reason
    if category in RETRYABLE_CARD_ERRORS or category == MANUAL_TLS_EOF:
        return 'technical', reason
    if category == 'http':
        return ('gone' if evidence.get('http_status') in (404, 410) else 'technical'), reason
    if not metadata.get('redirects'):
        return None, reason
    if row['state'] == 'COMMITTED':
        move = _move(metadata)
        return ('moved' if move is not None and move.permanent else 'moved_temporary'), 'SAME_PRODUCT_ID'
    if row['state'] != 'QUARANTINED':
        return None, reason
    if reason.startswith(access.NOT_PRODUCT) or category == 'page_role':
        return 'not_product', reason
    if reason.startswith(CONFLICT + ':ADDRESS_BELONGS'):
        return 'duplicate', reason
    return 'identity', reason


def _page(url):
    p = urlsplit(url or '')
    return access.host_key(p.hostname), p.path.rstrip('/')


def _sections(terminal):
    """Pages that this queue read after a redirect and that proved to be no product."""
    return {_page((row['receipt'].get('original_capture_metadata') or {}).get('final_url'))
            for row in terminal.values() if _outcome(row)[0] == 'not_product'} - {_page(None)}


def _move(metadata):
    from universal_supplier.commercial_persistence import HttpCapture
    from datetime import datetime
    fields = {**metadata, 'observed_at': datetime.fromisoformat(metadata['observed_at'])}
    return move_of(HttpCapture(**fields))


def _hops(receipt):
    """Safe chain: status and address of every hop that was really sent."""
    summary = receipt.get('redirect')
    if summary:
        return list(summary.get('hops') or [])
    metadata = receipt.get('original_capture_metadata') or {}
    evidence = receipt.get('http_evidence') or {}
    targets = metadata.get('redirects') or evidence.get('redirects') or []
    codes = redirect_statuses(metadata.get('diagnostics')) or tuple(evidence.get('redirect_statuses') or ())
    return [{'status': codes[i] if i < len(codes) else None, 'url': safe_location(u)} for i, u in enumerate(targets)]


def build(terminal, entries, *, saved_ids=None):
    """``saved_ids``: {url: ID that the page itself showed} for rejected pages of this job."""
    known = {e['url']: e for e in entries}
    counts, items, unknown_hosts = Counter(), [], Counter()
    sections = _sections(terminal)
    for url, row in sorted(terminal.items()):
        if row['state'] == 'NOT_REQUESTED':
            continue
        outcome, reason = _outcome(row)
        if outcome is None:
            continue
        if reason == access.IN_QUEUE and _page((row['receipt'].get('redirect') or {}).get('location')) in sections:
            outcome = 'not_product'  # Many old cards lead to one section: it was read once and is not a card.
        counts[outcome] += 1
        receipt = row['receipt']
        summary = receipt.get('redirect') or {}
        hops = _hops(receipt)
        if outcome == 'untrusted':
            unknown_hosts[urlsplit(summary.get('location') or '').hostname or '?'] += 1
        if outcome == 'technical' or (outcome == 'gone' and not hops):
            continue  # Counted here; the request and card blocks already list them.
        if len(items) < MAX_ITEMS:
            entry = known.get(url) or {}
            metadata = receipt.get('original_capture_metadata') or {}
            after = receipt.get('external_id') if row['state'] == 'COMMITTED' else (saved_ids or {}).get(url)
            items.append({'url': safe_location(entry.get('stored_url') or url),
                          'final_url': safe_location(metadata.get('final_url') or summary.get('location')
                                                     or (hops[-1]['url'] if hops else '')),
                          'hops': hops, 'stopped_status': summary.get('status'),
                          'id_before': entry.get('source_external_id'), 'id_after': after,
                          'source_product_id': entry.get('source_product_id'), 'outcome': outcome, 'reason': reason})
    return {'counts': dict(counts), 'items': items, 'items_total': sum(
        n for k, n in counts.items() if k not in ('technical', 'gone')), 'unknown_hosts': dict(unknown_hosts.most_common(20)),
        'logical_addresses': sum(r['state'] != 'NOT_REQUESTED' for r in terminal.values())}
