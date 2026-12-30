"""Actual nine parsers + host fetch + checkpoint; fake network/SQL only."""
from dataclasses import replace
from datetime import datetime,timezone
from pathlib import Path
import json,socket,threading
from unittest.mock import patch
import pytest
from test_source_jobs import saved_case,job_for,deny
from test_host_fetch import Clock
from universal_supplier.control_plane.source_jobs import SOURCES,make_source_runner,parse_existing
from universal_supplier.control_plane.source_runtime import LEASED_HOST,run_source,job_dir,engine_fingerprint
from universal_supplier.control_plane.source_discovery import HOSTS,root_urls
from offline_host_profiles import approved_policy as compile_policy,approval_for
from universal_supplier.control_plane.queue import CrawlJob
from universal_supplier.http_capture import HttpResponse

class Backend:
    def __init__(self):self.saved={};self.writes=[];self.matches=[];self.summaries=[];self.fail=None
    def start(self,job,mode):return 80+job.id
    def persist(self,product,capture):
        if self.fail=='before':raise RuntimeError('TEST_INTERRUPT_BEFORE_COMMIT')
        self.saved[capture.fingerprint]=capture;self.writes.append(capture)
        if self.fail=='after':raise RuntimeError('TEST_INTERRUPT_AFTER_COMMIT')
        return {'exact_noop':False}
    def persist_family(self,products,capture):
        if self.fail=='before':raise RuntimeError('TEST_INTERRUPT_BEFORE_COMMIT')
        self.saved[capture.fingerprint]=capture;self.writes.append(capture)
        self.family_writes=getattr(self,'family_writes',[])+[sorted(p.site_internal_id for p in products)]
        if self.fail=='after':raise RuntimeError('TEST_INTERRUPT_AFTER_COMMIT')
        return {'exact_noop':False}
    def probe(self,entry,receipt):return 'COMMITTED' if receipt and receipt.get('capture_fingerprint') in self.saved else 'NOT_FOUND' if receipt else 'UNKNOWN'
    def matching(self,ids):
        self.matches.append(ids);return {'total':len(ids),'status':'succeeded','matching_applied':True,'f01_f03_enforced':True,'existing_ids_preserved':True}
    def progress(self,s):self.summaries.append(s)
    def finish(self,s):self.result=s
    def close(self):pass

@pytest.fixture(autouse=True)
def isolation(monkeypatch,tmp_path):
    monkeypatch.setenv('STERBRUST_SOURCE_RUNTIME_ENABLED','YES')
    monkeypatch.setenv('STERBRUST_ALLOW_SUPPLIER_HTTP','YES')
    monkeypatch.setenv('STERBRUST_ALLOW_SOURCE_WRITES','YES')
    monkeypatch.setenv('SOURCE_RUNNER_EVIDENCE_ROOT',str(tmp_path/'evidence'))
    monkeypatch.setattr(socket.socket,'connect',deny);monkeypatch.setattr(socket,'getaddrinfo',deny)
    monkeypatch.setattr('psycopg.connect',deny)

