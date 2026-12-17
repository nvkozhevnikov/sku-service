"""USS family pages: one page, several own articles, one product per article."""
from universal_supplier.adapters.uss_family import family_id, member_id, parse_uss_stanko_family
from universal_supplier.control_plane.source_jobs import parse_family

BASE = 'https://uss-stanko.com'


def page(body, h1, path):
    return (f'<html><head><link rel="canonical" href="{BASE}{path}"></head><body><div id="div_body">'
            f'<h1 class="zagolovok_x">{h1}</h1>{body}</div></body></html>')


def buy(i):
    return f'<a class="bnt_zak" onclick="zak(\'43\',\'{i}\', \'x.jpg\')">Заказать</a>'


MATRIX = ('<table><tr><td>Модель</td><td>Airstar 503/50</td><td>Airstar 503/100</td></tr>'
          '<tr><td>Номер арт.</td><td>200 9530</td><td>200 9531</td></tr>'
          '<tr><td>Цена (с учетом НДС), руб</td><td><span class="itemprice">105 600</span></td><td><span class="itemprice">118 380</span></td></tr>'
          '<tr><td>Наличие</td><td><a name="art2009530"></a>под заказ</td><td><a name="art2009531"></a>на складе</td></tr>'
          f'<tr><td></td><td>{buy(1)}</td><td>{buy(2)}</td></tr>'
          '<tr><td>Тип конструкции</td><td colspan="2">HOS</td></tr>'
          '<tr><td>Объем ресивера</td><td>50 литров</td><td>100 литров</td></tr></table>')

VOLTAGE = ('<table class="data"><tr><td>Модель</td><td>TU2506 CNC</td></tr>'
           '<tr><td>Номер арт.</td><td>342 5001K (220 В)</td></tr><tr><td>Цена (с учетом НДС), руб</td><td>604 543</td></tr>'
           f'<tr><td>Наличие</td><td><a name="art3425001K"></a>под заказ</td></tr><tr><td></td><td>{buy(1)}</td></tr>'
           '<tr><td>Номер арт.</td><td>342 5003K (380 В)</td></tr><tr><td>Цена (с учетом НДС), руб</td><td>525 690</td></tr>'
           f'<tr><td>Наличие</td><td><a name="art3425003K"></a>под заказ</td></tr><tr><td></td><td>{buy(2)}</td></tr></table>'
           '<div class="zag_dop_o">Рекомендуемые дополнительные принадлежности:</div>'
           '<table class="data"><tr><td></td><td>Номер арт.</td><td>Цена, руб. с НДС</td><td>Наличие</td><td></td></tr>'
           f'<tr><td>Патрон ER25</td><td>344 1305</td><td>9 360</td><td><a name="art3441305"></a>под заказ</td><td>{buy(3)}</td></tr></table>')

LISTING = ('<h2>Аэрограф AS</h2><table><tr><td>Наименование</td><td>Номер арт.</td><td>Цена, руб. с НДС</td><td>Наличие</td><td></td></tr>'
           f'<tr><td>Аэрограф AS</td><td>210 1050</td><td>6 840</td><td><a name="art2101050"></a>под заказ</td><td>{buy(1)}</td></tr>'
           f'<tr><td><a href="../other/gemma.htm">Система Гемма</a></td><td>400 0002</td><td>31 200</td><td><a name="art4000002"></a>под заказ</td><td>{buy(2)}</td></tr>'
           f'<tr><td>Форсунка 0,3 мм</td><td>210 1052</td><td>2 160</td><td><a name="art2101052"></a>на складе</td><td>{buy(3)}</td></tr></table>')

TILES = ('<table><tr><td><div><strong>Скоба 6 мм</strong>, упаковка 5.000 шт.<br>Номер арт. 240 5406 Цена (с НДС): '
         '<span class="itemprice">600</span> руб. за упаковку<br>Наличие: <a name="art2405406"></a>на складе<br>'
         '<a class="bnt_to_cart" onclick="add_to_cart(\'43\',\'1\', \'\')">В корзину</a></div></td>'
         '<td><div><strong>Зубило 20 мм</strong><br>Номер арт. 240 2227, цена (с НДС): <span class="itemprice">1 320</span> руб.'
         '<br>Наличие: <a name="art2402227"></a>под заказ<br>'
         '<a class="bnt_zak" onclick="zak(\'43\',\'2\', \'\')">Заказать</a></div></td></tr></table>')


