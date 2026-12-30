"""Delta-Tehno: the control set of saved pages and synthetic variants. No network."""
import gzip
import json
from decimal import Decimal
from pathlib import Path

import pytest

from sterbrust_matching.normalization import normalize_model
from universal_supplier.adapters import delta_tehno as delta
from universal_supplier.commercial import PriceState
from universal_supplier.control_plane.source_discovery import decode_node, root_urls, validate_node
from universal_supplier.control_plane.source_jobs import parse_existing, validate_url
from universal_supplier.http_capture import sanitise_html

SAVED = Path(__file__).parent/'fixtures/delta_tehno'
PAGES = sorted((SAVED/'pages').glob('*.html'))
INDEX = (SAVED/'sitemap.xml').read_bytes()
ETALON = 'kromkoshlifovalnyy-stanok-prokhodnogo-tipa-s-frezernym-uzlom-deltamachinery-dm-st-6f'
URL = delta.BASE + '/product/test-machine.html'
# Invented keys and values: only the shape matters.
SERVICE = ('<pre>Array\n(\n    [ID] =&gt; 1\n    [~FAKE_NAME] =&gt; <b>x</b>\n    [FAKE_SECRET] =&gt; hidden-777\n'
           '    [NESTED] =&gt; Array\n        (\n            [0] =&gt; <pre>inner</pre>\n        )\n)\n</pre>')


def urlset(*urls):
    return ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + ''.join(f'<url><loc>{u}</loc></url>' for u in urls) + '</urlset>').encode()


def card(*, prices='<p class="price-current rub">990 000 ₽</p>', ld=None, offer=None, extra='', props=None, top='',
         article='02-3367', own='500', fav=None, canonical=None, region='Ростов-на-Дону', title='Станок DM‑1', crumbs=True):
    offer = {'@type': 'Offer', 'price': '990000', 'priceCurrency': 'RUB', 'availability': 'In stock'} if offer is None else offer
    ld = {'@type': 'Product', 'name': 'Станок DM-1', 'offers': offer} if ld is None else ld
    props = {'Модель': 'DM-1'} if props is None else props
    rows = ''.join(f'<li class="tab-content__char-item"><p>{k}</p><span>{v}</span></li>' for k, v in props.items())
    canonical = f'<link rel="canonical" href="{URL}">' if canonical is None else canonical
    path = '<div class="bx-breadcrumb"><a href="/catalog/stanki/">Станки</a></div>' if crumbs is True else crumbs
    return f'''<html><head>{canonical}<script type="application/ld+json">{json.dumps(ld)}</script></head><body>
<div id="headerCitySelect"><p>{region}</p></div>{path}
<div class="catalog-element"><div class="catalog-element__top"><div class="element-article"><p>Артикул: <b>{article}</b></p></div>
<input class="compare-input" data-item-id="{own}"><input class="fav-input" data-item-id="{fav or own}">
<h1>{title}</h1><div class="element-top__price-block"><div class="el-price-block__prices">{prices}</div></div>
<div class="element-top__slider"></div>{top}</div><div id="tab-desc"><p>Текст</p></div>{rows}{extra}</div></body></html>'''


def parse(html, url=URL):
    return parse_existing('delta_tehno', sanitise_html(html.encode()).decode(), url)


def saved(slug):
    return parse((SAVED/'pages'/f'{slug}.html').read_text(), f'{delta.BASE}/product/{slug}.html')


def test_saved_sitemap_gives_only_product_cards():
    root = root_urls('delta_tehno')
    assert root == [delta.BASE + '/sitemap.xml']
    children, products = decode_node('delta_tehno', root[0], INDEX)
    assert (children, products) == ([delta.BASE + '/sitemap-iblock-7.xml'], [])
    children, products = decode_node('delta_tehno', children[0], gzip.decompress((SAVED/'sitemap-iblock-7.xml.gz').read_bytes()))
    urls = [p['url'] for p in products]
    assert children == [] and len(urls) == len(set(urls)) == 2603
    assert all('/product/' in u and validate_url('delta_tehno', u) == u for u in urls)
    assert sum(u != u.lower() for u in urls) >= 1
    assert {f'{delta.BASE}/product/{p.stem}.html' for p in PAGES} <= set(urls)


