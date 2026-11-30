import json,os,time,sys,subprocess,socket,signal
from pathlib import Path
import pytest
from competitor_intel.execution import CollectionService,settings,execution_lock
from competitor_intel.worker_dispatch import liveness,process_identity,load

def _breakaway_allowed():
    """The worker spawns with CREATE_BREAKAWAY_FROM_JOB so it outlives the UI.

    Hosted CI runners (GitHub Actions Windows) wrap every process in a job that
    forbids breakaway; the spawn then fails closed by design. Real-process tests
    need a host where breakaway is allowed (the operator workstation).
    """
    if os.name!='nt':return True
    try:
        proc=subprocess.Popen([sys.executable,'-c','pass'],creationflags=subprocess.CREATE_NO_WINDOW|subprocess.CREATE_BREAKAWAY_FROM_JOB)
    except OSError:return False
    proc.wait(30);return True


needs_breakaway=pytest.mark.skipif(not _breakaway_allowed(),reason='host job object forbids CREATE_BREAKAWAY_FROM_JOB (hosted CI)')


def fixture_service(path,**spec):
    path.mkdir(parents=True,exist_ok=True)
    (path/'fixture.json').write_text(json.dumps({'mode':'ISOLATED_FIXTURE_ONLY',**spec}),encoding='utf-8')
    cfg=settings();cfg.update(enabled=False,selected_sources=['metalmaster'],max_runtime=30,max_pages_per_source=1)
    (path/'schedule.json').write_text(json.dumps(cfg),encoding='utf-8')
    return CollectionService(None,path/'schedule.json',path,fixture_spec=path/'fixture.json')

def wait_for(fn,seconds=12):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        value=fn()
        if value:return value
        time.sleep(.05)
    raise AssertionError('Fixture condition timed out')

def test_pid_reuse_and_unknown_are_not_alive(monkeypatch):
    import competitor_intel.worker_dispatch as d
    old={'pid':1,'created':1,'executable':'worker'}
    monkeypatch.setattr(d,'process_identity',lambda pid:{**old,'created':2})
    assert liveness(old)=='PID_REUSED'
    monkeypatch.setattr(d,'process_identity',lambda pid:None);assert liveness(old)=='GONE'
    assert liveness({'pid':1,'unknown':True})=='UNKNOWN'

def test_scheduler_disabled_and_bad_selection_do_not_spawn(tmp_path):
    s=fixture_service(tmp_path)
    assert s.submit('SCHEDULED')['reason']=='SCHEDULER_DISABLED'
    with pytest.raises(ValueError):s.submit('OPERATOR_UI',['not_a_source'],1)
    assert not (tmp_path/'worker-dispatch.json').exists()

def test_existing_kernel_lock_blocks_submission(tmp_path):
    s=fixture_service(tmp_path)
    with execution_lock(tmp_path):assert s.submit('OPERATOR_UI')['status']=='SKIP_ALREADY_RUNNING'
    assert not (tmp_path/'worker-dispatch.json').exists()

def test_fixture_backend_cannot_use_business_runtime(tmp_path):
    from competitor_intel.execution import ROOT
    with pytest.raises(ValueError):CollectionService(None,None,ROOT/'competitor-data/collection',fixture_spec=tmp_path/'fixture.json')

@needs_breakaway
def test_failed_worker_finalizes_without_secret_leak(tmp_path):
    s=fixture_service(tmp_path,fail=True);result=s.submit('OPERATOR_UI',['metalmaster'],1)
    assert result['status']!='FAILED' or result.get('run_id')
    done=wait_for(lambda:(r:=load(tmp_path/'last-run.json')) and r['status']=='FAILED' and r)
    assert done['origin']=='OPERATOR_UI' and done['finished_at'] and done['run_id']==1
    assert done['errors'][0]['reason']=='RuntimeError'
    wait_for(lambda:liveness(done['worker_identity'])!='ALIVE')
    assert fixture_service(tmp_path,fail=True).view()['last']['status']=='FAILED'

def test_bootstrap_orphan_is_not_automatically_restarted(tmp_path):
    s=fixture_service(tmp_path)
    (tmp_path/'fixture-runs.json').write_text(json.dumps([{'id':1,'status':'RUNNING'}]))
    assert s.submit('OPERATOR_UI')['status']=='START_BLOCKED_ORPHAN'
    assert not (tmp_path/'worker-dispatch.json').exists()

def test_spawn_failure_is_persistent_and_does_not_create_run(monkeypatch,tmp_path):
    s=fixture_service(tmp_path)
    monkeypatch.setattr(subprocess,'Popen',lambda *a,**kw:(_ for _ in ()).throw(OSError('private-text')))
    assert s.submit('OPERATOR_UI')['reason']=='WORKER_SPAWN_FAILED'
    assert s.view()['active']['status']=='FAILED'
    assert 'private-text' not in (tmp_path/'worker-dispatch.json').read_text()
    assert not (tmp_path/'fixture-runs.json').exists()

def test_pending_start_reservation_blocks_cli_and_second_UI(tmp_path):
    from competitor_intel.execution import atomic_json
    s=fixture_service(tmp_path)
    atomic_json(tmp_path/'worker-dispatch.json',{'request_id':'reserved','status':'STARTING','launcher_identity':process_identity(os.getpid())})
    assert s.submit('OPERATOR_UI')['status']=='SKIP_ALREADY_RUNNING'
    assert s.run('CLI_MANUAL')['status']=='SKIP_ALREADY_RUNNING'
    assert not (tmp_path/'fixture-runs.json').exists()

@needs_breakaway
@pytest.mark.skipif(os.name != 'nt' and not Path('/proc/self/stat').exists(),
                    reason='worker_dispatch.process_identity reads Win32 or Linux /proc (not macOS)')
def test_actual_worker_disappearance_is_orphan_not_UI_failure(tmp_path):
    s=fixture_service(tmp_path);s.submit('OPERATOR_UI',['metalmaster'],1)
    wait_for(lambda:load(tmp_path/'fixture-entered.json'));active=s.view()['active'];identity=active['worker_identity']
    os.kill(identity['pid'],signal.SIGTERM);wait_for(lambda:liveness(identity)=='GONE')
    # Exit-code visibility may precede final kernel-handle teardown on Windows.
    view=wait_for(lambda:(v:=s.view()) and v['run_health']=='ORPHANED' and v)
    assert not view['running']
    assert view['active']['status']=='RUNNING'
    assert s.submit('OPERATOR_UI')['status']=='START_BLOCKED_ORPHAN'
    assert len(json.loads((tmp_path/'fixture-runs.json').read_text()))==1