def setup(code,mode='REFRESH',*,status=200,robots='User-agent: *\nAllow: /\n',backend=None,config=None,
          new_search=False,known_card=False,all_known=False,redirect_to_known=False,
          rate_options=None,respect_live_robots_pace=False,admin_pace_priority=False,
          intervesp_categories=(),cnc1_pagination=False,intervesp_card_responses=None,
          first_product_status=None,page=None,entry_id=None):
    from xml.sax.saxutils import escape
    from universal_supplier.control_plane.manual_collection import MANUAL_EXECUTION

    if code=='partner_st':
        from test_partner_pilot import html
        body,url,charset,_=html(1).encode(),'https://partner-st.ru/item-1/','utf-8',None
    elif code=='optimum':
        from test_optimum_source import HTML,URL
        body,url,charset,_=HTML.encode(),URL,'utf-8',None
    elif code=='ivstankomaster':
        from test_ivstankomaster import URL,card
        body,url,charset,_=card('<p>280600 (с НДС)</p>').encode(),URL,'utf-8',None
    elif code=='cnc1_metalcraft':
        from test_cnc1_metalcraft import BASE, ROOT, URL, card
        body,url,charset,_=card().encode(),URL,'utf-8',None
        second_category=BASE+ROOT+'zatochnye_stanki/'
        second_product=second_category+'stanok-2/'
    elif code=='stanko_tech':
        from test_stanko_tech import URL,card
        body,url,charset,_=card().encode(),URL,'utf-8',None
    elif code=='yumz':
        from test_yumz import URL, CARD
        body,url,charset,_=CARD.encode(),URL,'utf-8',None
    elif page is not None:
        body,url,charset=page
    elif code=='delta_tehno':
        from test_delta_tehno import URL, card
        body,url,charset,_=card().encode(),URL,'utf-8',None
    else:body,url,charset,_=saved_case(code)
    clock=Clock();calls=[];backend=backend or Backend()
    from universal_supplier.ltt_uss_capture import sanitise_for_charset
    clean=sanitise_for_charset(body,charset)
    if entry_id is not None:ext=entry_id
    else:
        product=parse_existing(code,clean.decode(),url);ext=product.external_id if code in ('kami','partner_st','optimum') else product.site_internal_id
    rate=compile_policy(code,'https://'+HOSTS[code],{'jitter_max_seconds':0, **(rate_options or {})})
    card_responses=intervesp_card_responses or {}
    refresh_entries=[{'url':address,'source_external_id':str(90000+i)}
                     for i,address in enumerate((*intervesp_categories,*card_responses))]
    refresh_entries.append({'url':url,'source_external_id':ext})
    value={'format':'source-runtime-input/v1','supplier_code':code,'mode':mode,
        'entries':refresh_entries if mode=='REFRESH' else [],
        'seeds':root_urls(code) if mode=='DISCOVERY' else [],'rate_policy':rate.snapshot(),'engine_sha256':engine_fingerprint()}
    job=CrawlJob(1,1,code,code,'https://'+HOSTS[code]+'/','manual','full','running',datetime.now(timezone.utc),
        {'source_input':value,'rate_settings':rate.snapshot(),'crawl_settings':{'collection_mode':mode,'persist_source_data':True,'max_products':max(5,len(refresh_entries)),'max_discovery_pages':5,'host_policy_approval':approval_for('https://'+HOSTS[code])}})
    base='https://'+HOSTS[code]
    known=url if all_known else base+'/known-card/'
    if new_search:
        from test_source_canary import CFG
        from universal_supplier.control_plane.source_canary import build_preview
        config=CFG
        crawl={'host_policy_approval':approval_for(base)}
        if respect_live_robots_pace:crawl['respect_live_robots_pace']=True
        if admin_pace_priority:crawl['admin_pace_priority']=True
        supplier=(code,code,base+'/',True,crawl,rate.snapshot())
        snapshot=build_preview(1,supplier,[],config,2 if cnc1_pagination else 1,'DISCOVERY',
                               discovery_known_urls=[known] if known_card or all_known else [])['snapshot']
        snapshot['manual_collection']={'robots_attempts':1}
        job=replace(job,settings_snapshot=snapshot)
        backend.matching=lambda ids:{'status':'succeeded','matching_applied':False}
    class Client:
        failed_product = False

        def get_validated(self,target,*,validator,timeout_seconds):
            validator(target);self.before_request(target);calls.append((target,clock.monotonic(),timeout_seconds))
            if target.endswith('/robots.txt'):
                return HttpResponse(target,200,'text/plain',robots if isinstance(robots,bytes) else robots.encode())
            if target == url and first_product_status is not None and not Client.failed_product:
                Client.failed_product = True
                return HttpResponse(target,first_product_status,'text/plain',b'temporary upstream error')
            if target in card_responses:
                return HttpResponse(target,200,'text/html; charset=utf-8',card_responses[target])
            if target in intervesp_categories:
                category_page=b'''<h1>Catalog category</h1><main class="section-catalog-main">
                    <div id="products-wrapper" itemtype="https://schema.org/ItemList">
                      <article class="product-wrapper" data-entity="item" itemprop="itemListElement"></article>
                    </div></main>'''
                return HttpResponse(target,200,'text/html; charset=utf-8',category_page)
            if code=='cnc1_metalcraft':
                from test_cnc1_metalcraft import CATEGORY, listing
                if target in root_urls(code):
                    content=(f'<h1 id="pagetitle">Станки</h1><div class="catalog_section_list">'
                             f'<a class="item_block_href" href="{CATEGORY}">Токарные станки</a>')
                    if cnc1_pagination:
                        content+=f'<a class="item_block_href" href="{second_category}">Заточные станки</a>'
                    content+='</div>'
                    return HttpResponse(target,200,'text/html',content.encode())
                if cnc1_pagination and target==second_category:
                    return HttpResponse(target,200,'text/html',listing(second_product).encode())
                if target==CATEGORY:
                    extra='<a rel="next" href="?PAGEN_2=2">2</a>' if cnc1_pagination else ''
                    return HttpResponse(target,200,'text/html',(listing(url)+extra).encode())
                if cnc1_pagination and target==second_product:
                    return HttpResponse(target,200,'text/html',card(second_product,identifier='75001').encode())
            if code=='stanko_tech':
                from test_stanko_tech import CATEGORY, listing
                if target in root_urls(code):
                    return HttpResponse(target,200,'text/html',listing(url=None,child=CATEGORY).encode())
                if target==CATEGORY:
                    return HttpResponse(target,200,'text/html',listing().encode())
            if code=='delta_tehno' and target.endswith('.xml'):
                from test_delta_tehno import INDEX, urlset
                content=INDEX if target in root_urls(code) else urlset(url)
                return HttpResponse(target,200,'application/xml',content)
            if target in root_urls(code):
                if code=='yumz':
                    content=f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{url}</loc></url></urlset>'
                elif code=='kami':
                    content=f'<div class="productCard"><a class="productCard__name" href="{url}">Machine</a></div>'
                elif code=='ivstankomaster':
                    content=f'<a href="{url}">Machine</a>'
                else:
                    locs=[known,url] if known_card else [url]
                    content='<urlset>'+''.join(f'<url><loc>{escape(loc)}</loc></url>' for loc in locs)+'</urlset>'
                return HttpResponse(target,200,'text/html' if code in ('kami','ivstankomaster') else 'application/xml',content.encode())
            if redirect_to_known:
                from urllib.request import Request
                from universal_supplier.http_capture import _BoundedRedirectHandler
                handler=_BoundedRedirectHandler(validator,self.before_request)
                handler.redirect_request(Request(target),None,302,'Found',{},known)
                pytest.fail('A new-card request must never follow a redirect to an old address')
            return HttpResponse(target,status,'text/html; charset='+charset,body,headers={'Retry-After':'120'})
    def run(j=job):
        token=LEASED_HOST.set(j.domain)
        manual_token=MANUAL_EXECUTION.set(j.id if j.settings_snapshot.get('manual_collection') else None)
        try:
            if j.settings_snapshot.get('manual_collection') or code in ('partner_st','optimum'):return run_source(j,config,client_factory=Client,backend_factory=lambda cfg,source:backend,clock=clock)
            return make_source_runner(code,transport_factory=Client,runtime_backend_factory=lambda cfg,source:backend,runtime_clock=clock)(j,config)
        finally:
            MANUAL_EXECUTION.reset(manual_token)
            LEASED_HOST.reset(token)
    return run,job,backend,calls,url