@pytest.mark.parametrize('body', [
    b'<!DOCTYPE x><x/>', b'<!ENTITY a "b">', b'<x/>', b'<urlset/>', urlset(delta.BASE + '/catalog/a/'),
    urlset(URL).replace(b'<url>', b'\x00<url>')])
def test_bad_sitemap_is_refused(body):
    for address in (delta.BASE + delta.ROOT, delta.BASE + delta.CATALOG):
        with pytest.raises(ValueError, match='DELTA_(UNSAFE_XML|BAD_SITEMAP)'):
            decode_node('delta_tehno', address, body)


@pytest.mark.parametrize('url', [
    URL.replace('https', 'http'), URL.replace('delta-tehno.ru', 'example.com'), URL.replace('//', '//www.'),
    URL.replace('.ru/', '.ru:443/'), URL.replace('//', '//user@'), URL + '?a=1', URL + '?PAGEN_1=2', URL + '#x', URL + '\n',
    delta.BASE + '/catalog/stanki/', delta.BASE + '/product/', delta.BASE + '/product/a/b.html',
    delta.BASE + '/product/%2e%2e.html', delta.BASE + '/product/' + 'a'*1500 + '.html', None])
def test_unsafe_addresses(url):
    with pytest.raises(ValueError, match='DELTA_UNSAFE_URL'):
        validate_url('delta_tehno', url)
    with pytest.raises(ValueError, match='DELTA_UNSAFE_URL'):
        validate_node('delta_tehno', url)


def test_service_block_is_cut_and_the_rest_stays():
    page = card(extra=SERVICE + '<pre>Обычный текст</pre><section>Похожие товары</section>').encode()
    clean = delta.strip_service_block(page)
    assert clean == card(extra='<pre>Обычный текст</pre><section>Похожие товары</section>').encode()
    assert delta.strip_service_block(clean) == clean == delta.public_body(page)
    assert parse(page.decode()).site_internal_id == '500'


@pytest.mark.parametrize('head', ['\ufeffArray (', '&nbsp;Array (', '<b>Array (</b>', 'array(1) {', 'array ('])
def test_block_with_another_beginning_is_cut_too(head):
    page = card(extra=f'<pre>{head}\n [name] =&gt; hidden-777\n)</pre>').encode()
    assert delta.strip_service_block(page) == card().encode()


@pytest.mark.parametrize('block', [
    SERVICE.replace('<b>x</b>', '</pre>'),  # The text of the block closes it too early.
    SERVICE.replace('<b>x</b>', '<pre>'), '<pre>Array\n(\n [ID] =&gt; 1', '<p>[FAKE_ID] => 7</p>',
    '<p>[~FAKE_ID] =&gt; 7</p>', '<p>x => Array</p>', '<p>["FAKE_ID"]=> 7</p>', '\x00',
    '<pre>Array ( [x] =&gt; 1 </pre> text </pre>', "<p>array ( 'FAKE_ID' => 7 )</p>", '<p>array(2) { ["x"]=> 7 }</p>',
    '<p>Array\n(\n [name] =&gt; 7\n)</p>', '<p><b>array</b> <i>(size=2)</i></p>', '<pre ' + 'a'*400 + '>Array\n(\n [name] =&gt; 7</pre>'])
def test_page_with_a_trace_of_the_block_is_never_stored(block):
    page = card(extra=block)
    with pytest.raises(ValueError, match=delta.SERVICE_BLOCK_LEFT):
        delta.strip_service_block(page.encode())
    stub = delta.public_body(page.encode())
    assert stub == delta.REFUSED_BODY and b'FAKE' not in stub
    with pytest.raises(ValueError, match=delta.SERVICE_BLOCK_LEFT):
        parse(sanitise_html(stub).decode())