def by_id(products):
    return {p.site_internal_id: p for p in products}


def test_model_matrix_gives_one_product_per_column():
    url = BASE + '/compressor/porsche/airstar_503.htm'
    products = by_id(parse_uss_stanko_family(page(MATRIX, 'Передвижной компрессор Airstar 503/50 / Airstar 503/100', '/compressor/porsche/airstar_503.htm'), source_url=url))
    big = products[member_id(url, '200 9531')]
    assert set(products) == {member_id(url, '200 9530'), member_id(url, '200 9531')}
    assert big.name == 'Передвижной компрессор Airstar 503/100' and big.supplier_model == 'Airstar 503/100'
    assert int(big.price.current_price) == 118380 and big.availability == 'InStock' and big.manufacturer_article == '200 9531'
    assert ('Объем ресивера', '100 литров') in big.technical_properties and ('Тип конструкции', 'HOS') in big.technical_properties
    assert big.source_url == url and member_id(url, '200 9531') == 'uss:compressor/porsche/airstar_503.htm#art2009531'


def test_voltage_versions_are_products_and_accessories_stay_with_their_page():
    url = BASE + '/mach/cnc/tu2506_cnc.htm'
    products = parse_uss_stanko_family(page(VOLTAGE, 'Настольный токарный станок с ЧПУ TU2506 CNC', '/mach/cnc/tu2506_cnc.htm'), source_url=url)
    assert sorted(p.manufacturer_article for p in products) == ['342 5001K', '342 5003K']
    assert {p.name for p in products} == {'Настольный токарный станок с ЧПУ TU2506 CNC (220 В)',
                                          'Настольный токарный станок с ЧПУ TU2506 CNC (380 В)'}


def test_listing_skips_rows_owned_by_another_page():
    url = BASE + '/compressor/pneumo/kraskopult.htm'
    products = parse_uss_stanko_family(page(LISTING, 'Краскопульты Aircraft', '/compressor/pneumo/kraskopult.htm'), source_url=url)
    assert sorted(p.name for p in products) == ['Аэрограф AS', 'Форсунка 0,3 мм']


def test_accessory_tiles_keep_the_price_unit_as_evidence():
    url = BASE + '/compressor/pneumo/skoba.htm'
    products = by_id(parse_uss_stanko_family(page(TILES, 'Скобозабивные пистолеты', '/compressor/pneumo/skoba.htm'), source_url=url))
    staple = products[member_id(url, '240 5406')]
    assert staple.name == 'Скоба 6 мм, упаковка 5.000 шт' and int(staple.price.current_price) == 600
    assert ('Цена указана за', 'упаковку') in staple.technical_properties
    assert products[member_id(url, '240 2227')].availability == 'PreOrder'


def test_overview_pages_and_unknown_reasons_give_nothing():
    index = page(LISTING, 'Деревообрабатывающие станки', '/derevo/index.htm')
    assert parse_uss_stanko_family(index, source_url=BASE + '/derevo/index.htm') == ()
    assert family_id(BASE + '/derevo/lathes/index.htm') == 'uss:derevo/lathes'
    good = page(MATRIX, 'Компрессор Airstar 503/50', '/compressor/porsche/airstar_503.htm')
    assert parse_family('uss_stanko', good, BASE + '/compressor/porsche/airstar_503.htm', 'AMBIGUOUS:MULTI_VARIANT')
    assert parse_family('uss_stanko', good, BASE + '/compressor/porsche/airstar_503.htm', 'AMBIGUOUS:source_identity_unresolved') == ()
    assert parse_family('ltt_msk', good, BASE + '/compressor/porsche/airstar_503.htm', 'AMBIGUOUS:MULTI_VARIANT') == ()


def test_model_page_without_any_offer_is_named_not_an_error():
    from universal_supplier.ltt_uss_capture import _card_gate
    body = ('<table class="data"><tr><td>Модель</td><td>CDS6250B</td><td>CDS6250C</td></tr>'
            '<tr><td>Длина</td><td>1000 мм</td><td>1500 мм</td></tr></table>')
    status, reasons = _card_gate('uss_stanko', page(body, 'Токарный станок CDS6250B / CDS6250C', '/dmtg/x/cds6250b.htm'),
                                 BASE + '/dmtg/x/cds6250b.htm')
    assert (status.value, reasons) == ('NON_PRODUCT_CATEGORY_PAGE', ('USS_NO_OFFER_PAGE',))