@pytest.mark.parametrize('code',(*SOURCES,'optimum','partner_st','ivstankomaster','cnc1_metalcraft','stanko_tech','yumz','delta_tehno'))
def test_manual_catalogue_products_retry_transient_http_with_actual_adapter(code):
    run,_,backend,calls,url=setup(code,'DISCOVERY',new_search=True,
                                 rate_options={'max_attempts':2},first_product_status=502)
    result=run()
    assert result['status']=='succeeded' and not result['termination_reason']
    assert result['remaining']==result['deferred']==0 and result['sql_committed']==1
    assert [target for target,_,_ in calls].count(url)==2
    assert [capture.requested_url for capture in backend.writes]==[url]
    assert result['request_issues'][0]['status']==502
    assert not result['matching_applied'] and not result['deactivation_allowed']


@pytest.mark.parametrize('code',(*SOURCES,'optimum','partner_st','ivstankomaster','cnc1_metalcraft','stanko_tech','yumz','delta_tehno'))
def test_manual_new_search_uses_real_adapter_after_discovery(code):
    robots='User-agent: *\nAllow: /\n'
    if code=='stanko_tech':
        robots='User-agent: * # Все роботы\nDisallow: /wp- # Служебное\n'.encode('cp1251')
    run,job,backend,calls,url=setup(code,'DISCOVERY',new_search=True,robots=robots)
    result=run()
    assert result['status']=='succeeded',result
    assert result['new_product_search'] and result['sql_committed']==len(backend.writes)==1
    assert result['canary']['product_requests']==[url]
    assert result['canary']['robots_requests']==1
    assert not result['deactivation_allowed'] and not result['matching_applied']
    if code=='cnc1_metalcraft':
        from test_cnc1_metalcraft import CATEGORY
        assert [target for target,_,_ in calls]==['https://cnc1.ru/robots.txt',*root_urls(code),CATEGORY,url]
    if code=='stanko_tech':
        from test_stanko_tech import CATEGORY
        assert [target for target,_,_ in calls]==['https://stanko-tech.ru/robots.txt',*root_urls(code),CATEGORY,url]


