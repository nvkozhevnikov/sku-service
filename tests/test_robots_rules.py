import pytest

from universal_supplier.robots_rules import RobotsRules

AGENT = 'UniversalSupplierReadOnly/1.0'


def rules(text):
    return RobotsRules(text.splitlines(), AGENT)


def test_query_rule_on_home_does_not_block_site():
    r = rules('User-agent: *\nDisallow: /?\n')
    assert r.can_fetch(AGENT, 'https://x.test/catalog/')
    assert r.can_fetch(AGENT, 'https://x.test/')
    assert not r.can_fetch(AGENT, 'https://x.test/?page=2')


def test_wildcards_end_anchor_and_longest_match():
    r = rules('User-agent: *\nDisallow: /*?\nDisallow: /*.pdf$\nAllow: /catalog/*?page=\nDisallow: /catalog/private\n')
    assert not r.can_fetch(AGENT, 'https://x.test/item/?a=1')
    assert r.can_fetch(AGENT, 'https://x.test/catalog/a/?page=2')
    assert not r.can_fetch(AGENT, 'https://x.test/files/a.pdf')
    assert r.can_fetch(AGENT, 'https://x.test/files/a.pdf?x')  is False  # still "/*?"
    assert r.can_fetch(AGENT, 'https://x.test/files/a.pdfx')
    assert not r.can_fetch(AGENT, 'https://x.test/catalog/private/1/')


def test_tie_goes_to_allow_and_empty_disallow_allows_all():
    assert rules('User-agent: *\nDisallow: /a\nAllow: /a\n').can_fetch(AGENT, 'https://x.test/a/')
    assert rules('User-agent: *\nDisallow:\n').can_fetch(AGENT, 'https://x.test/anything')


def test_own_group_beats_star_and_same_agent_groups_merge():
    text = ('User-agent: *\nDisallow: /\n\nUser-agent: UniversalSupplierReadOnly\nDisallow: /a/\n'
            '\nUser-agent: universalsupplierreadonly\nCrawl-delay: 4\nDisallow: /b/\n')
    r = rules(text)
    assert r.can_fetch(AGENT, 'https://x.test/c/')
    assert not r.can_fetch(AGENT, 'https://x.test/a/') and not r.can_fetch(AGENT, 'https://x.test/b/')
    assert r.crawl_delay(AGENT) == 4
    # A substring of our token does not select a group.
    assert not rules('User-agent: Universal\nAllow: /\nUser-agent: *\nDisallow: /\n').can_fetch(AGENT, 'https://x.test/')


def test_no_group_allows_and_grouped_agents_share_rules():
    assert rules('Disallow: /\n').can_fetch(AGENT, 'https://x.test/')
    r = rules('User-agent: Googlebot\nUser-agent: *\nDisallow: /x/\n')
    assert not r.can_fetch(AGENT, 'https://x.test/x/1')


def test_encoding_is_normalized():
    r = rules('User-agent: *\nDisallow: /каталог/\n')
    assert not r.can_fetch(AGENT, 'https://x.test/%D0%BA%D0%B0%D1%82%D0%B0%D0%BB%D0%BE%D0%B3/1/')
    assert rules('User-agent: *\nDisallow: /%D0%BA/\n').can_fetch(AGENT, 'https://x.test/%d0%bb/')


@pytest.mark.parametrize('value,expected', [('1/5', (1, 5.0)), ('2/1m', (2, 60.0)), ('bad', None), ('0/5', None)])
def test_request_rate(value, expected):
    rate = rules(f'User-agent: *\nRequest-rate: {value}\n').request_rate(AGENT)
    assert (None if rate is None else (rate.requests, rate.seconds)) == expected


def test_invalid_crawl_delay_is_ignored():
    assert rules('User-agent: *\nCrawl-delay: soon\n').crawl_delay(AGENT) is None
    assert rules('User-agent: *\nCrawl-delay: nan\n').crawl_delay(AGENT) is None
