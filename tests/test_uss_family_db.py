"""USS family pages against a real scratch PostgreSQL (CI postgres job only).

One URL, several own articles: all members are written in one transaction,
the URL-keyed probe answers COMMITTED only for the full family, a repeat is an
exact no-op, and a former single card at the same URL still blocks the write.
"""
import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_kami_lifecycle_db import DB, scratch_config
from universal_supplier.adapters.uss_family import family_id, parse_uss_stanko_family
from universal_supplier.commercial_persistence import HttpCapture
from universal_supplier.control_plane.source_backend import SourceBackend
from universal_supplier.control_plane.source_runtime import receipt_for

PAGE = """<html><head><link rel="canonical" href="{url}"></head><body><div id="div_body">
<h1 class="zagolovok_air">Передвижной поршневой компрессор Airstar {tag}/50 / Airstar {tag}/100</h1>
<table><tr><td colspan="3">Основные технические характеристики компрессоров:</td></tr>
<tr><td class="text3"><strong>Модель</strong></td><td>Airstar {tag}/50</td><td>Airstar {tag}/100</td></tr>
<tr><td class="text3">Номер арт.</td><td>200 {a1}</td><td>200 {a2}</td></tr>
<tr><td class="text3"><strong>Цена (с учетом НДС), руб </strong></td><td><span class="itemprice">{p1}</span></td><td><span class="itemprice">118 380</span></td></tr>
<tr><td class="text3"><strong>Наличие</strong></td><td><a name="art200{a1}"></a>под заказ</td><td><a name="art200{a2}"></a>на складе</td></tr>
<tr><td></td><td><a class="bnt_zak" onclick="zak('43','1', 'x.jpg')">Заказать</a></td><td><a class="bnt_to_cart" onclick="add_to_cart('43','2', 'x.jpg')">В корзину</a></td></tr>
<tr><td class="text3">Объем ресивера</td><td>50 литров</td><td>100 литров</td></tr>
</table></div></body></html>"""


@pytest.fixture
def scratch():
    if os.environ.get('KAMI_LIFECYCLE_TEST_DB') != DB:
        pytest.skip('Explicit scratch DB opt-in required; never use RC')
    config = scratch_config()
    backend = SourceBackend(config, 'uss_stanko')
    c = backend.repo.connection
    assert c.execute('SELECT current_database()').fetchone() == (DB,)
    c.execute("INSERT INTO suppliers(code,name,base_url,adapter_name) VALUES('uss_stanko','USS scratch','https://uss-stanko.com/','uss_stanko') ON CONFLICT(code) DO NOTHING")
    supplier = c.execute("SELECT id FROM suppliers WHERE code='uss_stanko'").fetchone()[0]

    def start_run():
        # One active job per supplier: close the previous scratch run first.
        c.execute("""UPDATE crawl_runs SET status='succeeded',finished_at=now() WHERE supplier_id=%s AND status='running'""", (supplier,))
        c.execute("""UPDATE crawl_jobs SET status='succeeded',finished_at=now() WHERE supplier_id=%s AND status IN ('queued','running')""", (supplier,))
        job = c.execute("""INSERT INTO crawl_jobs(supplier_id,trigger_type,crawl_type,status,scheduled_for,settings_snapshot,started_at)
            VALUES(%s,'manual','full','running',now(),'{}'::jsonb,now()) RETURNING id""", (supplier,)).fetchone()[0]
        run = c.execute("""INSERT INTO crawl_runs(supplier_id,crawl_type,status,started_at,metadata)
            VALUES(%s,'full','running',now(),jsonb_build_object('job_id',%s::text,'source_mode','DISCOVERY')) RETURNING id""",
                        (supplier, job)).fetchone()[0]
        c.execute('UPDATE crawl_jobs SET crawl_run_id=%s WHERE id=%s', (run, job))
        backend.run_id = run
        return run

    yield {'backend': backend, 'c': c, 'supplier': supplier, 'start_run': start_run}
    backend.repo.close()


def family(tag, *, price='105 600'):
    token = uuid.uuid4().hex[:8]
    url = f'https://uss-stanko.com/compressor/porsche/scratch_{token}.htm'
    a1, a2 = str(int(token[:4], 16) % 9000 + 1000), str(int(token[4:], 16) % 9000 + 1000)
    if a1 == a2:
        a2 = str(int(a2) + 1)
    source = PAGE.format(url=url, tag=tag, a1=a1, a2=a2, p1=price)
    return url, source, parse_uss_stanko_family(source, source_url=url)