def test_cnc1_pagination_skips_followup_and_saves_cards_from_both_sections():
    from test_cnc1_metalcraft import BASE, CATEGORY, CODE, ROOT
    from universal_supplier.control_plane.source_runtime import evidence_root

    run,_,backend,calls,first_product=setup(CODE,'DISCOVERY',new_search=True,cnc1_pagination=True)
    second_section=BASE+ROOT+'zatochnye_stanki/'
    second_product=second_section+'stanok-2/'
    result=run()
    assert result['status']=='partial' and result['termination_reason'] is None
    assert not result['discovery_complete'] and not result['collection_complete']
    assert result['remaining']==result['discovery_remaining']==0
    assert result['sql_committed']==len(backend.writes)==2
    assert not result['deactivation_allowed'] and not result['matching_applied']
    assert result['skipped_pagination_sections']==[CATEGORY]
    assert [target for target,_,_ in calls]==[
        BASE+'/robots.txt',BASE+ROOT,CATEGORY,second_section,first_product,second_product]
    manifest=json.loads(Path(result['manifest']).read_text(encoding='utf-8'))
    assert not manifest['traversal_finished'] and manifest['skipped_pagination_sections']==[CATEGORY]
    checkpoint=evidence_root()/'discovery'/CODE/'job-1'/'checkpoint.json'
    state=json.loads(checkpoint.read_text(encoding='utf-8'))
    assert state['discovery_finished'] and not state['inflight'] and not state['frontier']
    assert state['discovery_receipts'][CATEGORY]['pagination_skipped'] is True


@pytest.mark.parametrize('all_known',[False,True])
def test_new_search_skips_active_urls_before_counting_towards_card_limit(all_known):
    run,_,backend,calls,url=setup('partner_st','DISCOVERY',new_search=True,
                                  known_card=True,all_known=all_known)
    result=run()
    assert result['status']=='succeeded',result
    expected=[] if all_known else [url]
    assert result['canary']['product_requests']==expected
    assert result['found']==len(backend.writes)==len(expected)
    assert [target for target,_,_ in calls]==['https://partner-st.ru/robots.txt',*root_urls('partner_st'),*expected]


def test_new_search_cannot_follow_product_redirect_to_known_address():
    run,_,backend,_,url=setup('partner_st','DISCOVERY',new_search=True,known_card=True,redirect_to_known=True)
    result=run()
    assert result['status']=='partial' and not result['termination_reason']
    assert result['canary']['product_requests']==[url] and not backend.writes
    assert result['quarantined'][0]['isolation']['category']=='manual_out_of_scope_redirect'

