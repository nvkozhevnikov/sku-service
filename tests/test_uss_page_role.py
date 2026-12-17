import pytest

from universal_supplier.adapters.uss_stanko import uss_page_role
from universal_supplier.control_plane.source_jobs import parse_existing

BASE = 'https://uss-stanko.com'


def listing_row(art, price):
    return ('<table><tr><td bgcolor="#CCCCCC" colspan="2"><strong>Машина</strong></td></tr>'
            f'<tr><td class="text3">Номер арт.</td><td class="text4">{art}</td></tr>'
            f'<tr><td bgcolor="#F0F0F0" class="text3"><strong>Цена (с учетом НДС), руб </strong></td>'
            f'<td class="text4"><strong><span class="itemprice">{price}</span></strong></td></tr></table>')


MULTI = ('<html><body><h1 class="zagolovok_air">Пневматические дрели</h1>'
         + listing_row('240 4100', '4 800') + listing_row('240 4200', '13 980') + '</body></html>')
INDEX = ('<html><body><h1 class="zagolovok_hs">Токарные станки по дереву</h1>'
         '<a href="db1100.htm">DB1100</a><a href="/derevo/lathes/db450.htm">DB450</a>'
         '<a href="../pila/index.htm">Пилы</a></body></html>')


def test_multi_product_listing_is_not_a_card():
    assert uss_page_role(MULTI, BASE + '/compressor/pneumo/drill.htm') == 'USS_MULTI_PRODUCT_PAGE'
    with pytest.raises(ValueError, match='^NON_PRODUCT_CATEGORY_PAGE:USS_MULTI_PRODUCT_PAGE$'):
        parse_existing('uss_stanko', MULTI, BASE + '/compressor/pneumo/drill.htm')


def test_section_index_without_prices_is_not_a_card():
    assert uss_page_role(INDEX, BASE + '/derevo/lathes/index.htm') == 'USS_SECTION_INDEX'
    # The same markup on a non-index address stays a (broken) card, not a skip.
    assert uss_page_role(INDEX, BASE + '/derevo/lathes/db1100.htm') is None


def test_single_cards_are_never_skipped():
    one_listing_row = '<h1 class="zagolovok_x">Станок</h1>' + listing_row('1', '100')
    assert uss_page_role(one_listing_row, BASE + '/mach/a.htm') is None
    data_card = ('<h1 class="zagolovok_hs">Станок</h1><table class="data"><tr><td>Цена, руб</td><td>1</td></tr></table>'
                 + listing_row('1', '100') + listing_row('2', '200'))
    assert uss_page_role(data_card, BASE + '/mach/a.htm') is None
    index_with_price = INDEX.replace('</body>', '<table class="data"><tr><td>Цена</td><td>5</td></tr></table></body>')
    assert uss_page_role(index_with_price, BASE + '/derevo/lathes/index.htm') is None


def test_index_needs_two_sibling_pages():
    lone = '<h1 class="zagolovok_hs">Раздел</h1><a href="db1100.htm">DB1100</a><a href="../pila/x.htm">x</a>'
    assert uss_page_role(lone, BASE + '/derevo/lathes/index.htm') is None


def test_run_page_messages():
    from universal_supplier.control_plane.presentation import collection_issue_message
    def message(reason):
        return collection_issue_message({'isolation': {'category': 'page_role', 'reason': reason}})
    assert 'несколько товаров' in message('NON_PRODUCT_CATEGORY_PAGE:USS_MULTI_PRODUCT_PAGE')
    assert 'раздел каталога' in message('NON_PRODUCT_CATEGORY_PAGE:USS_SECTION_INDEX')


def column_table(*items):
    head = '<tr class="dop"><td>&nbsp;</td><td>Номер арт.</td><td>Цена,<br>руб. с НДС</td><td>Наличие</td><td>&nbsp;</td></tr>'
    rows = ''.join(
        f'<tr><td>{name}</td><td>{art}</td><td><span class="itemprice">{price}</span></td>'
        f'<td><a name="art{art.replace(" ", "")}"></a>на складе</td>'
        f'<td><a class="bnt_to_cart" onclick="add_to_cart(\'43\',\'{i}\', \'x.jpg\')">В корзину</a></td></tr>'
        for i, (name, art, price) in enumerate(items))
    return f'<table class="data">{head}{rows}</table>'


def gate(source, url):
    from universal_supplier.ltt_uss_capture import _card_gate
    status, diagnostics = _card_gate('uss_stanko', source, url)
    return status.value, diagnostics


