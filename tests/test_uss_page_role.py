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
