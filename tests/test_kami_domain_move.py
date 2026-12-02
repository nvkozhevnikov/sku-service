"""KAMI moved www.stanki.ru -> kami-stanki.ru on 02.12.2026 (301, same paths)."""
from pathlib import Path

import pytest

from universal_supplier.adapters import kami
from universal_supplier.adapters.kami import canonical_source_url, traversal_url_is_safe
from universal_supplier.control_plane.source_discovery import HOSTS, root_urls, validate_node

NEW = 'https://kami-stanki.ru'
PATH = '/catalog/formatno_raskroechnye_stanki/filato_3200/'


def test_collection_runs_on_the_new_host():
    assert HOSTS['kami'] == 'kami-stanki.ru' == kami.HOST
    assert root_urls('kami') == [NEW + '/catalog/', NEW + '/bu/']
    assert kami.KamiAdapter.base_url == NEW + '/'
    assert validate_node('kami', NEW + '/catalog/x/?PAGEN_1=2')


@pytest.mark.parametrize('url,expected', [
    (NEW + PATH, NEW + PATH),
    ('https://www.kami-stanki.ru' + PATH.rstrip('/'), NEW + PATH),
    # Saved pages keep their own host: normalisation never crosses domains.
    ('https://stanki.ru' + PATH, 'https://www.stanki.ru' + PATH),
    ('https://www.stanki.ru' + PATH, 'https://www.stanki.ru' + PATH),
])
def test_canonical_url_stays_inside_its_domain(url, expected):
    assert canonical_source_url(url) == expected


@pytest.mark.parametrize('url', ['https://evil.example' + PATH, 'https://kami-stanki.ru.evil.example' + PATH,
                                 'http://kami-stanki.ru' + PATH, 'https://kami-stanki.ru' + PATH + '?a=1'])
def test_other_hosts_and_unsafe_urls_are_refused(url):
    with pytest.raises(ValueError):
        canonical_source_url(url)
    assert not traversal_url_is_safe(url)


def test_migration_moves_only_queue_fields():
    sql = (Path(__file__).parents[1] / 'migrations/026_kami_domain_move.sql').read_text(encoding='utf-8')
    statements = [s for s in sql.split(';') if s.strip() and not s.strip().startswith('--') or 'UPDATE' in s]
    targets = sorted({line.split()[1] for s in statements for line in s.splitlines() if line.strip().startswith('UPDATE')})
    assert targets == ['source_products', 'suppliers']
    assert 'supplier_http_captures' not in sql and "s.code = 'kami'" in sql