def capture(url, source, observed):
    digest = hashlib.sha256(source.encode()).hexdigest()
    return HttpCapture(url, url, 200, 'text/html; charset=utf-8', observed, digest, digest,
                       '/tmp/scratch-' + digest + '.html', response_hash_basis='raw_response')


def family_receipt(url, cap, members):
    return {**receipt_for(url, 'HTTP_CAPTURED_NOT_COMMITTED', cap, 'uss_stanko', 1, '0' * 64, family_id(url)),
            'family_external_ids': sorted(p.site_internal_id for p in members)}


def test_family_is_written_atomically_and_probed_as_one_url(scratch):
    backend, c = scratch['backend'], scratch['c']
    url, source, members = family('503')
    assert len(members) == 2
    scratch['start_run']()
    cap = capture(url, source, datetime.now(timezone.utc))
    receipt = family_receipt(url, cap, members)
    assert backend.probe({'url': url}, receipt) == 'NOT_FOUND'
    backend.persist_family(members, cap)
    rows = c.execute("""SELECT external_id,source_url FROM source_products sp JOIN suppliers s ON s.id=sp.supplier_id
        WHERE s.code='uss_stanko' AND sp.source_url=%s ORDER BY external_id""", (url,)).fetchall()
    assert [r[0] for r in rows] == receipt['family_external_ids'] and {r[1] for r in rows} == {url}
    assert backend.probe({'url': url}, receipt) == 'COMMITTED'
    # A crash after commit replays the same capture: exact no-op, still one answer.
    backend.persist_family(members, cap)
    assert backend.probe({'url': url}, receipt) == 'COMMITTED'
    # A partial family (one member missing) is never reported as committed.
    assert backend.probe({'url': url}, {**receipt, 'family_external_ids': sorted(receipt['family_external_ids'] + [family_id(url) + '#art1'])}) == 'UNKNOWN'


def test_family_refresh_updates_siblings_at_the_same_url(scratch):
    backend, c = scratch['backend'], scratch['c']
    url, source, members = family('601')
    scratch['start_run']()
    backend.persist_family(members, capture(url, source, datetime.now(timezone.utc) - timedelta(hours=1)))
    newer = source.replace('105 600', '99 000')
    members = parse_uss_stanko_family(newer, source_url=url)
    scratch['start_run']()
    cap = capture(url, newer, datetime.now(timezone.utc))
    backend.persist_family(members, cap)
    assert backend.probe({'url': url}, family_receipt(url, cap, members)) == 'COMMITTED'
    price = c.execute("""SELECT o.price FROM offers o JOIN source_products sp ON sp.id=o.source_product_id
        WHERE sp.external_id=%s AND o.offer_kind='default'""", (members[0].site_internal_id,)).fetchone()
    assert price is not None and int(price[0]) == 99000


def test_former_single_card_at_the_url_blocks_the_whole_family(scratch):
    backend, c = scratch['backend'], scratch['c']
    url, source, members = family('702')
    c.execute("""INSERT INTO source_products(supplier_id,external_id,external_id_is_stable,name,source_url,first_seen_at,last_seen_at)
        VALUES(%s,%s,true,'Old single card',%s,now(),now())""", (scratch['supplier'], family_id(url), url))
    scratch['start_run']()
    cap = capture(url, source, datetime.now(timezone.utc))
    with pytest.raises(RuntimeError, match='SOURCE_UPDATE_URL_IDENTITY_CONFLICT'):
        backend.persist_family(members, cap)
    assert backend.probe({'url': url}, family_receipt(url, cap, members)) == 'NOT_FOUND'
    assert c.execute('SELECT count(*) FROM source_products WHERE source_url=%s', (url,)).fetchone() == (1,)


def test_family_members_go_through_automatic_matching(scratch):
    from universal_supplier.automatic_matching import run_post_ingest
    backend = scratch['backend']
    url, source, members = family('804')
    scratch['start_run']()
    backend.persist_family(members, capture(url, source, datetime.now(timezone.utc)))
    ids = sorted(p.site_internal_id for p in members)
    result = run_post_ingest(scratch_config(), 'uss_stanko', ids)
    assert result.get('status') == 'succeeded', result
    assert result.get('total') == len(ids), result