@pytest.mark.parametrize('code',SOURCES)
@pytest.mark.parametrize('mode',['REFRESH','DISCOVERY'])
def test_all_nine_actual_parsers_discovery_capture_sql_and_matching(code,mode):
    run,job,backend,calls,url=setup(code,mode)
    result=run()
    assert result['status']=='succeeded',result
    assert result['sql_committed']==1 and len(backend.writes)==1 and result['deactivation_allowed'] is False
    assert backend.matches==[[result['rows'][0]['external_id']]]
    assert result['identity_post_processing']['f01_f03_enforced']
    assert all(b[1]-a[1]>=20 for a,b in zip(calls,calls[1:]))
    assert result['request_metrics']['retry_count']==0
    assert Path(result['manifest']).is_file() and Path(result['checkpoint']).is_file()
    assert result['discovery_complete']==(mode=='DISCOVERY')
    checkpoint=json.loads(Path(result['checkpoint']).read_text(encoding='utf-8'))
    receipt=checkpoint['terminal'][url]['receipt']
    assert receipt['sql_verified'] and receipt['original_capture_metadata']['observed_at']==backend.writes[0].observed_at.isoformat()

@pytest.mark.parametrize('code',SOURCES)
def test_committed_resume_never_regets_or_repersist(code):
    run,job,backend,calls,url=setup(code);first=run();before=list(calls)
    settings={**job.settings_snapshot['crawl_settings'],'collection_mode':'RESUME','resume_owner_job_id':1,'resume_input_sha256':first['input_sha256']}
    resumed=replace(job,id=2,settings_snapshot={**job.settings_snapshot,'crawl_settings':settings})
    result=run(resumed)
    assert result['status']=='succeeded',result
    assert calls==before and len(backend.writes)==1 and len(backend.matches)==1

@pytest.mark.parametrize('point',['before','after'])
def test_capture_reconciles_after_interrupted_commit_without_http_or_duplicate(point):
    backend=Backend();backend.fail=point;run,job,backend,calls,url=setup('kami',backend=backend)
    first=run();assert first['status']=='partial';before=list(calls)
    backend.fail=None
    resumed=replace(job,id=2,settings_snapshot={**job.settings_snapshot,'crawl_settings':{**job.settings_snapshot['crawl_settings'],'collection_mode':'RESUME','resume_owner_job_id':1,'resume_input_sha256':first['input_sha256']}})
    result=run(resumed);assert result['status']=='succeeded',result
    assert calls==before and len(backend.writes)==1
    assert result['sql_committed']==1

@pytest.mark.parametrize('code',SOURCES)
@pytest.mark.parametrize('status',[403,429])
def test_source_blocks_stop_and_preserve_without_sql(code,status):
    run,job,backend,calls,url=setup(code,status=status);result=run()
    assert result['termination_reason']=='SOURCE_BLOCKED_HTTP_'+str(status)
    assert result['request_metrics']['retry_count']==0 and result['sql_committed']==0 and not backend.matches
    assert not result['resume_available'] and len(calls)==2

def test_real_lease_required_before_transport_or_backend():
    run,job,backend,calls,url=setup('vekprom')
    with pytest.raises(PermissionError,match='LEASE'):run_source(job,None,backend_factory=deny,client_factory=deny)
    assert not calls and not backend.writes

def test_robots_stricter_policy_stops_before_product():
    run,job,backend,calls,url=setup('kami',robots='User-agent: *\nCrawl-delay: 30\nAllow: /\n')
    result=run();assert 'ROBOTS_REQUIRES_SLOWER' in result['termination_reason'] and len(calls)==1 and not backend.writes


