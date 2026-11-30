# Working rules

## Branches and deployment (owner rule, 2026-11-30)

- `develop` is for development only. Feature and fix branches merge into it;
  CI must be green there. Nothing is deployed from `develop`.
- `production` is the only source for the server (`sku.tocomm.ru`, VM 103).
  It moves only by fast-forward (or merge) from a `develop` commit whose CI is
  green; never commit to it directly, never force-push or delete it.
- Deploy only `production` (RUNBOOK.md §6.3). The server checkout stays on the
  `production` branch, and `RELEASE_GIT_SHA` equals `origin/production`.

# Policy V2 working rules

OPERATOR-CONFIRMED 2026-10-08 (`bf5d1d67`) authorizes current V2.1 feature
checkpoint commit/push only after dump/restore/test/identity/hash/scope gates.
Do not repeat matching/apply/replay or evaluate/apply selection in finalization.
Use [CURRENT_STATE](CURRENT_STATE.md) and the versioned finalization receipts.

V2.1 continuation (`2ec9a0b6`): preserve rejected V2 evidence; token-aware plus,
role-aligned material numeric contradictions, then fresh5264 proposal/QA before
conditional accepted KAMI persistence. Do not apply old704 or force a target count.
No source facts or supplier-state refresh. Normal repository validation timestamps
are audit writes, not commercial/identity drift; label replay semantic precisely.

OPERATOR-CONFIRMED 2026-10-08. See [acceptance contract](ACCEPTANCE_MATRIX.md).

1. Frozen source and pinned canonical snapshot only; supplier HTTP=0.
2. Separate exact retrieval from full execution acceptance. Preserve raw evidence.
3. Characteristics support/contradict/disambiguate; never require N agreements.
4. Do not hide same-role contradictions or select convenient duplicate values.
5. Safe punctuation/spacing, generic nouns and exact variants in series names are
   not blockers. Explicit suffixes and actual parent matrices remain meaningful.
6. Proven/scoped IDENTITY_ALIAS may support acceptance; SEARCH_SYNONYM cannot.
7. Review unresolved duplicate canonical IDs or fixture resolution; never guess.
8. Proposal/QA is DONE, RC lifecycle is APPLIED only after authorized gates, and
   independent post-state/replay is VERIFIED. Green tests are not production proof.
9. Preserve effective manual mapping authority and source/offer/namespace isolation.
10. No protected branch mutation, production/ESOL/import/deploy/scheduler/publication.
