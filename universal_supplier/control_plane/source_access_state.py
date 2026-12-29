"""SQL side of the address rules (ADR-040): read the rules, freeze them for one job."""
from datetime import datetime, timezone

from universal_supplier import source_access


def global_rule(cursor):
    """Newest global redirect rule. The defaults apply when nothing was saved."""
    cursor.execute('SELECT id,follow,max_hops FROM source_redirect_settings ORDER BY id DESC LIMIT 1')
    row = cursor.fetchone()
    if row is None:
        return {'follow': True, 'max_hops': source_access.DEFAULT_MAX_HOPS, 'revision': 0}
    if isinstance(row, dict):
        row = (row['id'], row['follow'], row['max_hops'])
    return {'follow': row[1], 'max_hops': row[2], 'revision': row[0]}


def recent_domains(cursor, supplier_id):
    """Domain state reported by the last finished runs, newest first."""
    cursor.execute("""SELECT metadata#>'{source_runtime,domain}' AS domain,finished_at FROM crawl_runs
        WHERE supplier_id=%s AND finished_at IS NOT NULL AND metadata#>'{source_runtime,domain}' IS NOT NULL
        ORDER BY id DESC LIMIT 20""", (supplier_id,))
    result = []
    for row in cursor.fetchall():
        domain, at = (row['domain'], row['finished_at']) if isinstance(row, dict) else row
        if isinstance(domain, dict) and domain.get('active'):
            result.append({'host': domain['active'], 'failure': domain.get('failure'), 'at': at,
                           'reason': domain.get('active_reason'), 'failed_host': domain.get('failed_host')})
    return result


def freeze_for_job(cursor, supplier_id, code, crawl_settings):
    from .source_discovery import HOSTS
    return source_access.freeze(code, HOSTS[code], crawl_settings, global_rule(cursor),
                                recent_domains(cursor, supplier_id), datetime.now(timezone.utc))


def entries_on_host(cursor, code, rows, host):
    """Same cards at the active domain: a proven alias first, otherwise the same path.

    The same path is allowed because a mirror is trusted only after the check read
    several known cards there and found the same IDs. The collector still compares
    the ID of every card before it saves anything.
    """
    from urllib.parse import urlsplit
    from .source_jobs import validate_url
    moved = [r for r in rows if source_access.host_key(urlsplit(r[2]).hostname) != source_access.host_key(host)]
    aliases = {}
    if moved:
        cursor.execute("""SELECT source_product_id,url FROM source_product_urls WHERE source_product_id=ANY(%s)
            AND url_kind IN ('canonical','alias','source') ORDER BY last_seen_at,id""", ([r[0] for r in moved],))
        for product_id, url in cursor.fetchall():
            if source_access.host_key(urlsplit(url).hostname) == source_access.host_key(host):
                aliases[product_id] = url
    result = []
    for product_id, external_id, url, total in rows:
        same = source_access.host_key(urlsplit(url).hostname) == source_access.host_key(host)
        target = url if same else aliases.get(product_id) or source_access.swap_host(url, host)
        validate_url(code, target)
        result.append((product_id, external_id, target, total, None if same else url))
    return result