@pytest.mark.parametrize(('code','document','signed_adjustment','termination','expected_floor'), [
    ('intervesp', 'Crawl-delay: 20\nAllow: /\n', True, None, 20),
    ('kami', 'Crawl-delay: 20\nAllow: /\n', True, None, 20),
    ('intervesp', 'Allow: /\n', True, None, 1),
    ('cnc1_metalcraft', 'Allow: /\n', True, None, 2),
    ('ivstankomaster', 'Crawl-delay: 20\nAllow: /\n', True, None, 20),
    ('intervesp', 'Crawl-delay: 20\nAllow: /\n', False, 'ROBOTS_REQUIRES_SLOWER_PROFILE', 1),
    ('intervesp', 'Crawl-delay: 20\nDisallow: /\n', True, 'ROBOTS_DISALLOW', 20),
])
def test_manual_uses_source_and_site_minima_within_the_signed_scope(
        code,document,signed_adjustment,termination,expected_floor):
    run,_,backend,calls,url=setup(code,'DISCOVERY',new_search=True,
        robots='User-agent: *\n'+document,
        rate_options={'min_request_interval_seconds':1,'jitter_max_seconds':1},
        respect_live_robots_pace=signed_adjustment)
    result=run()
    assert result['status']==('partial' if termination else 'succeeded'), result
    assert result['termination_reason']==termination
    assert result['effective_rate_policy']['min_request_interval_seconds']==expected_floor
    if result.get('robots_pacing'):
        assert result['robots_pacing']['requested_minimum_seconds']==1
        assert result['effective_rate_policy']['jitter_max_seconds']==0
    if code in ('cnc1_metalcraft','ivstankomaster'):
        assert result['source_pacing']=={'requested_minimum_seconds':1,'minimum_seconds':2}
    if termination is None:
        assert len(calls)==(4 if code=='cnc1_metalcraft' else 3)
        assert calls[-1][0]==url and len(backend.writes)==1
        assert all(right[1]-left[1]>=expected_floor for left,right in zip(calls,calls[1:]))
    else:
        assert len(calls)==1 and not backend.writes


def test_intervesp_categories_do_not_break_the_card_queue():
    base='https://intervesp.ru/catalog/'
    categories=(base+'5-ti-osevye-obrabatyvayushchie-tsentry/',base+'aspiratsiya-derevo/',
                base+'additional-section/')
    run,_,backend,calls,url=setup('intervesp',intervesp_categories=categories)
    result=run()
    assert result['termination_reason'] is None and result['remaining']==0
    assert [capture.requested_url for capture in backend.writes]==[url]
    assert [receipt['url'] for receipt in result['quarantined']]==list(categories)
    assert all(receipt['isolation']['category']=='page_role' for receipt in result['quarantined'])
    assert [target for target,_,_ in calls][1:]==[*categories,url]


@pytest.mark.parametrize('resume',[False,True])
@pytest.mark.parametrize('reason',['SOURCE_IDENTITY_UNRESOLVED','SOURCE_EXTERNAL_ID_CHANGED'])
def test_manual_intervesp_refresh_passes_identity_quarantines(resume,reason,monkeypatch):
    from universal_supplier.control_plane import source_runtime

    body,valid_url,_,_=saved_case('intervesp')
    invalid_body=body if reason=='SOURCE_EXTERNAL_ID_CHANGED' else b'<h1>Product without its own identifier</h1>'
    responses={f'https://intervesp.ru/catalog/old-product-{i}/':invalid_body for i in range(8)}
    with monkeypatch.context() as prior_engine:
        if resume:
            prior_engine.setattr(source_runtime,'engine_fingerprint',lambda:'a'*64)
        run,job,backend,calls,_=setup('intervesp',intervesp_card_responses=responses)
        if resume:
            snapshot=job.settings_snapshot['source_input']
            snapshot['engine_sha256']=source_runtime.engine_fingerprint()
            prior=run()
    def matching(ids):
        backend.matches.extend(ids)
        return {'status':'succeeded','matching_applied':False}

    backend.matching=matching
    if resume:
        assert prior['termination_reason']=='SOURCE_CARD_ERROR_THRESHOLD'
        assert prior['remaining']>0 and not backend.writes
        checkpoint=json.loads(Path(prior['checkpoint']).read_text(encoding='utf-8'))
        settings={**job.settings_snapshot['crawl_settings'],'collection_mode':'RESUME',
                  'resume_owner_job_id':job.id,'resume_input_sha256':prior['input_sha256']}
        anchor={'previous_engine':snapshot['engine_sha256'],'checkpoint_sha256':checkpoint['checksum']}
        job=replace(job,id=2,settings_snapshot={**job.settings_snapshot,'crawl_settings':settings,'manual_resume':anchor})
    job=replace(job,settings_snapshot={**job.settings_snapshot,'manual_collection':{'signed':True}})

    result=run(job)
    assert result['status']=='partial' and result['termination_reason'] is None
    assert result['remaining']==0 and result['processed']==9 and result['sql_committed']==1
    assert not result['collection_complete'] and not result['matching_applied']
    assert backend.matches==[result['rows'][0]['external_id']]
    assert [capture.requested_url for capture in backend.writes]==[valid_url]
    assert [target for target,_,_ in calls if not target.endswith('/robots.txt')]==[*responses,valid_url]
    assert {r['url']:r['isolation']['reason'] for r in result['quarantined']}==dict.fromkeys(responses,reason)
    assert all(r['isolation']['before_ingest'] for r in result['quarantined'])