def test_ruble_sign_inside_the_price_is_currency_evidence():
    """Prod jobs 311/314: label «Цена (с НДС)» has no ruble sign, the price «1 320 руб.» has one."""
    url = BASE + '/compressor/pneumo/skoba.htm'
    products = by_id(parse_uss_stanko_family(page(TILES, 'Скобозабивные пистолеты', '/compressor/pneumo/skoba.htm'), source_url=url))
    for article in ('240 5406', '240 2227'):
        price = products[member_id(url, article)].price
        assert price.state.value == 'numeric_public' and price.currency == 'RUB'


def test_price_without_any_currency_evidence_is_named_not_stored_as_numeric():
    url = BASE + '/cnc/lathe.htm'
    body = ('<table><tr><td>Наименование</td><td>Номер арт.</td><td>Цена с НДС</td><td>Наличие</td><td></td></tr>'
            f'<tr><td>Токарный станок</td><td>101 2001</td><td>6 840</td><td><a name="art1012001"></a>на складе</td><td>{buy(1)}</td></tr></table>')
    products = parse_uss_stanko_family(page(body, 'Токарный станок', '/cnc/lathe.htm'), source_url=url)
    price = products[0].price
    assert price.state.value == 'parse_error' and price.current_price is None and price.currency is None
    assert 'currency_unproven' in price.diagnostics


def _stock(art):
    return f'<a name="art{art.replace(" ", "")}"></a>под заказ'


RAGGED = ('<table class="data"><tr><td colspan="3">Основные технические характеристики</td></tr>'
          '<tr><td>Модель</td><td>TU2506</td><td>TU2506V</td></tr>'
          f'<tr><td>Номер арт.</td><td>342 5001 (220 В)</td><td>342 5006</td></tr>'
          '<tr><td>Цена (с учетом НДС), руб.</td><td>210 240</td><td>345 180</td></tr>'
          f'<tr><td>Наличие</td><td>{_stock("342 5001")}</td><td>{_stock("342 5006")}</td></tr>'
          f'<tr><td></td><td>{buy(1)}</td><td>{buy(2)}</td></tr>'
          # a narrower block under the same header: the second cell is empty
          '<tr><td>Номер арт.</td><td>342 5003 (380 В)</td><td></td></tr>'
          '<tr><td>Цена (с учетом НДС), руб.</td><td>210 240</td><td></td></tr>'
          f'<tr><td>Наличие</td><td>{_stock("342 5003")}</td><td></td></tr>'
          f'<tr><td></td><td>{buy(3)}</td><td></td></tr>'
          '<tr><td colspan="3">Технические характеристики</td></tr>'
          '<tr><td>Двигатель</td><td>750 Вт</td></tr></table>')


def test_narrower_second_block_gives_its_own_article():
    """Prod pages d240, d280, tu2406, d320, d420: blocks of different width in one table."""
    url = BASE + '/mach/lathes/d240.htm'
    products = by_id(parse_uss_stanko_family(page(RAGGED, 'Станки токарные настольные Optimum TU2506', '/mach/lathes/d240.htm'), source_url=url))
    assert sorted(i.rsplit('#art', 1)[1] for i in products) == ['3425001', '3425003', '3425006']
    wide = products[member_id(url, '342 5006')]
    narrow = products[member_id(url, '342 5003')]
    assert int(wide.price.current_price) == 345180 and wide.price.currency == 'RUB'
    assert int(narrow.price.current_price) == 210240 and narrow.supplier_model == 'TU2506'
    # Several article blocks: specification columns cannot be tied to a block, only shared rows stay.
    assert ('Двигатель', '750 Вт') in narrow.technical_properties


def test_missing_cell_for_a_listed_article_is_still_unproven():
    broken = RAGGED.replace('<td>345 180</td>', '<td></td>')
    assert parse_uss_stanko_family(page(broken, 'Станки', '/mach/lathes/d240.htm'),
                                   source_url=BASE + '/mach/lathes/d240.htm') == ()