@pytest.mark.parametrize('changes', [
    {'canonical': ''}, {'canonical': f'<link rel="canonical" href="{delta.BASE}/product/other.html">'},
    {'canonical': f'<link rel="canonical" href="{URL}">'*2}, {'fav': '501'}, {'own': ''}, {'own': '0'}, {'own': 'a1'},
    {'title': ''}, {'top': '<input class="compare-input" data-item-id="9">'},
    {'extra': '<div class="catalog-element"></div>'}, {'extra': '<div class="catalog-element__top"></div>'}])
def test_own_card_must_be_confirmed(changes):
    with pytest.raises(ValueError, match='DELTA_OWN_CARD_NOT_CONFIRMED'):
        parse(card(**changes))


def test_foreign_ids_do_not_become_the_own_id():
    other = ('<div class="catalog-item"><div class="catalog-item__top"><input class="compare-input" data-item-id="9">'
             '<input class="fav-input" data-item-id="9"></div></div>')
    assert parse(card(extra=other, top=other)).site_internal_id == '500'
    own = '<input class="compare-input" data-item-id="500"><input class="fav-input" data-item-id="500">'
    assert own in card()
    with pytest.raises(ValueError, match='DELTA_OWN_CARD_NOT_CONFIRMED'):
        parse(card(extra=other, top=other).replace(own, ''))


@pytest.mark.parametrize('region', ['Москва', ''])
def test_other_region_is_refused(region):
    with pytest.raises(ValueError, match='DELTA_REGION_MISMATCH'):
        parse(card(region=region))


def test_etalon():
    p = saved(ETALON)
    e = p.enrichment_evidence
    assert (p.supplier, p.site_internal_id, p.supplier_model, p.source_brand) == ('delta_tehno', '500', 'DM-SТ-6F', 'DELTAMACHINERY')
    assert p.name.endswith('DELTAMACHINERY DM-ST-6F') and '\u2011' in e['raw_h1']
    assert normalize_model(p.supplier_model) == normalize_model('DM-ST-6F') == 'dmst6f'
    assert (p.price.current_price, p.price.old_price, p.price.currency) == (990000, 1070000, 'RUB')
    assert (p.availability, e['availability_raw'], e['alt_price_usd_raw']) == ('PreOrder', 'Pre-order', '$ 13020')
    assert (e['supplier_article'], p.manufacturer_article, e['country']) == ('02-3367', None, 'Китай')
    assert (e['ean'], e['ean_checksum_ok'], e['region_label']) == ('4687203627669', True, 'Ростов-на-Дону')
    assert e['masses_kg_raw'] == {'gross_property': '1100', 'delivery_block': '1000', 'json_ld_description': '1200'}
    assert e['diagnostics'] == list(p.diagnostics) == ['mass_conflict'] and e['liquidation'] is False
    values = dict(p.technical_properties)
    assert (values['Мощность, Вт'], values['Напряжение, В']) == ('8000', '380')
    assert len(p.source_images) == 10 and p.source_images[1].endswith('/2.jpg') and p.source_images[9].endswith('/10.jpg')
    assert [name for name, _ in p.source_documents] == ['KP-DM-ST-6F.pdf']
    assert e['videos'] == ['https://rutube.ru/play/embed/4ca3453af1ccde05b6442963472769d2/']
    assert p.source_category == 'Кромко-шлифовальные станки' and len(e['categories']) == 3