def test_no_sql_readback_means_no_committed_receipt():
    backend=Backend();backend.probe=lambda *a:'UNKNOWN'
    run,job,backend,calls,url=setup('kami',backend=backend);result=run()
    assert result['sql_committed']==0 and not result['resume_available']
    assert result['termination_reason']=='SQL_COMMIT_NOT_PROVEN' and not backend.matches

def test_first_stop_reason_and_no_network_when_operator_stopped():
    run,job,backend,calls,url=setup('vekprom');folder=job_dir('vekprom',1);folder.mkdir(parents=True)
    (folder/'STOP_REQUESTED').write_text('OPERATOR_MAINTENANCE',encoding='utf-8')
    result=run();assert result['termination_reason']=='OPERATOR_MAINTENANCE' and not calls and not backend.writes


@pytest.mark.parametrize(('code','document','expected_floor'), [
    ('intervesp', 'Crawl-delay: 20\nAllow: /\n', 1),
    ('ivstankomaster', 'Crawl-delay: 20\nAllow: /\n', 2),
    ('cnc1_metalcraft', 'Crawl-delay: 20\nAllow: /\n', 2),
    ('stanko_tech', 'Crawl-delay: 20\nAllow: /\n', 2),
])
def test_admin_pause_has_priority_over_robots_delay(code,document,expected_floor):
    run,_,backend,calls,url=setup(code,'DISCOVERY',new_search=True,
        robots='User-agent: *\n'+document,
        rate_options={'min_request_interval_seconds':1,'jitter_max_seconds':1},
        admin_pace_priority=True)
    result=run()
    assert result['status']=='succeeded', result
    assert result['effective_rate_policy']['min_request_interval_seconds']==expected_floor
    assert result['robots_pacing']['admin_priority'] is True
    assert result['robots_pacing']['declared_minimum_seconds']==20
    assert result.get('robots_exception_applied') is None
    assert calls[-1][0]==url and len(backend.writes)==1


def test_admin_pause_still_obeys_robots_disallow():
    run,_,backend,calls,url=setup('intervesp','DISCOVERY',new_search=True,
        robots='User-agent: *\nCrawl-delay: 20\nDisallow: /\n',
        rate_options={'min_request_interval_seconds':1,'jitter_max_seconds':1},
        admin_pace_priority=True)
    result=run()
    assert result['termination_reason']=='ROBOTS_DISALLOW' and len(calls)==1 and not backend.writes


def test_adapter_proven_non_product_page_is_page_role_not_parse_error(monkeypatch):
    from universal_supplier.control_plane import source_runtime
    base='https://intervesp.ru/catalog/'
    categories=(base+'a-section/',base+'b-section/')
    real=source_runtime.parse_existing
    def parse(code,text,url,*args):
        if url in categories:raise ValueError('NON_PRODUCT_CATEGORY_PAGE:USS_SECTION_INDEX')
        return real(code,text,url,*args)
    monkeypatch.setattr(source_runtime,'parse_existing',parse)
    run,_,backend,calls,url=setup('intervesp',intervesp_categories=categories)
    result=run()
    assert result['termination_reason'] is None and result['remaining']==0
    assert [capture.requested_url for capture in backend.writes]==[url]
    assert {r['isolation']['category'] for r in result['quarantined']}=={'page_role'}


