import copy
import json
from pathlib import Path
import unittest
from universal_supplier.new_readiness import propose_readiness


class TwoReadinessTests(unittest.TestCase):









    def test_identity_not_full_and_no_sterbrust_id(self):
        row = {'classification': 'NEW_CANDIDATE', 'new_candidate_id': 'NEW-source'}
        advisory = {'CHARACTERISTIC_CONTRADICTION': {'blocked': False},
                    'CANONICAL_ABSENCE_SUPPORT': {'verified': True}, 'SECTION_EVIDENCE': {'verified': True},
                    'CHARACTERISTIC_IDENTITY_SUPPORT': {'identity_evidence_complete': True}}
        before = copy.deepcopy(row)
        out = propose_readiness(row, advisory, dedup_verified=True, group_id='NEWG-local')
        self.assertEqual(out['state'], 'READY_TO_CREATE_IDENTITY')
        self.assertFalse(out['full_ready']); self.assertIsNone(out['sterbrust_product_id'])
        self.assertEqual(row, before)
        self.assertEqual(out, propose_readiness(row, advisory, dedup_verified=True, group_id='NEWG-local'))

    def test_scoped_artifact_preserves_4405_other_rows(self):
        root = Path(__file__).resolve().parents[1]
        out = root / 'reports/RC_LOCAL/TWO_NEW_IDENTITY_ACCEPTED_2026-10-02'
        if not out.exists(): self.skipTest('Accepted artifact not generated yet')
        old = json.loads((root/'reports/RC_LOCAL/TARGETED_NINE_INTEGRATION_2026-10-02/ACCEPTED/MATCHING_ACCEPTED.json').read_text(encoding='utf-8'))['rows']
        new = json.loads((out/'MATCHING_ACCEPTED.json').read_text(encoding='utf-8'))['rows']
        changes = [(a,b) for a,b in zip(old,new) if a != b]
        self.assertEqual(len(changes), 2)
        for a,b in changes:
            self.assertEqual(a['classification'], 'REVIEW')
            self.assertEqual(b['classification'], 'READY_TO_CREATE_IDENTITY')
            self.assertIsNone(b['sterbrust_product_id'])
            self.assertFalse(b['readiness']['full_ready'])
            for field in ('source','external_id','source_product_id','offer_id','model','execution','properties','observed_properties'):
                self.assertEqual(a.get(field), b.get(field))

    def test_operator_section_scopes_exact_two_not_category_mapping(self):
        root = Path(__file__).resolve().parents[1]
        path = root/'reports/RC_LOCAL/TWO_NEW_IDENTITY_ACCEPTED_2026-10-02/READINESS_PROOFS.json'
        if not path.exists(): self.skipTest('Accepted artifact not generated yet')
        proofs = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual({(p['model'], p['section']['id']) for p in proofs}, {('UYYM-120',5641), ('HTZ-800 RS',4583)})
        for p in proofs:
            self.assertEqual(p['section']['scope'], {'source':p['source'],'external_id':p['external_id']})
            self.assertEqual(p['section']['provenance'], 'OPERATOR-CONFIRMED')