# slug part: own id, article, model, price, old price, availability
CONTROL = {
    'jiyu': ('2570', '01-8573', 'JY-868-45', 2572900, None, 'PreOrder'),
    'dm-3200-cnc': ('1295', '01-5441', 'DM-3200 CNC', 670000, 1020000, 'PreOrder'),
    'dm-3200h': ('1289', '01-3746', 'DM-3200H', 285000, 370000, 'PreOrder'),
    'dm-3200s-plus': ('1637', '01-7566', 'DM-3200S PLUS', 419000, 570000, 'InStock'),
    'dm-3000-2': ('479', '05-0237', 'DM-3000-2', 21500, 31000, 'InStock'),
    'dm-107-pro': ('322', '01-0006', 'DM-107 PRO', 62000, None, 'InStock'),
    'dm-100': ('320', '01-0002', 'DM-100', 24500, None, 'InStock'),
    'dm-115': ('480', '01-0117', 'DM-115', 200000, None, 'PreOrder'),
    'st-3l': ('329', '02-0009', 'DM-SТ-3L', 299000, 372000, 'PreOrder'),
    'st-3t': ('330', '02-0010', 'DM-SТ-3Т', 399000, 475000, 'InStock'),
    'ah-703-1': ('553', '06-1004', None, 9000, None, 'InStock'),
    'dt025': ('1068', '06-4846', None, 5200, 6500, 'InStock'),
    'da-50': ('510', '07-4175', None, 11740, None, 'InStock'),
    'membrana': ('574', '07-4542', None, 25000, None, 'InStock'),
    'ms362': ('1730', '02-4255', 'MS362', 154000, None, 'InStock'),
    '1p-600': ('8033', '1П-600', None, 403500, None, 'PreOrder'),
    'skr-2': ('8032', None, None, 195000, None, 'PreOrder'),
    'puma-2100': ('4357', '64070', None, None, None, 'PreOrder'),
    'dgma': ('4292', '64178', None, None, None, 'PreOrder'),
    'hbm-125': ('4176', 'МК 411260', None, None, None, 'PreOrder'),
    'm-675': ('3140', '07-67500', None, None, None, 'PreOrder'),
}


def test_control_set():
    assert len(PAGES) == 25
    parsed = {page.stem: saved(page.stem) for page in PAGES}
    assert len({p.site_internal_id for p in parsed.values()}) == 25
    for part, expected in CONTROL.items():
        p, = [v for k, v in parsed.items() if part in k.lower()]
        assert (p.site_internal_id, p.enrichment_evidence['supplier_article'], p.supplier_model,
                p.price.current_price, p.price.old_price, p.availability) == expected, part
        assert p.price.state is (PriceState.NUMERIC_PUBLIC if expected[3] else PriceState.PRICE_ON_REQUEST), part
    assert {p.site_internal_id for p in parsed.values() if p.enrichment_evidence['liquidation']} == {'8032', '8033'}
    for p in parsed.values():
        assert p.manufacturer_article is None and p.price.price_type_evidence['vat'] == 'unknown'
        assert p.source_images and all(u.startswith(delta.BASE + '/upload/') for u in p.source_images)
        assert 'multi_variant' not in p.diagnostics


@pytest.mark.parametrize('prices,offer,state,current,old,reason', [
    ('<p class="price-current rub">990 000 ₽</p>', None, 'NUMERIC_PUBLIC', 990000, None, 'public_rub_price'),
    ('<p class="price-old">1 070 000 ₽</p><p class="price-current rub">990 000 ₽</p>', None, 'NUMERIC_PUBLIC', 990000, 1070000, 'public_rub_price'),
    ('<p class="price-old">900 000 ₽</p><p class="price-current rub">990 000 ₽</p>', None, 'NUMERIC_PUBLIC', 990000, None, 'old_price_conflict'),
    ('<p class="price-current">По запросу</p>', {'price': ''}, 'PRICE_ON_REQUEST', None, None, 'request_marker'),
    ('<p class="price-current">По запросу</p>', {'price': '0'}, 'PRICE_ON_REQUEST', None, None, 'request_marker'),
    ('<p class="price-current rub">0 ₽</p>', {'price': '0'}, 'ZERO_INVALID', None, None, 'zero_price'),
    ('<p class="price-current rub">от 990 000 ₽</p>', None, 'AMBIGUOUS', None, None, 'price_from'),
    ('<p class="price-current rub">980 000 ₽</p>', None, 'AMBIGUOUS', None, None, 'price_dom_jsonld_conflict'),
    ('<p class="price-current">По запросу</p>', None, 'AMBIGUOUS', None, None, 'price_dom_jsonld_conflict'),
    ('<p class="price-current rub">990 000 ₽</p><p class="price-current rub">1 ₽</p>', None, 'AMBIGUOUS', None, None, 'multi_variant'),
    ('<p class="price-current rub">990 000 ₽</p>', [{'price': '990000'}, {'price': '5'}], 'AMBIGUOUS', None, None, 'multi_variant'),
    ('<p class="price-current rub">звоните 5</p>', {}, 'PARSE_ERROR', None, None, 'price_text_not_recognized'),
    ('', {}, 'MISSING', None, None, 'price_text_missing'),
    ('<p class="price-current usd" style="display: none">$ 13020</p>', {}, 'MISSING', None, None, 'price_text_missing'),
])
def test_price_table(prices, offer, state, current, old, reason):
    p = parse(card(prices=prices, offer=offer))
    assert p.price.state is PriceState[state] and reason in p.price.diagnostics
    assert (p.price.current_price, p.price.old_price) == (current and Decimal(current), old and Decimal(old))
    assert p.enrichment_evidence['alt_price_usd_raw'] == ('$ 13020' if 'usd' in prices else None)
    if reason in ('multi_variant', 'price_from', 'old_price_conflict', 'price_dom_jsonld_conflict'):
        assert reason in p.enrichment_evidence['diagnostics']