def test_unpriced_index_and_catalog_pages_are_sections():
    from universal_supplier.adapters.uss_stanko import uss_unpriced_page_role
    page = '<html><body><h1 class="zagolovok_m">Вертикальные фрезерные обрабатывающие центры</h1><table class="ip"><tr><td><a href="/mach/vmc/a.htm">A</a></td></tr></table></body></html>'
    assert gate(page, BASE + '/mach/cnc_frez/index.htm') == ('NON_PRODUCT_CATEGORY_PAGE', ('USS_SECTION_INDEX',))
    assert uss_unpriced_page_role(page, BASE + '/mach/catalog.htm') == 'USS_SECTION_INDEX'
    # A non-index address or any commercial trace keeps the parser error.
    assert uss_unpriced_page_role(page, BASE + '/mach/cnc/a.htm') is None
    assert uss_unpriced_page_role(page.replace('</body>', 'Цена по запросу</body>'), BASE + '/mach/cnc_frez/index.htm') is None
    assert uss_unpriced_page_role(page.replace('</body>', '<a name="art1"></a></body>'), BASE + '/mach/cnc_frez/index.htm') is None


def test_several_article_tables_are_a_listing():
    page = ('<html><body><h1 class="zagolovok_air">Наборы пневмоинструмента Aircraft</h1>'
            '<h2>Набор 1</h2>' + column_table(('Набор 1', '240 0001', '1 000'))
            + '<h2>Набор 2</h2>' + column_table(('Набор 2', '240 0002', '2 000')) + '</body></html>')
    assert gate(page, BASE + '/compressor/pneumo/nabor.htm') == ('NON_PRODUCT_CATEGORY_PAGE', ('USS_MULTI_PRODUCT_PAGE',))


def test_one_table_selling_two_articles_is_multi_variant():
    page = ('<html><body><h1 class="zagolovok_m">Cистема обработки ГеММа 3D</h1>'
            + column_table(('Гемма 3D (фрезерная)', '400 0001', '46 800'), ('Гемма 3D (токарная)', '400 0002', '31 200'))
            .replace('</table>', '<tr><td></td><td></td><td></td><td></td><td></td></tr></table>') + '</body></html>')
    assert gate(page, BASE + '/mach/cnc/gemma.htm') == ('AMBIGUOUS', ('MULTI_VARIANT',))


def test_single_unparsed_card_stays_a_parser_error():
    page = ('<html><body><h1 class="zagolovok_air">Обдувочные пистолеты Aircraft</h1>'
            + column_table(('Пистолет', '240 0001', '1 000')) + '</body></html>')
    assert gate(page, BASE + '/compressor/pneumo/pistolet.htm') == ('AMBIGUOUS', ('uss_spec_table_missing',))


def _page(h1, body, cls='zagolovok_opt'):
    return f'<html><body><div id="div_body"><h1 class="{cls}">{h1}</h1>{body}</div></body></html>'


def test_reference_articles_are_named_not_errors():
    from universal_supplier.adapters.uss_stanko import uss_unpriced_page_role
    for h1, url in (('Нормы точности фрезерных станков: BF16 Vario', '/mach/frez/pruf_bf16.htm'),
                    ('Рекомендуемые режимы резания ленточных пил.', '/mach/sagen/rr.htm'),
                    ('Характеристики и возможности токарных станков', '/mach/lathes/tokar_xar.htm')):
        source = _page(h1, '<table><tr><td>Радиальное биение</td><td>0,015 мм</td></tr></table>')
        assert gate(source, BASE + url) == ('NON_PRODUCT_CATEGORY_PAGE', ('USS_REFERENCE_PAGE',))
    # An unpriced page with another heading keeps the parser error.
    other = _page('Токарный станок Optimum', '<table><tr><td>Модель</td><td>A1</td></tr></table>')
    assert uss_unpriced_page_role(other, BASE + '/mach/lathes/a1.htm') is None


