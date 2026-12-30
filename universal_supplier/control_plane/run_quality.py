"""Data quality and missing cards for the network collector (ТЗ §7, ADR-040).

The thresholds and the counting rules are the existing ones from stage6e. This
module only decides WHEN a run may be judged, and writes the result. It never
deactivates a product, changes a price or publishes anything.
"""
from collections import Counter
import json
from pathlib import Path

from universal_supplier.stage6e import (AnomalyThresholds, MissingPolicy, MissingState, QUALITY_FIELDS, QualityProfile,
                                        detect_anomalies, effective_crawl_settings, observe_missing)

SCOPE_KIND = 'network-refresh-full/v1'
FIELDS_FILE = 'quality-fields-job-'
SCHEMA_FIELDS = ('price', 'sku', 'description', 'property', 'image')


def page_fields(card):
    """Which fields the page itself showed.

    The database keeps the last proven value when a page loses a field, so its
    fill rate would hide a broken parser. The facts of the page do not.
    """
    return {'price': card.price is not None, 'sku': bool((card.sku or '').strip()),
            'brand': bool((card.brand or '').strip()), 'description': bool((card.description_text or '').strip()),
            'property': bool(card.properties), 'image': any(m.media_type == 'image' for m in card.media),
            'category': bool(card.categories)}


def saved_fields(folder):
    """Fields of every part of the queue: each job adds one immutable file."""
    merged = {}
    for path in sorted(Path(folder).glob(FIELDS_FILE + '*.json')):
        merged.update(json.loads(path.read_text(encoding='utf-8')))
    return merged


def comparable(original, result, access):
    """None when this queue is a complete verified refresh of all known cards."""
    canary = original.get('canary') or {}
    if original.get('mode') != 'REFRESH':
        return 'NOT_A_REFRESH'
    if not access or not canary:
        return 'NO_FROZEN_SCOPE'
    if canary.get('selected') != canary.get('total_known') or canary.get('total_known') != len(original['entries']):
        return 'LIMITED_SCOPE'
    if access['domains']['active'] != access['domains']['preferred']:
        return 'NOT_THE_MAIN_DOMAIN'
    if result['termination_reason'] or result['error_details'] or result['resume_uncertain']:
        return 'RUN_STOPPED'
    if result['remaining'] or result['deferred']:
        return 'QUEUE_NOT_FINISHED'
    return None


def summarize(original, terminal, fields):
    """Seen cards, their fields and the addresses that the site itself says are gone."""
    seen, gone, outcomes = {}, {}, Counter()
    for entry in original['entries']:
        row = terminal.get(entry['url'])
        if row is None:
            continue
        isolation = row['receipt'].get('isolation') or {}
        category = isolation.get('category')
        if row['state'] == 'COMMITTED' or (row['state'] == 'QUARANTINED' and category == 'matching'):
            # A matching conflict refuses the write; the product itself was on its page.
            seen[entry['url']] = entry
            continue
        outcomes[category or row['state']] += 1
        evidence = row['receipt'].get('http_evidence') or {}
        if category == 'http' and evidence.get('http_status') in (404, 410) and not evidence.get('redirects'):
            gone[entry['url']] = (entry, 'HTTP_' + str(evidence['http_status']))
    rows = [value for url in seen for value in (fields.get(url) or ())]
    rates = {name: (sum(bool(r[name]) for r in rows) / len(rows) if rows else 0.0) for name in QUALITY_FIELDS}
    return {'seen': seen, 'gone': gone, 'not_counted': dict(outcomes),
            'profile': QualityProfile(len(seen), min(len(rows), len(seen)), rates)}


def judge(previous, profile, crawl_settings):
    policy = effective_crawl_settings(crawl_settings)['data_quality_policy']
    signals = [f'{name}_block_missing' for name in SCHEMA_FIELDS
               if previous and previous.fill_rates.get(name, 0) >= .5 and profile.fill_rates.get(name, 0) == 0]
    return detect_anomalies(previous, profile, AnomalyThresholds(**policy), schema_signals=signals)