@pytest.mark.parametrize('choice', [
    '<select><option>A</option><option>B</option></select>', '<input type="radio" name="v"><input type="radio" name="v">'])
def test_a_card_with_variants_has_no_single_price(choice):
    p = parse(card(top=choice))
    assert p.price.state is PriceState.AMBIGUOUS and 'multi_variant' in p.diagnostics and p.price.current_price is None


@pytest.mark.parametrize('raw,expected', [
    ('In stock', 'InStock'), ('https://schema.org/InStock', 'InStock'), ('Pre-order', 'PreOrder'),
    ('http://schema.org/PreOrder', 'PreOrder'), ('Out of stock', 'OutOfStock'), ('SoldOut', 'OutOfStock'),
    ('BackOrder', 'BackOrder'), ('Discontinued', 'Discontinued'), ('На складе', None), ('', None)])
def test_availability(raw, expected):
    p = parse(card(offer={'price': '990000', 'availability': raw}))
    assert p.availability == expected and p.enrichment_evidence['availability_raw'] == (raw or None)


def test_diagnostics_of_properties():
    p = parse(card(props={'Артикул': '02-1', 'Модель': 'DM-1', 'Код': '02-3367', 'Производитель': 'DELTA', 'Код EAN': '4687203627660',
                          'Вес (брутто), кг': '10'}, crumbs='<div class="bx-breadcrumb"><a href="/catalog/likvidatsiya/">Ликвидация</a></div>',
                   ld={'@type': 'Product', 'name': 'x', 'brand': 'OTHER', 'description': 'Вес: 12 кг', 'offers': {'price': '990000'}}))
    assert set(p.diagnostics) == {'article_conflict', 'brand_conflict', 'ean_checksum_invalid', 'property_equals_article', 'mass_conflict'}
    assert p.enrichment_evidence['liquidation'] is True and p.enrichment_evidence['ean_checksum_ok'] is False
    p = parse(card(props={}, crumbs=''))
    assert p.supplier_model is None and set(p.diagnostics) == {'model_missing', 'breadcrumbs_missing'}
    assert 'Модель' not in dict(p.technical_properties) and p.name == 'Станок DM-1'


def test_ean_checksum():
    assert all(map(delta.ean_checksum_ok, ('96385074', '036000291452', '4006381333931', '10614141000415')))
    assert not any(map(delta.ean_checksum_ok, ('4006381333932', '123', '', '٤٠٠٦٣٨١٣٣٣٩٣١')))


