import pytest
from universal_supplier.adapters import yumz
from universal_supplier.control_plane.source_discovery import root_urls, decode_node
from universal_supplier.control_plane.source_jobs import parse_existing
from universal_supplier.http_capture import sanitise_html

URL = yumz.BASE + "/catalog/ng20/"
ROOT = yumz.BASE + yumz.ROOT
CARD = f"""<html><head><link rel="canonical" href="{URL}"></head>
<body class="single-catalog postid-20"><main><div class="page-right">
<div class="cart__info"><h1>НГ20 Ножницы</h1><div class="price_single">Цена по запросу</div></div>
<div id="comparison"><table><thead><tr><th>X</th><th><a href="{URL}">НГ20</a></th><th>NG</th></tr></thead>
<tbody><tr><td>Толщина</td><td>20</td><td>50</td></tr></tbody></table></div></div></main></body></html>"""


def test_yumz():
    assert root_urls("yumz") == [ROOT]
    item = f"<url><loc>{URL}</loc></url>"
    xml = f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{item}{item}</urlset>'
    assert [e["url"] for e in decode_node("yumz", ROOT, xml.encode())[1]] == [URL]
    p = parse_existing("yumz", sanitise_html(CARD.encode()).decode(), URL)
    assert p.technical_properties == (("Толщина", "20"),)
    assert p.supplier_model == "НГ20" and p.site_internal_id == "20"
    assert p.price.state.value == "price_on_request" and p.availability is None
    with pytest.raises(ValueError):
        parse_existing("yumz", CARD, URL.replace("20", "21"))
    with pytest.raises(ValueError):
        decode_node("yumz", ROOT, b"<!DOCTYPE x><x/>")


@pytest.mark.parametrize("url", [URL+"?x", URL+"#x", URL+"../", URL.replace(".group", ".group.example"), ROOT])
def test_invalid_url(url):
    with pytest.raises(ValueError):
        yumz.checked_url(url, detail=True)


def test_new_layout():
    html = CARD.replace("cart__info", "umz-ph26__info").replace("price_single", "umz-ph26__price")
    html = html.replace("</h1>", '</h1><span class="umz-ph26__stock">В наличии</span>')
    card = parse_existing("yumz", sanitise_html(html.encode()).decode(), URL)
    assert card.availability == "InStock" and card.price.current_price is None