def test_list_of_machines_without_offers_is_a_category_listing():
    links = ''.join(f'<tr><td><a href="m{i}.htm">M{i}</a></td><td>{100 + i} 460 руб</td></tr>' for i in range(4))
    source = _page('Настольные станки', f'<table>{links}</table>')
    assert gate(source, BASE + '/mach/frez/nastolnie.htm') == ('NON_PRODUCT_CATEGORY_PAGE', ('USS_CATEGORY_LISTING',))
    # Too few prices or links: not enough evidence.
    few = _page('Станки', '<table><tr><td><a href="a.htm">A</a></td><td>100 460 руб</td></tr></table>')
    assert gate(few, BASE + '/mach/frez/few.htm')[0] == 'AMBIGUOUS'
    # Any article anchor or "Цена" label means a sales page, never a listing.
    assert gate(source.replace('</div>', 'Цена по запросу</div>'), BASE + '/mach/frez/nastolnie.htm')[0] == 'AMBIGUOUS'


def test_matrix_without_articles_and_price_on_request_sells_nothing():
    body = ('<table class="data"><tr><td>Модель</td><td>CDS6250B</td><td>CDS6250C</td></tr>'
            '<tr><td>Цена (с учетом НДС)</td><td>по запросу</td><td>по запросу</td></tr>'
            '<tr><td>Наличие</td><td>на складе</td><td>на складе</td></tr></table>')
    assert gate(_page('Токарный станок CDS6250B', body, 'zagolovok_x'), BASE + '/dmtg/x/cds6250b.htm') == (
        'NON_PRODUCT_CATEGORY_PAGE', ('USS_NO_OFFER_PAGE',))


def test_overview_index_repeating_section_offers_is_a_section_index():
    def one(i):  # the real page keeps each offer in its own small table
        return ('<table class="data"><tr><td></td><td>Номер арт.</td><td>Цена, руб. с НДС</td><td>Наличие</td><td></td></tr>'
                f'<tr><td>Набор {i}</td><td>344 160{i}</td><td>9 360</td><td><a name="art344160{i}"></a>на складе</td>'
                f'<td><a class="bnt_to_cart" onclick="add_to_cart(\'43\',\'{i}\', \'x.jpg\')">В корзину</a></td></tr></table>')
    source = _page('Режущий инструмент', ''.join(one(i) for i in range(3)))
    assert gate(source, BASE + '/mach/instrument/index.htm') == ('NON_PRODUCT_CATEGORY_PAGE', ('USS_SECTION_INDEX',))
    # Any other address with several offers keeps the existing listing role.
    assert gate(source, BASE + '/mach/instrument/instr_x.htm')[1] == ('USS_MULTI_PRODUCT_PAGE',)


def test_offers_commented_out_by_the_site_are_not_public():
    """Prod pages dpa21, dpa22, dro5: the whole offer table sits inside an HTML comment."""
    hidden = ('<!-- <table class="data"><tr><td>Устройство DPA 21</td><td>338 4020</td>'
              '<td><span class="itemprice">47 880</span></td><td><a name="art3384020"></a>под заказ</td>'
              '<td><a class="bnt_zak" onclick="zak(\'43\',\'1\', \'\')">Заказать</a></td></tr></table> -->')
    source = _page('Устройство цифровой индикации (УЦИ) DPA 21', '<p>Главные аргументы: качество и цена</p>' + hidden)
    assert gate(source, BASE + '/mach/zubehor/dpa21.htm') == ('NON_PRODUCT_CATEGORY_PAGE', ('USS_NO_OFFER_PAGE',))
    # The same table outside a comment is a sales page and is never named away.
    assert gate(source.replace('<!--', '').replace('-->', ''), BASE + '/mach/zubehor/dpa21.htm')[0] != 'NON_PRODUCT_CATEGORY_PAGE'


def test_list_of_machines_with_stock_words_but_no_prices_is_a_category_listing():
    """Prod page radialno_sverlilnie_stanki.htm: machines, links to their cards, «на складе»/«под заказ»."""
    rows = ''.join(f'<tr><td><a href="/dmtg/radial/z{i}.htm">Z{i}</a></td><td>ø40 мм, 4 кВт</td><td>{"на складе" if i % 2 else "под заказ"}</td></tr>'
                   for i in range(4))
    source = _page('Радиально сверлильные станки', f'<table>{rows}</table>')
    assert gate(source, BASE + '/mach/sver/radialno.htm') == ('NON_PRODUCT_CATEGORY_PAGE', ('USS_CATEGORY_LISTING',))


def test_overview_of_characteristics_is_a_reference_page():
    source = _page('Обзор характеристик и возможностей точильных станков Optimum', '<table><tr><td>GU15</td><td>0,45</td></tr></table>')
    assert gate(source, BASE + '/mach/zat/zat_har.htm') == ('NON_PRODUCT_CATEGORY_PAGE', ('USS_REFERENCE_PAGE',))
