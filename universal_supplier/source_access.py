"""Rules for supplier addresses: redirects, trusted domains and mirrors (ADR-040).

Pure code: no HTTP and no SQL. The panel edits the settings, the queue freezes
them into the signed job input, and the collector obeys only that frozen copy.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from urllib.parse import urlsplit, urlunsplit

FORMAT = 'source-access/v1'
SETTINGS_KEY = 'source_access'
DEFAULT_MAX_HOPS = 5
MAX_HOPS = 10
MAX_MIRRORS = 10
PERMANENT = frozenset({301, 308})
TEMPORARY = frozenset({302, 303, 307})
REDIRECT_STATUSES = PERMANENT | TEMPORARY
CHECK_VALID_DAYS = 7
FAILOVER_HOLD_HOURS = 24
# Only these failures may move a new run to a confirmed mirror. A refusal of the
# site (401/403/429, CAPTCHA, robots, Retry-After) is never on this list.
FAILOVER_REASONS = frozenset({'DOMAIN_DNS_FAILED', 'DOMAIN_TLS_FAILED', 'DOMAIN_CONNECT_FAILED', 'DOMAIN_HTTP_5XX'})
# The supplier's own statement: stanki.ru is the main site, kami-stanki.ru is an
# additional official address. Other regions (stanki.kz, stanki.by) are not mirrors.
OFFICIAL_HOSTS = {'kami': 'www.stanki.ru'}
KNOWN_MIRRORS = {'kami': ('www.stanki.ru',)}

LIMIT = 'REDIRECT_LIMIT'
LOOP = 'REDIRECT_LOOP'
DISABLED = 'REDIRECT_DISABLED'
DOWNGRADE = 'REDIRECT_HTTPS_DOWNGRADE'
UNTRUSTED = 'REDIRECT_UNTRUSTED_HOST'
UNSAFE = 'REDIRECT_TARGET_UNSAFE'
NOT_PRODUCT = 'REDIRECT_TARGET_NOT_PRODUCT'
IN_QUEUE = 'REDIRECT_TARGET_IN_QUEUE'
KNOWN = 'REDIRECT_TARGET_KNOWN'
ROBOTS = 'REDIRECT_ROBOTS_DISALLOW'
HOST_NOT_READY = 'REDIRECT_HOST_NOT_READY'
OUT_OF_SCOPE = 'REDIRECT_OUT_OF_SCOPE'
IDENTITY_NOT_STABLE = 'REDIRECT_IDENTITY_NOT_STABLE'
ADDRESS_CONFLICT = 'REDIRECT_ADDRESS_CONFLICT'
REFUSALS = frozenset({LIMIT, LOOP, DISABLED, DOWNGRADE, UNTRUSTED, UNSAFE, NOT_PRODUCT, IN_QUEUE, KNOWN,
                      ROBOTS, HOST_NOT_READY, OUT_OF_SCOPE})


class RedirectRefused(ValueError):
    """The next hop was not sent. ``reason`` is one of REFUSALS."""

    def __init__(self, reason):
        if reason not in REFUSALS:
            raise ValueError('REDIRECT_REASON')
        super().__init__(reason)
        self.reason = reason


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def host_key(host):
    """www and non-www of one name are one site for the pace, the lease and the approval."""
    return (host or '').lower().rstrip('.').removeprefix('www.')


def url_key(url):
    """One address for loop detection. ``/item`` and ``/item/`` stay different: this hop is normal."""
    from .http_capture import public_transport_url
    p = urlsplit(public_transport_url(url))
    return (p.scheme.lower(), (p.hostname or '').rstrip('.'), p.path or '/', p.query)


def safe_location(url):
    """Address for a journal: no credentials, no query values, no fragment."""
    try:
        p = urlsplit(str(url or '')[:4096])
        host = p.hostname or ''
        if p.port:
            host += ':' + str(p.port)
    except ValueError:
        return '[UNREADABLE_URL]'
    text = urlunsplit((p.scheme, host, p.path, '', '')) + ('?…' if p.query else '')
    return re.sub(r'[\x00-\x20\x7f]+', '', text)[:500]


def exact_host(value):
    """One exact public HTTPS origin typed by an administrator -> lower-case host name."""
    from .url_safety import validate_public_http_url
    text = str(value or '').strip()
    if '://' not in text:
        text = 'https://' + text
    try:
        p = urlsplit(text)
        port = p.port
        validate_public_http_url(text)
    except ValueError as error:
        raise ValueError('Укажите точный публичный адрес вида https://example.ru') from error
    if (p.scheme != 'https' or port not in (None, 443) or p.username or p.password or p.query or p.fragment
            or p.path not in ('', '/')):
        raise ValueError('Нужен только адрес сайта по HTTPS: без порта, пути, параметров и пароля')
    try:
        host = p.hostname.rstrip('.').encode('idna').decode('ascii').lower()
    except UnicodeError as error:
        raise ValueError('Имя сайта недопустимо') from error
    if len(host) > 253 or not re.fullmatch(r'(?=.*[a-z])[a-z0-9-]+(\.[a-z0-9-]+)+', host):
        raise ValueError('Укажите точное имя сайта без знаков подстановки')
    return host


def validate_redirects(follow, max_hops):
    if type(follow) is not bool:
        raise ValueError('Укажите, следовать ли редиректам')
    if type(max_hops) is not int or not 0 <= max_hops <= MAX_HOPS:
        raise ValueError(f'Число переходов должно быть целым от 0 до {MAX_HOPS}')
    return {'follow': follow, 'max_hops': max_hops}


def supplier_settings(crawl_settings):
    value = (crawl_settings or {}).get(SETTINGS_KEY)
    return value if isinstance(value, dict) else {}


def effective_redirects(global_rule, crawl_settings):
    """The value in force and where it comes from."""
    base = global_rule or {}
    rule = validate_redirects(base.get('follow', True), base.get('max_hops', DEFAULT_MAX_HOPS))
    result = {**rule, 'origin': 'global', 'global_revision': base.get('revision', 0)}
    own = supplier_settings(crawl_settings).get('redirects') or {}
    if own.get('mode') == 'custom':
        result.update(validate_redirects(own.get('follow'), own.get('max_hops')), origin='supplier')
    return result


def adapter_accepts(code, host):
    """Whether the supplier's parser is written for this exact host.

    A mirror the parser does not know cannot be collected: its canonical links
    and IDs were never proven. Such a domain needs a code change first.
    """
    from .control_plane.source_discovery import validate_node, root_urls
    from .control_plane.source_jobs import validate_url
    for root in root_urls(code):
        target = swap_host(root, host)
        for check in (validate_node, validate_url):
            try:
                check(code, target)
                return True
            except ValueError:
                continue
    return False


def swap_host(url, host):
    p = urlsplit(url)
    return urlunsplit(('https', host, p.path, p.query, ''))


def domains(code, primary_host, crawl_settings):
    """Normalised domain settings of one supplier. ``primary_host`` is the host in the code."""
    saved = supplier_settings(crawl_settings).get('domains') or {}
    preferred = saved.get('preferred') or primary_host
    mirrors = [dict(m) for m in saved.get('mirrors') or ()]
    known = {m['host'] for m in mirrors}
    if 'mirrors' not in saved:
        for position, host in enumerate(KNOWN_MIRRORS.get(code, ()), 1):
            if host_key(host) != host_key(preferred) and host not in known:
                mirrors.append({'host': host, 'enabled': False, 'priority': position * 10, 'check': None})
    mirrors.sort(key=lambda m: (m.get('priority', 100), m['host']))
    return {'official': saved.get('official') or OFFICIAL_HOSTS.get(code) or primary_host,
            'preferred': preferred, 'preferred_check': saved.get('preferred_check'),
            'failover': saved.get('failover') is True, 'mirrors': mirrors}


def check_is_fresh(check, now=None):
    if not isinstance(check, dict) or check.get('ok') is not True:
        return False
    try:
        at = datetime.fromisoformat(check['checked_at'])
    except (KeyError, TypeError, ValueError):
        return False
    now = now or datetime.now(timezone.utc)
    return at.tzinfo is not None and at <= now + timedelta(minutes=5) and now - at <= timedelta(days=CHECK_VALID_DAYS)


def confirmed_mirrors(config, now=None):
    return [m for m in config['mirrors'] if m.get('enabled') is True and check_is_fresh(m.get('check'), now)
            and host_key(m['host']) != host_key(config['preferred'])]


def choose_active(config, recent_runs, now=None):
    """Which domain a NEW run uses. ``recent_runs``: newest first, {'host','failure','at'}.

    The choice is made once per run. A failed preferred domain is left alone for
    FAILOVER_HOLD_HOURS, so runs do not jump back and forth. When the mirror has
    failed as well, the run goes to the preferred domain and reports the failure.
    """
    now = now or datetime.now(timezone.utc)
    preferred = config['preferred']
    base = {'host': preferred, 'reason': 'PREFERRED', 'failed_host': None}
    if not config['failover']:
        return base
    failed = {}
    seen = set()
    for run in recent_runs or ():
        key = host_key(run.get('host'))
        if not key or key in seen:
            continue
        seen.add(key)  # Only the newest run of a host describes its state.
        at = run.get('at')
        if run.get('failure') in FAILOVER_REASONS and at and now - at <= timedelta(hours=FAILOVER_HOLD_HOURS):
            failed[key] = run['failure']
    if host_key(preferred) not in failed:
        return base
    for mirror in confirmed_mirrors(config, now):
        if host_key(mirror['host']) not in failed:
            return {'host': mirror['host'], 'reason': failed[host_key(preferred)], 'failed_host': preferred}
    return {**base, 'reason': 'NO_CONFIRMED_MIRROR'}


def freeze(code, primary_host, crawl_settings, global_rule, recent_runs=(), now=None):
    """Immutable copy for one job. It lives inside the signed job input."""
    config = domains(code, primary_host, crawl_settings)
    active = choose_active(config, recent_runs, now)
    trusted = [active['host']]
    for host in [config['preferred']] if active['failed_host'] is None else []:
        if host_key(host) not in {host_key(h) for h in trusted}:
            trusted.append(host)
    for mirror in confirmed_mirrors(config, now):
        if host_key(mirror['host']) not in {host_key(h) for h in trusted}:
            trusted.append(mirror['host'])
    value = {'format': FORMAT, 'redirects': effective_redirects(global_rule, crawl_settings),
             'domains': {'official': config['official'], 'preferred': config['preferred'], 'active': active['host'],
                         'active_reason': active['reason'], 'failed_host': active['failed_host'], 'trusted': trusted},
             'revision': supplier_settings(crawl_settings).get('revision', 0)}
    return {**value, 'sha256': digest(value)}


def validate_frozen(value):
    """Refuse a damaged copy; the job signature protects it from edits."""
    try:
        plain = {k: v for k, v in value.items() if k != 'sha256'}
        rule = value['redirects']
        names = value['domains']
        ok = (value['format'] == FORMAT and digest(plain) == value['sha256']
              and rule['origin'] in ('global', 'supplier')
              and names['trusted'] and names['trusted'][0] == names['active']
              and len({host_key(h) for h in names['trusted']}) == len(names['trusted']) <= MAX_MIRRORS + 1
              and all(exact_host(h) == h for h in (*names['trusted'], names['official'], names['preferred'])))
        validate_redirects(rule['follow'], rule['max_hops'])
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError('SOURCE_ACCESS_SNAPSHOT_INVALID') from error
    if not ok:
        raise ValueError('SOURCE_ACCESS_SNAPSHOT_INVALID')
    return value


def frozen_access(source_input):
    """The rules of one job, or None for a job created before ADR-040."""
    value = (source_input or {}).get('access')
    return validate_frozen(value) if value is not None else None


def active_host(source_input, default):
    """Host that a job really asks. A job without the rules keeps the host from the code."""
    value = (source_input or {}).get('access') if isinstance(source_input, dict) else None
    return value['domains']['active'] if value else default


def snapshot_domain(snapshot, base_url_domain):
    """Domain that the queue, the lease and the worker must agree on."""
    host = active_host((snapshot or {}).get('source_input'), None)
    return host_key(host) if host else base_url_domain


@dataclass
class RedirectChain:
    """The hops of ONE logical request. A retry of the request starts a new chain
    object, but both share the attempt limit, so a chain cannot grow by retries."""
    start: str
    max_hops: int
    hosts: tuple
    decide: object = None          # callable(target, chain) for the job scope
    hops: list = field(default_factory=list)
    refused: dict | None = None

    def __post_init__(self):
        self._seen = {url_key(self.start)}
        self._hosts = {host_key(h) for h in self.hosts}
        self.approved = set()

    def admit(self, status, target):
        """Check the next hop before it is sent. Raises RedirectRefused."""
        from .url_safety import validate_public_http_url
        try:
            if self.max_hops == 0:
                raise RedirectRefused(DISABLED)
            if len(self.hops) >= self.max_hops:
                raise RedirectRefused(LIMIT)
            p = urlsplit(target)
            if p.scheme == 'http':
                # http://same-address is a loop in practice; never leave HTTPS.
                raise RedirectRefused(DOWNGRADE)
            try:
                validate_public_http_url(target)
                port = p.port
            except ValueError:
                raise RedirectRefused(UNSAFE) from None
            if p.scheme != 'https' or port not in (None, 443) or p.fragment:
                raise RedirectRefused(UNSAFE)
            if host_key(p.hostname) not in self._hosts or p.hostname.lower() not in (
                    host_key(p.hostname), 'www.' + host_key(p.hostname)):
                raise RedirectRefused(UNTRUSTED)
            if url_key(target) in self._seen:
                raise RedirectRefused(LOOP)
            if self.decide is not None:
                self.decide(target, self)
        except RedirectRefused as error:
            self.refused = {'status': status, 'reason': error.reason, 'location': safe_location(target)}
            raise
        self._seen.add(url_key(target))
        self.hops.append({'status': status, 'url': target})
        self.approved.add(target)

    @property
    def statuses(self):
        return tuple(h['status'] for h in self.hops)


def is_permanent(statuses):
    """A new address is kept only when EVERY hop says the move is permanent."""
    return bool(statuses) and all(s in PERMANENT for s in statuses)


def address_bound_identity(external_id):
    """IDs built from the page address cannot prove that a moved page is the same product."""
    return str(external_id or '').startswith(('url:', 'url-sha256:', 'uss:'))


def domain_failure(diagnostics=None, status=None):
    """Technical failure of a whole domain, or None. Refusals of the site are not failures."""
    if type(status) is int:
        return 'DOMAIN_HTTP_5XX' if status in (500, 502, 503, 504) else None
    item = (diagnostics or {}).get('original_exception')
    names = []
    while isinstance(item, dict) and len(names) < 6:
        names.append((item.get('module'), item.get('type')))
        item = item.get('reason') if isinstance(item.get('reason'), dict) else item.get('cause') or item.get('context')
    for module, kind in names:
        if kind == 'UnsafeUrlError':
            return None
        if kind == 'gaierror':
            return 'DOMAIN_DNS_FAILED'
        if module == 'ssl' or str(kind).startswith('SSL'):
            return 'DOMAIN_TLS_FAILED'
        if kind in ('ConnectionRefusedError', 'ConnectionResetError', 'ConnectionAbortedError', 'TimeoutError',
                    'RemoteDisconnected', 'BrokenPipeError'):
            return 'DOMAIN_CONNECT_FAILED'
        if (module, kind) == ('builtins', 'OSError'):
            return 'DOMAIN_CONNECT_FAILED'
    return None