def test_only_own_gallery_and_files():
    top = ''.join(f'<a data-fancybox="gallery" href="{h}"></a>' for h in (
        '/upload/2.jpg', '/upload/1.jpg', '/upload/2.jpg', 'https://example.com/upload/3.jpg', '/images/banner.jpg',
        '/upload/../x.jpg', '/upload/%2e%2e/x.jpg', '/upload/4.jpg?a=1', 'javascript:void();'))
    page = card(extra='<a class="documents-item" href="/upload/a.pdf"><p>Паспорт</p></a>'
                      '<a class="documents-item" href="//example.com/upload/b.pdf"><p>Чужой</p></a><img src="/upload/banner.jpg">')
    p = parse(page.replace('<div class="element-top__slider">', '<div class="element-top__slider">' + top))
    assert p.source_images == (delta.BASE + '/upload/2.jpg', delta.BASE + '/upload/1.jpg')
    assert p.source_documents == (('Паспорт', delta.BASE + '/upload/a.pdf'),)


def test_refused_or_broken_sitemap_has_a_plain_reason():
    for body, reason in ((delta.REFUSED_BODY, delta.SERVICE_BLOCK_LEFT), (b'<urlset', 'DELTA_BAD_SITEMAP')):
        with pytest.raises(ValueError, match=reason):
            decode_node('delta_tehno', delta.BASE + delta.CATALOG, body)


def test_deep_json_ld_and_empty_old_price_are_harmless():
    page = card(prices='<p class="price-old"></p><p class="price-current rub">990 000 ₽</p>')
    deep = '<script type="application/ld+json">' + '['*20000 + ']'*20000 + '</script></head>'
    p = parse(page.replace('</head>', deep))
    assert p.price.current_price == 990000 and 'old_price_conflict' not in p.price.diagnostics


@pytest.mark.parametrize('robots', ['User-agent: *\nDisallow: /\n', 'User-agent: *\nDisallow: /\n# x => Array\n'])
def test_refused_robots_never_allows_the_site(monkeypatch, tmp_path, robots):
    from test_source_runtime import setup
    for name in ('STERBRUST_SOURCE_RUNTIME_ENABLED', 'STERBRUST_ALLOW_SUPPLIER_HTTP', 'STERBRUST_ALLOW_SOURCE_WRITES'):
        monkeypatch.setenv(name, 'YES')
    monkeypatch.setenv('SOURCE_RUNNER_EVIDENCE_ROOT', str(tmp_path))
    run, _, backend, calls, _ = setup('delta_tehno', 'DISCOVERY', new_search=True, robots=robots)
    result = run()
    assert result['status'] != 'succeeded' and len(calls) == 1 and not backend.writes


def test_job_stores_no_service_block_and_quarantines_a_refused_page(monkeypatch, tmp_path, caplog):
    from test_source_runtime import setup
    from universal_supplier.control_plane.host_fetch import FetchOutcome
    held = []
    caplog.set_level('DEBUG')
    make = FetchOutcome.__init__
    monkeypatch.setattr(FetchOutcome, '__init__', lambda self, *a, **k: (make(self, *a, **k), held.append(self))[0])
    for name in ('STERBRUST_SOURCE_RUNTIME_ENABLED', 'STERBRUST_ALLOW_SUPPLIER_HTTP', 'STERBRUST_ALLOW_SOURCE_WRITES'):
        monkeypatch.setenv(name, 'YES')
    for number, (block, saved_cards) in enumerate(((SERVICE, 1), (SERVICE.replace('<b>x</b>', '</pre>'), 0))):
        evidence = tmp_path/str(number)
        monkeypatch.setenv('SOURCE_RUNNER_EVIDENCE_ROOT', str(evidence))
        run, _, backend, _, url = setup('delta_tehno', 'DISCOVERY', new_search=True, entry_id='500',
                                        page=(card(extra=block).encode(), URL, 'utf-8'))
        result = run()
        assert result['sql_committed'] == len(backend.writes) == saved_cards
        files = [p for p in evidence.rglob('*') if p.is_file()]
        assert any(p.suffix == '.html' for p in files)
        written = b''.join(p.read_bytes() for p in files) + (repr(result) + caplog.text).encode()
        bodies = [o.response.body for o in held if o.response is not None]  # What the fetcher holds until the job ends.
        assert bodies and not any(b'hidden-777' in body for body in bodies)
        assert b'FAKE' not in written and b'hidden-777' not in written
        assert (delta.SERVICE_BLOCK_LEFT.encode() in written) is (not saved_cards)
