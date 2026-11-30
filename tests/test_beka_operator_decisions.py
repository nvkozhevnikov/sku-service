import pytest
from sterbrust_matching.normalization import normalize_model
from copy import deepcopy
from universal_supplier.beka_operator_decisions import *
from scripts.audit_beka_visible_identity import load,OUT

@pytest.mark.parametrize('url',list(DECISIONS))
def test_exact_operator_equivalence_preserves_raw_fields(url):
    a=next(x for x in load(OUT/'SOURCE_IDENTITY_AUDIT.json') if x['url']==url); before=deepcopy(a)
    r=apply_decision(a)
    assert a==before and r['verdict']==RESOLVED
    assert r['visible_primary_model']==a['visible_primary_model']
    assert r['visible_article']==a['visible_article']
    assert r['aliases'][-1]['not_global_suffix_rule']
    assert not r['canonical_identity_confirmed']
    bad=deepcopy(a); bad['visible_article']=['BMSO-999NC']
    with pytest.raises(ValueError): apply_decision(bad)
    bad=deepcopy(a); bad['reasons'].append('ACCESSORY_MACHINE_IDENTITY_CONTEXT')
    with pytest.raises(ValueError): apply_decision(bad)

def test_unrelated_card_not_relaxed_and_coolant_exclusion_specific():
    a=next(x for x in load(OUT/'SOURCE_IDENTITY_AUDIT.json') if x['url']==COOLANT)
    assert apply_decision(a)['ledger_disposition']=='EXCLUDED_OPERATOR_INSUFFICIENT_IDENTITY'
    other={**a,'url':'https://beka-mak.su/product/another-consumable/'}
    assert apply_decision(other)==other