USS_FAMILY_URL='https://uss-stanko.com/compressor/porsche/airstar_503.htm'
USS_FAMILY=('''<html><head><link rel="canonical" href="https://uss-stanko.com/compressor/porsche/airstar_503.htm"></head>
<body><div id="div_body"><h1 class="zagolovok_air">Передвижной поршневой компрессор Airstar 503/50 / Airstar 503/100</h1>
<table><tr><td class="text3"><strong>Модель</strong></td><td>Airstar 503/50</td><td>Airstar 503/100</td></tr>
<tr><td class="text3">Номер арт.</td><td>200 9530</td><td>200 9531</td></tr>
<tr><td class="text3"><strong>Цена (с учетом НДС), руб </strong></td><td><span class="itemprice">105 600</span></td><td><span class="itemprice">118 380</span></td></tr>
<tr><td class="text3"><strong>Наличие</strong></td><td><a name="art2009530"></a>под заказ</td><td><a name="art2009531"></a>на складе</td></tr>
<tr><td></td><td><a class="bnt_zak" onclick="zak('43','1', 'x.jpg')">Заказать</a></td><td><a class="bnt_zak" onclick="zak('43','2', 'x.jpg')">Заказать</a></td></tr>
</table></div></body></html>'''.encode('cp1251'),USS_FAMILY_URL,'windows-1251')
USS_MEMBERS=['uss:compressor/porsche/airstar_503.htm#art2009530','uss:compressor/porsche/airstar_503.htm#art2009531']


def test_uss_family_page_saves_every_own_article_in_one_write():
    run,_,backend,calls,url=setup('uss_stanko',page=USS_FAMILY,entry_id=USS_MEMBERS[0])
    result=run()
    assert result['status']=='succeeded' and not result['quarantined'], result
    assert backend.family_writes==[USS_MEMBERS] and len(backend.writes)==1
    assert sorted(r['external_id'] for r in result['rows'])==USS_MEMBERS
    assert sorted(backend.matches[-1])==USS_MEMBERS
    receipt=json.loads((Path(result['checkpoint'])).read_text())['terminal'][url]['receipt']
    assert receipt['external_id']=='uss:compressor/porsche/airstar_503.htm' and receipt['family_external_ids']==USS_MEMBERS


def test_uss_former_single_card_does_not_silently_become_a_family():
    run,_,backend,calls,url=setup('uss_stanko',page=USS_FAMILY,entry_id='uss:compressor/porsche/airstar_503.htm')
    result=run()
    assert not getattr(backend,'family_writes',None) and not backend.writes
    assert [(q['isolation']['category'],q['isolation']['reason']) for q in result['quarantined']]==[('identity','SOURCE_EXTERNAL_ID_CHANGED')]


@pytest.mark.parametrize('point',['before','after'])
def test_uss_family_resume_after_interrupted_commit_matches_every_member(point):
    backend=Backend();backend.fail=point
    run,job,backend,calls,url=setup('uss_stanko',page=USS_FAMILY,entry_id=USS_MEMBERS[0],backend=backend)
    first=run();assert first['status']=='partial';before=list(calls)
    backend.fail=None
    resumed=replace(job,id=2,settings_snapshot={**job.settings_snapshot,'crawl_settings':{**job.settings_snapshot['crawl_settings'],'collection_mode':'RESUME','resume_owner_job_id':1,'resume_input_sha256':first['input_sha256']}})
    result=run(resumed);assert result['status']=='succeeded',result
    # No new HTTP; the saved capture is written (or proven written) once.
    assert calls==before and len(backend.writes)==1
    assert sorted(backend.matches[-1])==USS_MEMBERS