def test_accessory_heading_h3_ends_the_page_and_its_own_h1_is_ignored():
    """Prod page msr.htm: the accessory group opens with an h3 and its own h1."""
    body = ('<table class="data"><tr><td>Модель</td><td>MSR 4</td><td>MSR 7</td></tr>'
            f'<tr><td>Номер арт.</td><td>335 7610</td><td>335 7611</td></tr>'
            '<tr><td>Цена (с учетом НДС), руб</td><td>20 520</td><td>33 540</td></tr>'
            f'<tr><td>Наличие</td><td>{_stock("335 7610")}</td><td>{_stock("335 7611")}</td></tr>'
            f'<tr><td></td><td>{buy(1)}</td><td>{buy(2)}</td></tr></table>'
            '<h3>Рекомендуемые дополнительные принадлежности:</h3>'
            '<h1 class="zagolovok_opt">Измерительная система LMS 1</h1>'
            '<table class="data"><tr><td>Модель</td><td>LMS 1</td></tr>'
            f'<tr><td>Номер арт.</td><td>338 3881</td></tr><tr><td>Цена, руб</td><td>9 000</td></tr>'
            f'<tr><td>Наличие</td><td>{_stock("338 3881")}</td></tr><tr><td></td><td>{buy(3)}</td></tr></table>')
    url = BASE + '/mach/sagen/msr.htm'
    source = page(body, 'Рольганги MSR 4, MSR 7', '/mach/sagen/msr.htm')
    assert sorted(p.manufacturer_article for p in parse_uss_stanko_family(source, source_url=url)) == ['335 7610', '335 7611']
    # Two headings without the accessory marker stay unproven.
    assert parse_uss_stanko_family(source.replace('<h3>Рекомендуемые дополнительные принадлежности:</h3>', ''),
                                   source_url=url) == ()


def test_page_without_h1_takes_names_from_its_own_table_titles():
    """Prod page instr_frez.htm: sets under h2 headings, no h1 at all."""
    body = ('<h2>Набор фрез 3 - 20 мм 20 шт.</h2>'
            '<table class="data"><tr><td></td><td>Номер арт.</td><td>Цена, руб. с НДС</td><td>Наличие</td><td></td></tr>'
            f'<tr><td>Набор фрез 3 - 20 мм 20 шт.</td><td>335 2255</td><td>13 860</td><td>{_stock("335 2255")}</td><td>{buy(1)}</td></tr></table>')
    source = page(body, '', '/mach/instrument/instr_frez.htm').replace('<h1 class="zagolovok_x"></h1>', '')
    products = parse_uss_stanko_family(source, source_url=BASE + '/mach/instrument/instr_frez.htm')
    assert [p.manufacturer_article for p in products] == ['335 2255']
    assert products[0].name == 'Набор фрез 3 - 20 мм 20 шт'


def test_dash_cell_means_no_product_in_that_column():
    """Prod pages gu_20_25, gu_20b_25b, gu_20p_25p, gu_20s_25s: «-» stands for a model without 220 V version."""
    body = ('<table class="data"><tr><td colspan="3">Основные технические характеристики</td></tr>'
            '<tr><td>Модель</td><td>GU 20</td><td>GU 25</td></tr>'
            f'<tr><td>Номер арт. (220 В)</td><td>310 1515</td><td>-</td></tr>'
            '<tr><td>Цена (с учетом НДС), руб</td><td>20 940</td><td>-</td></tr>'
            f'<tr><td>Наличие</td><td>{_stock("310 1515")}</td><td>-</td></tr>'
            f'<tr><td></td><td>{buy(1)}</td><td>-</td></tr>'
            f'<tr><td>Номер арт. (380 В)</td><td>310 1520</td><td>310 1525</td></tr>'
            '<tr><td>Цена (с учетом НДС), руб</td><td>23 100</td><td>33 120</td></tr>'
            f'<tr><td>Наличие</td><td>{_stock("310 1520")}</td><td>{_stock("310 1525")}</td></tr>'
            f'<tr><td></td><td>{buy(2)}</td><td>{buy(3)}</td></tr></table>')
    url = BASE + '/mach/zat/gu_20_25.htm'
    products = by_id(parse_uss_stanko_family(page(body, 'Станки точильные Optimum GU20 / GU25', '/mach/zat/gu_20_25.htm'), source_url=url))
    assert sorted(i.rsplit('#art', 1)[1] for i in products) == ['3101515', '3101520', '3101525']
    assert products[member_id(url, '310 1515')].supplier_model == 'GU 20'
    assert int(products[member_id(url, '310 1525')].price.current_price) == 33120
    # A dash in the price cell of a listed article is still unproven.
    broken = body.replace('<td>20 940</td><td>-</td>', '<td>-</td><td>-</td>')
    assert parse_uss_stanko_family(page(broken, 'Станки', '/mach/zat/gu_20_25.htm'), source_url=url) == ()
