# Homework 6 run log

## Task 2 · Daily sales

Prepared `20261202000000_inventory_daily_sales.sql` on `homework-6`. The operator clock locks the current run for the whole transaction. For each processed day it receives due lines, records actual sales for every SKU, deducts those units from stock, and records shortages separately. It receives deliveries on the target date before returning the new date and the total count of newly received lines. The existing date-only SQL function delegates to the same transaction. A conflicting sales row causes the entire advance to roll back. Reset recreates the original seed values and clears shortages through the sales history foreign key.

### Seed discrepancy

The historical PAPER seed gives `13, 15, 22, 23, 24, 22, 21` from Sunday through Saturday. The Task 2 acceptance case requires `20, 22, 20, 20, 22, 24, 12`. Both sum to 140. New PAPER rows use the Task 2 sequence. Historical PAPER rows and the PENS workshop annotation retain their original values. Other products use their original weekday formula.

### Changed expectations

| Previous test or demonstration | Task 2 expectation and reason |
| --- | --- |
| `supabase/verify_stage1.sql` and the PostgreSQL receipt test expected a separate receipt call to return 1 after advancing March 1–4. | The advance receives the WEST line due March 4, so the following receipt call returns 0. The NORTH line in the SQL demonstration remains outstanding until March 22. |
| The stage 1 SQL demonstration expected 260 PAPER after receiving the 100-unit WEST order. | PAPER is 198 before March 4 sales, calculated as 160 + 100 − 62 after sales on March 1–3. The PostgreSQL receipt test now asserts this balance too. |
| The notebook and Gradio walkthrough described an advance as moving the date and receiving due lines. The README stated that the advance did not deduct sales. | Both controls now run the daily sales transaction. They deduct sales up to yesterday and receive orders due today. The stage 1 operator example and the notebook disruption walkthrough use this convention. |
| The Task 1 Colab observation recorded the WEST order as **Received** after the advance to March 8. | The status and budget behavior still apply. With the same 100-unit order sent on March 1 and no other orders, Task 2 leaves 120 PAPER before March 8 sales after deducting 140 reams sold during March 1–7. The Task 1 observation remains a record of that earlier run. |

The migration adds no sales for dates skipped by an older clock. Start a fresh scenario to validate the full March timeline.

### Validation

`python -m pytest -q` passed against disposable PostgreSQL 18.7 with 29 tests and 16 subtests passing. The suite verified the no-order PAPER timeline, one sales row per SKU per processed day, the rolling demand estimate, arrival-day sales, positive sales after March 15, full reset, batch equivalence, rollback on duplicate rows, operator privileges, and concurrent advances over distinct dates. The notebook generator check passed, and the suite executed the generated application cells in isolation and verified checkpoint reconnection using the disposable database.

### Live deployment

Applied only `20261202000000_inventory_daily_sales.sql` to Supabase project `haxyeavqyigqngbutwlk` through the SSL session pooler. The six SQL statements and their Supabase migration history entry committed together after verification inside the transaction. A subsequent read-only transaction verified the ledger, exact clock function bodies and return types, RLS and private grants, and unchanged fingerprints for all 2,160 sales records, the simulation state, stock, orders, order lines, and decisions. The existing disruption run remains on March 8 with 260 PAPER reams and one order. Its earlier dates remain without generated sales. The notebook source check passed and the deployed clock return type matches the notebook call.

### Manual Colab validation and read-only database verification

The operator reset the disruption scenario to March 1 with 160 PAPER reams and placed no orders. The manual Colab run advanced to March 8, March 10, and March 17. At the intermediate stops, PAPER stock was 20 on March 8 and zero on March 10. The final live verification used read-only PostgreSQL transactions.

| Criterion | Result | Evidence |
| --- | --- | --- |
| 1. Current date | PASS | March 17, 2026. The disruption run has zero purchase orders. |
| 2. Sales coverage | PASS | All 12 products have one row for each of March 1–16. Exactly 192 rows, with zero missing, extra, or duplicate rows. |
| 3. PAPER sales March 1–7 | PASS | 20, 22, 20, 20, 22, 24, and 12 total 140. |
| 4. PAPER sales March 8–9 | PASS | 20 on March 8 and zero on March 9. |
| 5. PAPER unmet demand March 9 | PASS | 22 reams. |
| 6. Stock floor | PASS | Zero negative-stock products. All 12 products had zero stock by March 17. |
| 7. Rolling PAPER demand as of March 10 | PASS | December 10 through March 9 includes 1,630 historical units and 160 generated units, totaling 1,790. Daily demand is exactly 1,790 ÷ 90 and annual demand is 1,790 × 365 ÷ 90. They round to 19.89 and 7,259.44, matching the agent. The demand tool reproduced the totals on a copy of the live snapshot anchored to March 10. |
| 8. Actual sales at and after the deadline | PASS | Each of CHAIRS, CLIPS, ENVELOPES, FOLDERS, LABELS, MARKERS, NOTEBOOKS, PAPER, PENS, STAPLES, TAPE, and TONER recorded zero actual sales on both March 15 and March 16. March 16 still recorded 70 units of unmet demand across 12 SKUs, confirming the simulation processed sales after March 15. March 15 recorded 54 unmet units across 10 SKUs. |
| 9. Historical seed | PASS | All 2,160 pre-March 1 rows matched the original seed, including the workshop annotation. No missing, changed, or extra rows. |

The agent incorrectly added the seven PAPER values to 120. This was an arithmetic error in the response. In a separate response it listed only PAPER and inferred that sales had stopped. The live snapshot exposes sales only for the active scenario SKUs, and disruption exposes PAPER alone. That is the existing tool scope, so the agent lacked all-product evidence. Its inference was incorrect. The database generated rows for all products after the deadline, and unmet demand shows that zero actual sales resulted from stockouts. The checks found no database or demand-calculation defect in these cases.

### Finalization

The complete `python -m pytest -q` suite passed on disposable PostgreSQL 18.7 with 29 tests and 16 subtests passing, with no skips. The notebook was regenerated and passed `python scripts/build_colab.py --check`. All 18 code cells had empty outputs and null execution counts. The Task 1 Gradio regression tests passed, and a local browser smoke test with a fake backend confirmed tool progress, automatic conversation restoration on refresh, and clock display updates. Review and a credential-pattern scan found no exposed secrets in the changed files. Finalization ran without connecting to live Supabase.
