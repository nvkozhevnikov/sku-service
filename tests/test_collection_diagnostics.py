from universal_supplier.control_plane.collection_diagnostics import (
    ADMIN_ACTION, ADMIN_ACTION_NO_CODE, journal_rows, problem_action, stop_summary)


def test_admin_action_mentions_code_only_when_there_is_one():
    assert problem_action('SOME_NEW_CODE') == ADMIN_ACTION
    assert problem_action(None) == ADMIN_ACTION_NO_CODE
    assert problem_action('free text with <b>html</b>') == ADMIN_ACTION_NO_CODE


def test_failed_run_without_reason_still_says_it_stopped():
    summary = stop_summary({'status': 'failed', 'metadata': {}}, {}, False, None)
    assert summary['message'].startswith('Сбор остановлен.') and summary['code'] is None
    assert summary['action'] == ADMIN_ACTION_NO_CODE


def test_skipped_pagination_uses_a_source_neutral_code():
    rows = list(journal_rows({}, {'skipped_pagination_sections': ['https://example.test/catalog/']}))
    assert [r['code'] for r in rows] == ['DISCOVERY_PAGINATION_SKIPPED']
