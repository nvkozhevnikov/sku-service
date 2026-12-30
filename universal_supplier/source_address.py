"""A supplier card that answers at another address (ADR-040).

The address never proves identity. The caller has already proved the page by the
stable supplier ID; this module only decides which address the card keeps, checks
that no other card of the supplier owns it, and stores the old one as a redirect.
All SQL runs inside the caller's transaction, under the supplier row lock.
"""
from dataclasses import dataclass, replace
import re
from urllib.parse import urlsplit

from .source_access import is_permanent, host_key

CONFLICT = 'SOURCE_UPDATE_ADDRESS_CONFLICT'
STATUS_CODE = 'redirect-statuses:'
STORED_CODE = 'stored-url:'


def capture_codes(statuses=(), stored_url=None):
    """Extra diagnostics of a capture; an ordinary capture stays byte-for-byte as before."""
    codes = []
    if statuses:
        codes.append(STATUS_CODE + ','.join(str(s) for s in statuses))
    if stored_url:
        codes.append(STORED_CODE + stored_url)
    return tuple(codes)


def _code(diagnostics, prefix):
    return next((c[len(prefix):] for c in diagnostics or () if isinstance(c, str) and c.startswith(prefix)), None)


def redirect_statuses(diagnostics):
    text = _code(diagnostics, STATUS_CODE)
    return tuple(int(x) for x in text.split(',')) if text and re.fullmatch(r'\d{3}(,\d{3})*', text) else ()


@dataclass(frozen=True)
class Move:
    stored: str        # the address the card had when the job was planned
    permanent: bool


def move_of(capture):
    """None for an ordinary answer: no hop with a known status and no mirror domain."""
    statuses = redirect_statuses(capture.diagnostics)
    stored = _code(capture.diagnostics, STORED_CODE)
    if not stored and not (capture.redirects and statuses):
        return None
    # A mirror answers instead of the main domain for a while: nothing is pinned.
    return Move(stored or capture.requested_url, not stored and is_permanent(statuses))


def conflict(reason):
    return RuntimeError(f'{CONFLICT}:{reason}')


def _slashless(url):
    return (url or '').rstrip('/')


def _plain(value):
    return re.sub(r'[\W_]+', '', str(value or '')).casefold()


@dataclass(frozen=True)
class AddressPlan:
    source_url: str
    canonical_url: str
    aliases: tuple          # (url, kind) that are not the current address

    def apply(self, q, product_id, observed_at):
        current = self.canonical_url or self.source_url
        rows = [(current, 'canonical', True)]
        rows += [(url, kind, False) for url, kind in self.aliases if url != current]
        q.execute('UPDATE source_product_urls SET is_current=false WHERE source_product_id=%s AND is_current AND url<>%s',
                  (product_id, current))
        for url, kind, is_current in rows:
            q.execute("""INSERT INTO source_product_urls(source_product_id,url,url_kind,is_current,first_seen_at,last_seen_at)
                VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT (source_product_id,url) DO UPDATE SET
                url_kind=EXCLUDED.url_kind,is_current=EXCLUDED.is_current,
                last_seen_at=greatest(source_product_urls.last_seen_at,EXCLUDED.last_seen_at)""",
                      (product_id, url, kind, is_current, observed_at, observed_at))


def owners(q, supplier_id, urls):
    """Every card of the supplier that has one of these addresses, now or in the past."""
    keys = sorted({_slashless(u) for u in urls if u})
    q.execute("""SELECT id FROM source_products WHERE supplier_id=%s
        AND (rtrim(canonical_url,'/')=ANY(%s) OR rtrim(source_url,'/')=ANY(%s)) ORDER BY id FOR UPDATE""",
              (supplier_id, keys, keys))
    found = {row[0] for row in q.fetchall()}
    # Aliases are stored with their exact text; both slash forms use the URL index.
    q.execute("""SELECT DISTINCT u.source_product_id FROM source_product_urls u JOIN source_products p ON p.id=u.source_product_id
        WHERE p.supplier_id=%s AND u.url=ANY(%s)""", (supplier_id, [v for k in keys for v in (k, k + '/')]))
    return found | {row[0] for row in q.fetchall()}


def plan(q, supplier_id, product_id, card, capture, move, *, previous=None, shared_ids=lambda ids: False):
    """Decide the address, or raise a conflict before anything is written."""
    target = card.canonical_url or capture.final_url
    seen = [move.stored, capture.requested_url, *capture.redirects, capture.final_url, target]
    found = owners(q, supplier_id, seen)
    others = found - ({product_id} if product_id else set())
    if others and not shared_ids(sorted(found)):
        raise conflict('ADDRESS_BELONGS_TO_ANOTHER_CARD')
    old_aliases = [(url, 'redirect') for url in dict.fromkeys((move.stored, capture.requested_url, *capture.redirects[:-1]))]
    if product_id is None:
        return AddressPlan(capture.final_url, target, tuple(old_aliases))
    q.execute('SELECT source_url,canonical_url FROM source_products WHERE id=%s', (product_id,))
    source_url, canonical_url = q.fetchone()
    current = canonical_url or source_url
    if product_id not in owners(q, supplier_id, [move.stored]) and _slashless(target) != _slashless(current):
        raise conflict('OLD_ADDRESS_NOT_PROVEN')
    if previous is not None:
        for name in ('sku', 'brand'):
            old, new = _plain(getattr(previous, name)), _plain(getattr(card, name))
            if old and new and old != new:
                raise conflict(name.upper() + '_CHANGED')
    if not move.permanent:
        return AddressPlan(source_url, current, (*[a for a in old_aliases if a[0] != current],
                                                 (capture.final_url, 'alias')))
    return AddressPlan(target, target, (*old_aliases, *([(source_url, 'redirect')] if source_url != target else ()),
                                        *([(canonical_url, 'redirect')] if canonical_url and canonical_url != target else ())))


def with_address(card, address):
    return replace(card, canonical_url=address.canonical_url)


def same_origin_text(value, hosts, host):
    """Compare facts without the site name: a move between trusted domains is not a new fact."""
    names = '|'.join(re.escape(h) for h in sorted({v for h in hosts for v in (host_key(h), 'www.' + host_key(h))}, key=len, reverse=True))
    if isinstance(value, str):
        return re.sub(r'https?://(?:' + names + r')(?=[/?#]|$)', 'https://' + host_key(host), value)
    if isinstance(value, dict):
        return {k: same_origin_text(v, hosts, host) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [same_origin_text(v, hosts, host) for v in value]
    return value


def hosts_of(*urls):
    return {urlsplit(u).hostname for u in urls if u and urlsplit(u).hostname}
