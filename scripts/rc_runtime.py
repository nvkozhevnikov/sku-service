"""Permanent main UI and independent native competitor runner.

The serving path uses only rc_verify_vi_20261019 through separate
supplier/competitor runtime credentials.
"""
from pathlib import Path
import json,os,sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ['STERBRUST_UNIFIED_RC']='YES'
os.environ['CONTROL_PLANE_SKIP_DEFAULT_APP']='YES'
from universal_supplier.postgres import PostgresConfig

def config():
    """Partner pilot worker only: owner role on the pinned target, no stored password."""
    from universal_supplier.partner_pilot import DATABASE
    return PostgresConfig(*DATABASE,'rc_owner',None,'disable')

def build_app():
    """Main supplier app plus independent native competitor service/collector."""
    from competitor_intel.main_runtime import configure, services, session_secret
    configure()
    os.environ['SESSION_SIGNING_SECRET']=session_secret()
    from supplier_panel import build_app as supplier_app
    monitoring, collection = services()
    return supplier_app(competitor_service=monitoring,competitor_collection=collection)

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--stop-competitors',action='store_true');parser.add_argument('--competitor-preflight',action='store_true');parser.add_argument('--collect-competitors',action='store_true');parser.add_argument('--scheduled-competitors',action='store_true');parser.add_argument('--source',choices=sorted(__import__('competitor_intel.execution',fromlist=['SOURCES']).SOURCES));parser.add_argument('--max-pages',type=int);parser.add_argument('--pilot-work-one',action='store_true');args=parser.parse_args()
    from universal_supplier.log_setup import configure_logging
    configure_logging()
    if sum((args.stop_competitors,args.competitor_preflight,args.collect_competitors,args.scheduled_competitors))>1:parser.error('Choose one competitor action')
    if args.stop_competitors:
        from competitor_intel.main_runtime import configure,services
        configure();_,collection=services();print(json.dumps(collection.request_stop()))
    elif args.competitor_preflight:
        from competitor_intel.main_runtime import configure,services
        configure();_,collection=services();repo=collection.repository()
        try:
            identity=repo.store.query("SELECT current_database() database,current_user role,inet_server_port() port,current_setting('search_path') search_path")[0]
            print(json.dumps({'identity':identity,'enabled_sources':sorted(repo.enabled_sources()),'HTTP':0,'collection_started':False}))
        finally:repo.close()
    elif args.collect_competitors or args.scheduled_competitors:
        from competitor_intel.main_runtime import configure, services
        configure();_, collection=services()
        try:
            result=collection.run('SCHEDULED' if args.scheduled_competitors else 'CLI_MANUAL',[args.source] if args.source else None,args.max_pages)
        except (ValueError,KeyError,FileNotFoundError,json.JSONDecodeError):
            result={'status':'CONFIG_ERROR','exit_code':4,'reason':'EXECUTION_CONFIGURATION_UNAVAILABLE'}
        except Exception:
            result={'status':'FAILED','exit_code':2,'reason':'EXECUTION_UNAVAILABLE'}
        print(json.dumps(result,ensure_ascii=False,default=str));raise SystemExit(result['exit_code'])
    elif args.pilot_work_one:
        from universal_supplier.partner_pilot import enabled
        if not enabled():raise PermissionError('PILOT_MODE_REQUIRED')
        from universal_supplier.control_plane.orchestrator import Orchestrator
        from universal_supplier.control_plane.queue import PostgresJobQueue
        import time
        q=PostgresJobQueue(config());worker=Orchestrator(config(),queue=q,max_parallel_supplier_jobs=1)
        try:
            until=time.monotonic()+180
            while time.monotonic()<until:
                job=q.claim_next()
                if job:
                    worker._run_job(job);break
                time.sleep(1)
            else:raise TimeoutError('No approved pilot enqueued')
        finally:worker.pool.shutdown(wait=True)
    else:
        import uvicorn
        uvicorn.run(build_app(),host='127.0.0.1',port=58161)
