"""Run exactly one authenticated UI job through the existing Orchestrator."""
import argparse
from datetime import datetime, timezone
import json
import logging
import os
import time
from time import monotonic
from .manual_collection import MANUAL_EXECUTION, verify, require
from .runtime_config import runtime_config, guarded_connect
from .queue import PostgresJobQueue

LOGGER = logging.getLogger(__name__)


def matching_apply_flag(environ=None):
    """Carry the deployment's matching-write approval into the worker.

    Only an explicit YES in the service environment allows SQL writes of
    automatic matching; anything else (missing, NO, typo) stays a dry run.
    """
    environ = os.environ if environ is None else environ
    return 'YES' if environ.get('STERBRUST_RC_MATCHING_APPLY_APPROVED') == 'YES' else 'NO'


def run(job_id):
    from competitor_intel.main_runtime import session_secret
    from .admin_store import PostgresAdminStore
    from .access_policy import allowed
    from .orchestrator import Orchestrator
    key=os.environ.get('SESSION_SIGNING_SECRET') or session_secret()
    cfg=runtime_config();queue=PostgresJobQueue(cfg,connection_factory=guarded_connect)
    def validate(snapshot):
        proof=verify(snapshot,key)
        user=PostgresAdminStore(cfg,connection_factory=guarded_connect).user_by_id(proof['actor_id'])
        require(user and user.is_active and not user.must_change_password and
            user.role==proof['actor_role'] and user.session_version==proof['actor_sv'] and
            allowed(user,'supplier.manage'),'Доступ пользователя отозван')
        with guarded_connect(cfg,autocommit=True) as c:
            copies=c.execute("SELECT count(*) FROM crawl_jobs WHERE settings_snapshot->'manual_collection'->>'nonce'=%s AND status<>'skipped_already_queued'",(proof['nonce'],)).fetchone()[0]
            require(copies==1,'Повтор подтверждения запуска запрещён')
            actual=c.execute('SELECT id,catalog_product_id FROM source_products WHERE id=ANY(%s) ORDER BY id',
                ([r[0] for r in proof['mappings']],)).fetchall()
        require([list(r) for r in actual]==proof['mappings'],'Существующие связи изменились')
        return proof
    with guarded_connect(cfg,autocommit=True) as c:
        row=c.execute("SELECT settings_snapshot,status FROM crawl_jobs WHERE id=%s",(job_id,)).fetchone()
    if not row or row[1] != 'queued':
        LOGGER.info('manual_job_skipped job=%s status=%s', job_id, row[1] if row else 'MISSING')
        return
    proof=validate(row[0])
    os.environ.update(STERBRUST_UNIFIED_RC='YES',STERBRUST_SOURCE_RUNTIME_ENABLED='YES',
        STERBRUST_ALLOW_SUPPLIER_HTTP='YES',STERBRUST_ALLOW_SOURCE_WRITES='YES',
        STERBRUST_RC_MATCHING_APPLY_APPROVED=matching_apply_flag(),SCHEDULER_ENABLED='NO',
        STERBRUST_APPROVED_HOST_POLICIES=json.dumps(proof['policies']))
    job=None
    deadline = datetime.fromisoformat(proof.get('start_by',proof['expires_at']))
    def validate_for_claim(snapshot):
        current=validate(snapshot)
        require(datetime.now(timezone.utc)<deadline,'MANUAL_WAITING_EXPIRED')
        return current
    while datetime.now(timezone.utc) < deadline:
        job=queue.claim_next(job_id=job_id,manual_validator=validate_for_claim,
                             manual_max_parallel=proof.get('max_parallel_suppliers'))
        if job:break
        with guarded_connect(cfg,autocommit=True) as c:
            status = c.execute('SELECT status FROM crawl_jobs WHERE id=%s', (job_id,)).fetchone()
        if status != ('queued',):
            return
        time.sleep(3)
    if not job:
        LOGGER.warning('manual_job_not_started job=%s reason=MANUAL_WAITING_EXPIRED', job_id)
        queue.fail_waiting_manual_job(job_id, 'MANUAL_WAITING_EXPIRED')
        return
    worker=Orchestrator(cfg,queue=queue,max_parallel_supplier_jobs=1)
    token=MANUAL_EXECUTION.set(job.id)
    started=monotonic()
    LOGGER.info('manual_job_started job=%s supplier=%s actor=%s', job.id, getattr(job, 'supplier_code', None), proof.get('actor_id'))
    try:
        worker._run_job(job)
        validate(job.settings_snapshot)
    finally:
        MANUAL_EXECUTION.reset(token)
        worker.pool.shutdown(wait=True)
        try:
            from .resource_guard import peak_rss_mb
            peak=peak_rss_mb()
            queue.record_worker_peak(job.id, peak)
        except Exception:
            peak=None  # sizing evidence only; never changes the job outcome
        LOGGER.info('manual_job_finished job=%s supplier=%s seconds=%.0f peak_rss_mb=%s',
                    job.id, getattr(job, 'supplier_code', None), monotonic()-started, peak)


if __name__=='__main__':
    from universal_supplier.log_setup import configure_logging
    from .transport_diagnostics import technical_code
    configure_logging()
    p=argparse.ArgumentParser();p.add_argument('--job-id',type=int,required=True);args=p.parse_args()
    try:run(args.job_id)
    except Exception as error:
        # Do not print private data or change a job claimed by another process.
        # Only the exception type and a technical code reach the log.
        LOGGER.error('manual_worker_refused job=%s error_type=%s reason=%s', args.job_id,
                     type(error).__name__, technical_code(str(error)) or 'UNCLASSIFIED')
        try:
            cfg=runtime_config()
            queue = PostgresJobQueue(cfg, connection_factory=guarded_connect)
            queue.fail_waiting_manual_job(args.job_id, 'MANUAL_WORKER_REFUSED')
        finally:raise SystemExit(1)
