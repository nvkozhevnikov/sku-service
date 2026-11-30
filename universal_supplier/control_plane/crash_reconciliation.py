"""Operator crash reconciliation for one closed manual job.

When a worker dies (server reboot, out of memory), its checkpoint keeps the
claims it had in flight as UNCERTAIN and the job cannot resume. The caller
proves no worker is alive (expired lease, domain advisory lock held in this
transaction) and that the job is the supplier's latest. Then each claim gets
one of two proofs:

- a discovery node (sitemap or category page) writes no SQL; its result lives
  only in the discovery checkpoint, so a new GET is the same as the first one;
- a product card re-enters the queue only when SQL shows that nothing from this
  URL was committed since the crashed run started: no HTTP capture, no
  source product seen/created/updated, no price observation, no change history.

Claims without proof stay in flight; resume then stays blocked as before.
"""
from .source_resume import SourceCheckpoint
from .source_runtime import evidence_root, job_dir


def _product_sql_absent(cursor, code, url, run_id, started_at):
    from universal_supplier.http_capture import public_transport_url
    urls = sorted({url, public_transport_url(url)})
    cursor.execute(
        """SELECT
             EXISTS(SELECT 1 FROM supplier_http_captures c JOIN suppliers s ON s.id=c.supplier_id
                    WHERE s.code=%(code)s AND (c.requested_url=ANY(%(urls)s) OR c.final_url=ANY(%(urls)s))
                      AND c.observed_at>=%(started)s),
             EXISTS(SELECT 1 FROM source_products sp JOIN suppliers s ON s.id=sp.supplier_id
                    WHERE s.code=%(code)s AND (sp.source_url=ANY(%(urls)s) OR sp.canonical_url=ANY(%(urls)s))
                      AND (sp.created_at>=%(started)s OR sp.updated_at>=%(started)s OR sp.last_seen_at>=%(started)s
                           OR EXISTS(SELECT 1 FROM offer_commercial_observations o
                                     WHERE o.source_product_id=sp.id AND o.observed_at>=%(started)s)
                           OR EXISTS(SELECT 1 FROM entity_change_history h
                                     WHERE h.source_product_id=sp.id AND h.crawl_run_id=%(run)s)))""",
        {'code': code, 'urls': urls, 'started': started_at, 'run': run_id})
    capture, product = cursor.fetchone()
    return not capture and not product


def reconcile(cursor, code, owner_job_id, input_sha256, run_id, run_started_at):
    """Return {'requeued': [...], 'still_uncertain': [...]} for the owner's checkpoints."""
    from .source_discovery import validate_node
    from .source_jobs import validate_url
    requeued, uncertain = [], []
    proof_base = {'run_id': run_id, 'run_started_at': run_started_at.isoformat(), 'sql_absent': True}
    product_path = job_dir(code, owner_job_id) / 'checkpoint.json'
    if product_path.is_file():
        cp = SourceCheckpoint(evidence_root(), code, owner_job_id, input_sha256,
                              validator=lambda u: validate_url(code, u), lease_acquired=True)
        proofs = {}
        for url in list(cp.state['inflight']):
            if _product_sql_absent(cursor, code, url, run_id, run_started_at):
                proofs[url] = {**proof_base, 'kind': 'PRODUCT_SQL_ABSENT'}
            else:
                uncertain.append(url)
        if proofs:
            cp.reconcile_crashed_claims(proofs)
            requeued.extend(proofs)
    discovery_path = evidence_root() / 'discovery' / code / ('job-' + str(owner_job_id)) / 'checkpoint.json'
    if discovery_path.is_file():
        discovery = SourceCheckpoint(evidence_root() / 'discovery', code, owner_job_id, input_sha256,
                                     validator=lambda u: validate_node(code, u), lease_acquired=True)
        proofs = {url: {**proof_base, 'kind': 'DISCOVERY_NODE_WRITES_NO_SQL'} for url in discovery.state['inflight']}
        if proofs:
            discovery.reconcile_crashed_claims(proofs)
            requeued.extend(proofs)
    return {'requeued': requeued, 'still_uncertain': uncertain}
