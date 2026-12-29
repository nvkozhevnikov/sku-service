from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
import logging
import os
import threading
import time
from typing import Callable

from universal_supplier.postgres import PostgresConfig
from .adapter_registry import AdapterRegistry, default_adapter_registry
from .heartbeat import HeartbeatRecorder
from .queue import CrawlJob, PostgresDomainLease, PostgresJobQueue

LOGGER = logging.getLogger(__name__)


class Orchestrator:
    def __init__(self, config: PostgresConfig, *, queue: PostgresJobQueue | None = None,
                 registry: AdapterRegistry | None = None, max_parallel_supplier_jobs: int = 2,
                 poll_seconds: float = 2.0, lease_factory: Callable | None = None, heartbeat=None) -> None:
        if max_parallel_supplier_jobs < 1:
            raise ValueError("max_parallel_supplier_jobs must be positive")
        self.config = config
        self.queue = queue or PostgresJobQueue(config)
        self.registry = registry or default_adapter_registry()
        self.max_parallel = max_parallel_supplier_jobs
        self.poll_seconds = poll_seconds
        self.lease_factory = lease_factory or (lambda domain: PostgresDomainLease(config, domain))
        self.pool = ThreadPoolExecutor(max_workers=max_parallel_supplier_jobs, thread_name_prefix="supplier-job")
        self.active: set[Future] = set()
        self.recover_interval_seconds = 60.0; self._last_recover: float | None = None
        self.heartbeat = heartbeat

    def recover(self) -> int:
        self._last_recover = time.monotonic()
        return self.queue.recover_stale()

    def _run_job(self, job: CrawlJob) -> None:
        try:
            self._run_job_with_lease(job)
        except Exception as error:
            # Lease acquisition and cleanup used to sit outside the runner's
            # exception boundary. A failed Future must never vanish as RUNNING.
            from .transport_diagnostics import exception_evidence,safe_message
            from . import automation_execution
            import json
            evidence={'job_id':job.id,'supplier_code':job.supplier_code,
                      'stage':'WORKER_BOUNDARY','diagnostics':exception_evidence(error)}
            LOGGER.error('worker boundary failed: %s',json.dumps(evidence))
            session=automation_execution.ACTIVE
            if session is not None:
                from .source_hourly import atomic_text
                session.fail('AUTOMATION_WORKER_BOUNDARY_FAILED')
                atomic_text(session.folder/('WORKER_FAILURE_'+str(job.id)+'.json'),json.dumps(evidence))
            self._complete(job,'failed',error_message='WORKER_BOUNDARY_FAILED:'+type(error).__name__+':'+safe_message(error))
            raise

    def _run_job_with_lease(self, job: CrawlJob) -> None:
        if not self.registry.supports(job.adapter_name, job.crawl_type):
            self.queue.complete(
                job.id, "failed",
                error_message=f"UNSUPPORTED_CRAWL_TYPE: {job.adapter_name} does not support {job.crawl_type}",
            )
            return
        with ExitStack() as locks:
            lease = locks.enter_context(self.lease_factory(job.domain))
            if not lease.acquired:
                self.queue.complete(job.id, "skipped_locked", error_message="SAME_DOMAIN_LOCK_NOT_ACQUIRED")
                return
            # Every other trusted domain needs its own lock. A busy one is simply
            # not used by this job: a redirect to it is refused before the request.
            from universal_supplier.source_access import frozen_access, host_key
            access = frozen_access(job.settings_snapshot.get('source_input'))
            extra = {}
            for host in access['domains']['trusted'][1:] if access else ():
                other = locks.enter_context(self.lease_factory(host_key(host)))
                if other.acquired:
                    extra[host_key(host)] = other
            from .manual_collection import running_manually
            if running_manually(job) and not self.queue.heartbeat(job.id):
                # A delayed process may acquire the host lock after its queue
                # entry was closed. Check ownership before the runner starts.
                return
            stop = threading.Event()
            lost = threading.Event()

            def heartbeat() -> None:
                while not stop.wait(max(1.0, self.queue.lease_seconds / 3)):
                    try:ok=self.queue.heartbeat(job.id)
                    except Exception:ok=False
                    if not ok:
                        lost.set()
                        return

            heart = threading.Thread(target=heartbeat, daemon=True)
            heart.start()
            try:
                runner = self.registry.resolve(job.adapter_name)
                from .source_runtime import LEASED_HOST,LEASED_EXTRA,LEASE_ALIVE
                token=LEASED_HOST.set(job.domain)
                extra_token=LEASED_EXTRA.set(frozenset(extra))
                def alive():
                    for held in (lease,*extra.values()):
                        connection=getattr(held,'connection',None)
                        if lost.is_set() or not held.acquired:return False
                        if connection is None:continue
                        try:
                            # SELECT proves the lock-owning session is alive before
                            # each source request; a closed advisory lease stops I/O.
                            with connection.cursor() as cursor:cursor.execute('SELECT 1')
                            if connection.closed:return False
                        except Exception:
                            lost.set();return False
                    return True
                lease_token=LEASE_ALIVE.set(alive)
                try:result = runner(job, self.config)
                finally:
                    LEASE_ALIVE.reset(lease_token);LEASED_EXTRA.reset(extra_token);LEASED_HOST.reset(token)
            except Exception as error:
                self._complete(job, "failed", error_message=f"{type(error).__name__}: {str(error)[:2000]}")
            else:
                details={}
                if 'termination_reason' in result or 'discovery_complete' in result:
                    details['error_message']=(f"status={result.get('status','succeeded')}; "
                        f"termination_reason={result.get('termination_reason') or 'none'}; "
                        f"discovery_complete={str(result.get('discovery_complete')).lower()}")[:2000]
                self._complete(job, result.get("status", "succeeded"), crawl_run_id=result.get("crawl_run_id"), **details)
            finally:
                stop.set()
                heart.join(timeout=1)

    def _complete(self, job: CrawlJob, status: str, **kwargs) -> None:
        try:
            self.queue.complete(job.id, status, **kwargs)
        except RuntimeError:
            # Usually the lease expired and recover_stale() already marked the job stale_failed;
            # keep that verdict but record the result we could not store.
            LOGGER.error("job %s finished as %s but could not be completed (already stale?): %s",
                         job.id, status, kwargs, exc_info=True)

    @staticmethod
    def _log_failure(job_id: int, future: Future) -> None:
        # _run_job handles runner errors itself; anything escaping it (lease,
        # queue.complete) would otherwise vanish silently with the future.
        if future.cancelled():
            return
        error = future.exception()
        if error is not None:
            LOGGER.error("supplier job %s crashed outside the runner", job_id, exc_info=error)

    def tick(self) -> int:
        if self._last_recover is None or time.monotonic() - self._last_recover >= self.recover_interval_seconds:
            self.recover()
        completed={future for future in self.active if future.done()}
        self.active-=completed
        for future in completed:
            # Consume unexpected task exceptions instead of silently dropping
            # them and claiming more jobs until their database leases expire.
            try:future.result()
            except Exception as error:
                from . import automation_execution
                from .transport_diagnostics import exception_evidence
                import json
                if automation_execution.ACTIVE is not None:
                    automation_execution.ACTIVE.fail('AUTOMATION_WORKER_TASK_FAILED')
                LOGGER.error('unexpected supplier worker task failure: %s',json.dumps(exception_evidence(error)))
                raise
        submitted = 0
        while len(self.active) < self.max_parallel:
            job = self.queue.claim_next()
            if job is None:
                break
            future = self.pool.submit(self._run_job, job)
            future.add_done_callback(lambda done, job_id=job.id: self._log_failure(job_id, done))
            self.active.add(future)
            submitted += 1
        return submitted

    def run_forever(self) -> None:
        while True:
            try:
                self.tick()
            except Exception as error:
                LOGGER.exception("orchestrator tick failed; retrying")
                if self.heartbeat: self.heartbeat.record(error)
            else:
                if self.heartbeat: self.heartbeat.record()
            time.sleep(self.poll_seconds)


def main() -> None:
    config = PostgresConfig.from_env()
    maximum = int(os.environ.get("MAX_PARALLEL_SUPPLIER_JOBS", "2"))
    orchestrator = Orchestrator(config, max_parallel_supplier_jobs=maximum)
    orchestrator.heartbeat = HeartbeatRecorder(config, "orchestrator", orchestrator.poll_seconds)
    orchestrator.run_forever()


if __name__ == "__main__":
    main()