def record(q, *, supplier_id, run_id, owner, host, base_url, summary, crawl_settings, observed_at, count_missing):
    """Write one judgement of one queue. A repeated call changes nothing."""
    q.execute('SELECT id FROM suppliers WHERE id=%s FOR UPDATE', (supplier_id,))
    q.execute("""SELECT id FROM data_quality_snapshots WHERE supplier_id=%s AND metrics->>'owner_job_id'=%s LIMIT 1""",
              (supplier_id, str(owner)))
    if q.fetchone():
        return {'status': 'ALREADY_RECORDED'}
    # "Seen" is proven by the database, not only by the file of the queue.
    ids = [e['source_product_id'] for e in summary['seen'].values()]
    q.execute('SELECT count(*) FROM source_products WHERE supplier_id=%s AND id=ANY(%s)', (supplier_id, ids))
    if q.fetchone()[0] != len(ids):
        raise RuntimeError('QUALITY_READBACK_MISMATCH')
    q.execute("""SELECT products_seen,products_parsed,metrics->'fill_rates' FROM data_quality_snapshots
        WHERE supplier_id=%s AND NOT critical AND metrics->>'scope'=%s AND metrics->>'host'=%s
        ORDER BY created_at DESC,id DESC LIMIT 1""", (supplier_id, SCOPE_KIND, host))
    row = q.fetchone()
    previous = QualityProfile(*row) if row else None
    profile = summary['profile']
    anomaly = judge(previous, profile, crawl_settings)
    metrics = {'fill_rates': dict(profile.fill_rates), 'scope': SCOPE_KIND, 'host': host, 'owner_job_id': str(owner),
               **{f'{k}_fill_rate': v for k, v in profile.fill_rates.items()}}
    q.execute("""INSERT INTO data_quality_snapshots(supplier_id,crawl_run_id,products_seen,products_parsed,metrics,anomaly_codes,critical)
        VALUES(%s,%s,%s,%s,%s::jsonb,%s,%s)""", (supplier_id, run_id, profile.products_seen, profile.products_parsed,
                                               json.dumps(metrics), list(anomaly.codes), anomaly.critical))
    if anomaly.critical:
        q.execute("""INSERT INTO crawl_errors(crawl_run_id,supplier_id,url,error_type,message,details)
            VALUES(%s,%s,%s,'DATA_QUALITY_ANOMALY',%s,%s::jsonb)""",
                  (run_id, supplier_id, base_url, ', '.join(anomaly.codes), json.dumps(anomaly.evidence, ensure_ascii=False)))
    states = Counter()
    if count_missing:
        states = _missing(q, supplier_id, run_id, owner, summary, MissingPolicy.from_mapping(
            effective_crawl_settings(crawl_settings)['missing_policy']), observed_at, anomaly.critical)
    return {'status': 'RECORDED', 'compared': previous is not None, 'critical': anomaly.critical, 'codes': list(anomaly.codes),
            'products_seen': profile.products_seen, 'previous_seen': previous.products_seen if previous else None,
            'fill_rates': dict(profile.fill_rates), 'missing_counted': count_missing and not anomaly.critical,
            'missing_states': dict(states)}


def _missing(q, supplier_id, run_id, owner, summary, policy, observed_at, guarded):
    states = Counter()
    seen = [e['source_product_id'] for e in summary['seen'].values()]
    q.execute("""UPDATE missing_observations SET consecutive_confirmed=0,state='ACTIVE',last_evidence_type='SEEN',
            first_missing_at=NULL,last_observed_at=%s,last_crawl_run_id=%s,history=history||%s::jsonb
        WHERE source_product_id=ANY(%s) AND consecutive_confirmed>0""",
              (observed_at, run_id, json.dumps([_event(run_id, owner, 'SEEN', observed_at, True)]), seen))
    for entry, evidence in summary['gone'].values():
        q.execute("""SELECT consecutive_confirmed,state,coalesce(last_evidence_type,'SEEN'),history @> %s::jsonb
            FROM missing_observations WHERE source_product_id=%s FOR UPDATE""",
                  (json.dumps([{'owner_job_id': owner}]), entry['source_product_id']))
        row = q.fetchone()
        if row and row[3]:
            continue  # The same queue is one confirmation, however often it is read.
        old = MissingState(*row[:3]) if row else MissingState()
        new = observe_missing(old, evidence, policy=policy, anomaly_guarded=guarded)
        states[new.state] += 1
        event = json.dumps([_event(run_id, owner, evidence, observed_at, not guarded)])
        q.execute("""INSERT INTO missing_observations(source_product_id,consecutive_confirmed,last_evidence_type,state,
                first_missing_at,last_observed_at,last_crawl_run_id,history)
            SELECT id,%s,%s,%s,%s,%s,%s,%s::jsonb FROM source_products WHERE id=%s AND supplier_id=%s
            ON CONFLICT(source_product_id) DO UPDATE SET consecutive_confirmed=EXCLUDED.consecutive_confirmed,
                last_evidence_type=EXCLUDED.last_evidence_type,state=EXCLUDED.state,
                first_missing_at=coalesce(missing_observations.first_missing_at,EXCLUDED.first_missing_at),
                last_observed_at=EXCLUDED.last_observed_at,last_crawl_run_id=EXCLUDED.last_crawl_run_id,
                history=missing_observations.history||EXCLUDED.history""",
                  (new.consecutive_confirmed, evidence, new.state, None if guarded else observed_at, observed_at, run_id,
                   event, entry['source_product_id'], supplier_id))
    return states


def _event(run_id, owner, evidence, observed_at, changed):
    return {'crawl_run_id': run_id, 'owner_job_id': owner, 'evidence_type': evidence,
            'observed_at': observed_at.isoformat(), 'counter_changed': changed}
