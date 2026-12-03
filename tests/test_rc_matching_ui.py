from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape


def test_rc_matching_page_shows_status_filters_both_sides_and_evidence():
    template_root = Path(__file__).resolve().parents[1] / "universal_supplier" / "control_plane" / "templates"
    env = Environment(loader=FileSystemLoader(template_root), autoescape=select_autoescape(["html"]))
    from universal_supplier.control_plane.web import safe_http_url
    env.filters["safe_http_url"] = safe_http_url
    from universal_supplier.control_plane.presentation import display_timestamp
    env.filters["msk"] = display_timestamp
    body = env.get_template("commercial_proposals.html").render(
        url_for=lambda *_args, **_kwargs: "/static/file.css", current_user=None,
        safety_banner="import disabled", unavailable="", active="commercial_qa",
        proposals={"registry_sha256": "a" * 64, "manifest_sha256": "b" * 64, "sha256": "c" * 64,
                   "counts": {"existing": 1, "new": 1, "review": 1, "review_only": 0, "conflict": 1},
                   "tables": {"existing": [{"selected_source_proposed": "beka_mak", "source_external_id": "19240",
                                            "model": "BMS 230 DG", "source_url": "https://beka-mak.su/product/example/",
                                            "sterbrust_product_id": "18077", "sterbrust_name": "Sterbrust BMS 230 DG",
                                            "price": "772191", "currency": "RUB", "availability": "in_stock",
                                            "observed_at": "2026-09-30T00:00:00+00:00", "all_source_offers": []}],
                              "new": [{"new_candidate_id": "NEWC-EXAMPLE", "source": "intervesp",
                                       "external_id": "1", "source_url": "https://intervesp.ru/catalog/example/",
                                       "model": "BMSX", "execution": "BMSX-WP2", "section_id": 4004,
                                       "section_path": "Станки / Ленточнопильные"}],
                              "review": [{"source": "intervesp", "external_id": "2", "model": "BMSY-440DGH-WP2",
                                          "source_url": "https://intervesp.ru/catalog/example2/",
                                          "export_status": "CONFLICT", "export_reason": "execution_mismatch",
                                          "proposed_sterbrust_id": "18077", "match_status": "CONFLICT",
                                          "match_conflicts": ["WP2 != base"]}]}})
    assert 'value="existing"' in body and 'value="new"' in body
    assert 'value="review"' in body and 'value="conflict"' in body
    assert "beka_mak" in body and "Sterbrust BMS 230 DG" in body
    assert "NEWC-EXAMPLE" in body and "SECTION_ID 4004" in body
    assert "WP2 != base" in body and "Предполагаемый ID 18077" in body


def test_rc_dashboard_templates_label_sources_and_link_proposals():
    # Dashboard since d5fe127: workspace grid + _supplier_cards partial; the proposals
    # link lives in the shared navigation (base.html). The former "не включают
    # отдельные диагностические предложения" note was removed from the UI there.
    root = Path(__file__).resolve().parents[1] / "universal_supplier" / "control_plane" / "templates"
    template = "".join((root / name).read_text(encoding="utf-8") for name in ("dashboard.html", "_supplier_cards.html"))
    assert "'товаров' if s.products is not none else 'источник не подключён'" in template
    assert "активных товаров" not in template
    # fef9671 moved the navigation into _workspace_navigation.html.
    assert 'href="/commercial-qa/proposals"' in (root / "_workspace_navigation.html").read_text(encoding="utf-8")
