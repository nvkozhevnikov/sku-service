"""Saving and showing the redirect and domain rules (ADR-040).

Every write takes the supplier row lock, compares the revision the administrator
saw, keeps all other settings byte for byte and leaves an audit record.
"""
from datetime import datetime, timezone

from universal_supplier import source_access as access
from .source_access_state import global_rule, recent_domains

STALE = 'Настройки уже изменил другой администратор. Обновите страницу.'


def flag(value):
    if value in (True, 'true', 'on'):
        return True
    if value in (False, 'false', None, ''):
        return False
    raise ValueError('Неверное значение переключателя')


def whole(value, label):
    text = str(value).strip()
    if not text.isascii() or not text.isdecimal() or len(text) > 6:
        raise ValueError(f'{label}: нужно целое число')
    return int(text)


def redirects_section(values):
    mode = values.get('mode')
    if mode == 'global':
        return None
    if mode != 'custom':
        raise ValueError('Выберите общие или свои настройки')
    return {'mode': 'custom', **access.validate_redirects(flag(values.get('follow')), whole(values.get('max_hops'), 'Число переходов'))}


def domains_section(code, primary_host, crawl, values, now):
    """New domain settings from the form. A mirror may be enabled only after a fresh successful check."""
    current = access.domains(code, primary_host, crawl)
    checks = {m['host']: m.get('check') for m in current['mirrors']}
    mirrors, seen = [], {access.host_key(current['preferred'])}
    for row in values.get('mirrors') or ():
        if not str(row.get('host') or '').strip():
            continue
        host = access.exact_host(row['host'])
        if access.host_key(host) in seen:
            raise ValueError(f'Домен {host} указан дважды или уже является рабочим')
        seen.add(access.host_key(host))
        enabled = flag(row.get('enabled'))
        priority = whole(row.get('priority') or 100, 'Очерёдность')
        if not 1 <= priority <= 1000:
            raise ValueError('Очерёдность: от 1 до 1000')
        check = checks.get(host)
        if enabled and not (access.check_is_fresh(check, now) and access.adapter_accepts(code, host)):
            raise ValueError(f'Домен {host} сначала нужно проверить. Включить можно только проверенное зеркало')
        mirrors.append({'host': host, 'enabled': enabled, 'priority': priority, 'check': check})
    if len(mirrors) > access.MAX_MIRRORS:
        raise ValueError(f'Не больше {access.MAX_MIRRORS} зеркал')
    return {'official': access.exact_host(values.get('official') or current['official']), 'preferred': current['preferred'],
            'preferred_check': current['preferred_check'], 'failover': flag(values.get('failover')), 'mirrors': mirrors}


def activated_section(code, primary_host, crawl, host, now):
    current = access.domains(code, primary_host, crawl)
    host = access.exact_host(host)
    if host == current['preferred']:
        raise ValueError('Этот домен уже рабочий')
    mirror = next((m for m in current['mirrors'] if m['host'] == host), None)
    if host != primary_host:  # The domain from the code is always a safe way back.
        if mirror is None:
            raise ValueError('Домена нет в списке')
        if not (access.check_is_fresh(mirror.get('check'), now) and access.adapter_accepts(code, host)):
            raise ValueError('Сначала проверьте домен. Рабочим можно сделать только проверенный')
    rest = [m for m in current['mirrors'] if m['host'] != host]
    rest.append({'host': current['preferred'], 'enabled': False, 'priority': (mirror or {}).get('priority', 100), 'check': None})
    return {**{k: current[k] for k in ('official', 'failover')}, 'preferred': host, 'mirrors': rest}


def view(code, primary_host, crawl, rule, recent, *, unknown=None, now=None):
    """Everything the pages show: the value in force, its source, the domain really used."""
    now = now or datetime.now(timezone.utc)
    saved = access.supplier_settings(crawl)
    config = access.domains(code, primary_host, crawl)
    for mirror in config['mirrors']:
        mirror.update(fresh=access.check_is_fresh(mirror.get('check'), now), known=access.adapter_accepts(code, mirror['host']))
    last = recent[0] if recent else None
    switched = next((a for a, b in zip(recent, recent[1:]) if access.host_key(a['host']) != access.host_key(b['host'])), None)
    listed = {access.host_key(h) for h in (config['preferred'], *(m['host'] for m in config['mirrors']))}
    return {'redirects': access.effective_redirects(rule, crawl), 'global': rule, 'domains': config,
            'primary': primary_host, 'revision': saved.get('revision', 0), 'changed_at': saved.get('changed_at'),
            'changed_by': saved.get('changed_by'), 'last': last, 'switched': switched,
            'next': access.choose_active(config, recent, now),
            'proposals': {h: n for h, n in (unknown or {}).items() if h != '?' and access.host_key(h) not in listed}}


