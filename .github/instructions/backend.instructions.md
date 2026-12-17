---
description: Lean ERP backend rules
applyTo: 'backend/**/*.py'
---

Follow root AGENTS.md. Preserve project scope, role filtering, audit history, soft deletion and monetary ledger immutability. Business writes use service transactions and ActionReceipt; tests are registered once in scripts/ci/backend_test_matrix.py. Never bypass schema_guard or operate on an old database.

For a discrepancy, compare the same record under the same account across the relevant list, detail, export and ledger queries. Check active and historical records before proposing a data correction. For writes, verify the resulting state and linked records, including rejection, rollback and retries when relevant. Exercise the actual combination of roles and project membership. Keep financial precision and rounding consistent with the contract. Run writes only in the authorized environment.
