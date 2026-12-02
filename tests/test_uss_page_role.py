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