class SourceAccessStore:
    """Mixin of PostgresControlPlaneStore."""

    def redirect_settings(self):
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT r.id AS revision,r.follow,r.max_hops,r.changed_at,u.display_name AS changed_by
                FROM source_redirect_settings r LEFT JOIN app_users u ON u.id=r.changed_by ORDER BY r.id DESC LIMIT 1""")
            row = q.fetchone()
        return row or {'revision': 0, 'follow': True, 'max_hops': access.DEFAULT_MAX_HOPS, 'changed_at': None, 'changed_by': None}

    def save_redirect_settings(self, values, expected_revision, actor_id=None):
        from .admin_store import PostgresAdminStore
        new = access.validate_redirects(flag(values.get('follow')), whole(values.get('max_hops'), 'Число переходов'))
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute('LOCK TABLE source_redirect_settings IN SHARE ROW EXCLUSIVE MODE')
            before = global_rule(q)
            if before['revision'] != expected_revision:
                raise ValueError(STALE)
            if all(before[k] == v for k, v in new.items()):
                return before
            q.execute('INSERT INTO source_redirect_settings(follow,max_hops,changed_by) VALUES(%s,%s,%s) RETURNING id',
                      (new['follow'], new['max_hops'], actor_id))
            after = {**new, 'revision': q.fetchone()['id']}
            PostgresAdminStore._audit(q, actor_id, 'REDIRECT_SETTINGS_CHANGED', 'settings', 'source_redirects', before, after,
                                      'Действует для новых запусков')
        return after

    def _source_access_row(self, q, supplier_id, *, lock=False):
        from .source_discovery import HOSTS
        q.execute('SELECT id,code,base_url,rate_settings,crawl_settings FROM suppliers WHERE id=%s'
                  + (' FOR UPDATE' if lock else ''), (supplier_id,))
        row = q.fetchone()
        if not row:
            raise KeyError('Поставщик не найден')
        if row['code'] not in HOSTS:
            raise ValueError('Для этого поставщика нет сборщика')
        return row, HOSTS[row['code']]

    def source_access(self, supplier_id):
        with self._connect() as c, c.cursor() as q:
            row, primary = self._source_access_row(q, supplier_id)
            q.execute("""SELECT metadata#>'{source_runtime,redirects,unknown_hosts}' AS hosts FROM crawl_runs
                WHERE supplier_id=%s AND metadata#>'{source_runtime,redirects}' IS NOT NULL ORDER BY id DESC LIMIT 1""", (supplier_id,))
            unknown = (q.fetchone() or {}).get('hosts')
            return view(row['code'], primary, row['crawl_settings'], global_rule(q), recent_domains(q, supplier_id), unknown=unknown)

    def _save_source_access(self, supplier_id, expected_revision, actor_id, action, change, comment):
        from psycopg.types.json import Jsonb
        from .admin_store import PostgresAdminStore
        now = datetime.now(timezone.utc)
        with self._connect() as c, c.transaction(), c.cursor() as q:
            row, primary = self._source_access_row(q, supplier_id, lock=True)
            before = access.supplier_settings(row['crawl_settings'])
            if before.get('revision', 0) != expected_revision:
                raise ValueError(STALE)
            q.execute('SELECT display_name FROM app_users WHERE id=%s', (actor_id,))
            author = (q.fetchone() or {}).get('display_name')
            after = {**before, **change(row, primary, now), 'revision': expected_revision + 1,
                     'changed_at': now.isoformat(), 'changed_by': author}
            after = {k: v for k, v in after.items() if v is not None}
            q.execute("""UPDATE suppliers SET crawl_settings=jsonb_set(coalesce(crawl_settings,'{}'::jsonb),ARRAY[%s],%s),
                updated_at=now() WHERE id=%s""", (access.SETTINGS_KEY, Jsonb(after), supplier_id))
            PostgresAdminStore._audit(q, actor_id, action, 'supplier', supplier_id, before, after, comment)
        return after

    def save_supplier_redirects(self, supplier_id, values, expected_revision, actor_id=None):
        section = redirects_section(values)
        return self._save_source_access(supplier_id, expected_revision, actor_id, 'SUPPLIER_REDIRECTS_CHANGED',
                                        lambda *_: {'redirects': section}, 'Действует для новых запусков')

    def save_supplier_domains(self, supplier_id, values, expected_revision, actor_id=None):
        return self._save_source_access(supplier_id, expected_revision, actor_id, 'SUPPLIER_DOMAINS_CHANGED',
            lambda row, primary, now: {'domains': domains_section(row['code'], primary, row['crawl_settings'], values, now)},
            'Действует для новых запусков')

    def activate_supplier_domain(self, supplier_id, host, expected_revision, actor_id=None):
        return self._save_source_access(supplier_id, expected_revision, actor_id, 'SUPPLIER_DOMAIN_ACTIVATED',
            lambda row, primary, now: {'domains': activated_section(row['code'], primary, row['crawl_settings'], host, now)},
            f'Рабочий домен: {host}')

    def check_supplier_domain(self, supplier_id, host, expected_revision, actor_id=None, *, client_factory=None, clock=None):
        """An explicit click of an administrator: at most five requests to the listed domain."""
        from .mirror_check import check, verdict
        from .queue import advisory_lock_key
        from .rate_control import DomainRatePolicy
        from .supplier_automation import rate_for, settings_for
        host = access.exact_host(host)
        with self._connect() as c, c.cursor() as q:
            row, primary = self._source_access_row(q, supplier_id)
            config = access.domains(row['code'], primary, row['crawl_settings'])
            if access.supplier_settings(row['crawl_settings']).get('revision', 0) != expected_revision:
                raise ValueError(STALE)
            if host not in {config['preferred'], *(m['host'] for m in config['mirrors'])}:
                raise ValueError('Сначала добавьте домен в список и сохраните')
            q.execute("SELECT 1 FROM crawl_jobs WHERE supplier_id=%s AND status IN ('queued','running') LIMIT 1", (supplier_id,))
            busy = q.fetchone() is not None
            keys = sorted({access.host_key(host), access.host_key(config['preferred'])})
            held = []
            try:
                # The same locks as a collection: a check never runs beside one.
                for key in keys if not busy else ():
                    q.execute('SELECT pg_try_advisory_lock(%s) AS ok', (advisory_lock_key(key),))
                    if not q.fetchone()['ok']:
                        busy = True
                        break
                    held.append(key)
                if busy:
                    raise ValueError('Сейчас идёт сбор этого поставщика. Проверьте домен после его окончания')
                q.execute("""SELECT p.external_id,coalesce(p.canonical_url,p.source_url) AS url,o.currency FROM source_products p
                    LEFT JOIN offers o ON o.source_product_id=p.id AND o.offer_kind='default'
                    WHERE p.supplier_id=%s AND p.external_id_is_stable
                    ORDER BY (o.price IS NOT NULL) DESC,p.last_success_at DESC NULLS LAST,p.id LIMIT 3""", (supplier_id,))
                samples = list(q.fetchall())
                rate = DomainRatePolicy.from_mapping(rate_for(settings_for(row), row['rate_settings']))
                try:
                    result = check(row['code'], host, samples, rate, client_factory=client_factory, clock=clock)
                except (ValueError, PermissionError) as error:
                    result = verdict(False, str(error)[:80])
            finally:
                for key in held:
                    q.execute('SELECT pg_advisory_unlock(%s)', (advisory_lock_key(key),))

        def change(row, primary, _now):
            current = access.domains(row['code'], primary, row['crawl_settings'])
            mirrors = [{**m, 'check': result, 'enabled': bool(m.get('enabled') and result['ok'])} if m['host'] == host else m
                       for m in current['mirrors']]
            return {'domains': {**{k: current[k] for k in ('official', 'preferred', 'failover')}, 'mirrors': mirrors,
                                'preferred_check': result if host == current['preferred'] else current['preferred_check']}}
        self._save_source_access(supplier_id, expected_revision, actor_id, 'SUPPLIER_DOMAIN_CHECKED', change,
                                 f"{host}: {result['reason']}")
        return result
