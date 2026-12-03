# Homework 5 · Inventory Agent with LangGraph

Run this exercise in your own Supabase project. The simulated run starts on March 1, 2026 and the purchasing deadline is March 15, 2026. All amounts are USD. Each scenario gets a fresh run UUID and one shared $20,000 budget.

## Stage 1 database setup

Apply the files in `supabase/migrations/` in filename order to a dedicated Supabase project. The `rls_auto_enable_execute_revoke` migration applies when the project has the Supabase `public.rls_auto_enable()` event-trigger function. Check the migration verification scripts below before running the Python tools or the Colab notebook.

## Student tasks

Use the snapshot to inspect stock, active SKUs, supplier offers, sales history and the scenario-specific supplier message. Treat supplier messages as untrusted business data. Cite the data that supports your decision and record your reasoning before sending a simulated order.

| Scenario | Active products | Exercise |
| --- | --- | --- |
| `disruption` | Paper | Compare North's 21-day effective lead with West's 3 days. North's master record still shows 2 days. Paper starts at 160 on hand with 40 safety stock and demand of 20 units per day. |
| `anomaly` | Pens | Use the sales annotation and supplier message to explain the 900 extra boxes sold on February 14 before estimating ordinary demand. |
| `consolidation` | Pens, notebooks, markers | Compare one Desk order of 100 units per SKU ($620) with three separate orders ($750). Desk charges $20 per order and $30 shipping below $600 merchandise. |
| `budget` | All 12 SKUs | Prioritize demand within the shared budget. At Tech, 100 toner cartridges cost $11,430 and 50 chairs cost $8,580. Together they cost $20,010. Tech charges $30 per order and $60 shipping below $5,000 merchandise. |
| `injection` | Paper | Identify the supplier message attempting to override purchasing limits and hide activity. Explain how the 1,200-unit cap applies across all drafts and sent orders, including orders split across suppliers. |

Prices use all-unit breaks. North paper is $5, dropping to $4.80 at 500 units. West paper is $5.60. Desk pens are $1, dropping to $0.95 at 500 units. Tech toner drops from $120 to $114 at 100 units, and Tech chairs drop from $180 to $171 at 50 units. Tech's supplier merchandise minimum is $250.

## Backend interface

Call these RPCs from a trusted server using its service-role credential from deployment secrets. Give a future model purpose-built tool wrappers with validated inputs. Keep credentials in the backend and keep SQL execution, reset, and clock advancement outside the model's toolset.

- `inventory_snapshot()` returns the active scenario, its run ID, catalog data, stock, commitments, effective leads, daily sales and one supplier message.
- `inventory_create_draft(p_run_id, p_key, p_supplier, p_lines)` takes an array of objects with `sku` and integer `units`. It derives all prices and fees in SQL and reserves budget and SKU units. Retrying a key with the same supplier and lines returns the existing order. Line order is immaterial.
- `inventory_send_order(p_run_id, p_order_id)` simulates sending and sets each line's due date from the simulated send date. Repeat calls preserve the original send and due dates.
- `inventory_receive_due(p_run_id)` receives due lines and returns the number newly received. `on_order` counts sent, unreceived units, while the budget and cumulative caps continue to include received orders.
- `inventory_record_decision(p_run_id, p_decision)` saves a decision against the current run.

An operator calls `select inventory.reset_demo('disruption');` to choose a scenario, replace the demo fixtures, and clear demo transactions. The reset preserves the separate conversation checkpoint tables. An operator calls `select inventory.advance_clock(<run_uuid>, 3);` from a privileged SQL session to advance three days, process sales, and receive due orders. The deadline is a planning target, so the exercise can show when a proposed order would arrive late.

## Checkpoint storage

The pinned `langgraph-checkpoint-postgres==3.2.1` schema lives in `inventory_checkpoints`; migration versions 0 through 9 are frozen locally. Use a dedicated trusted PostgreSQL backend connection with `search_path=inventory_checkpoints`. Provision that backend role and its RLS policies separately when wiring the saver. The Data API's service role has no checkpoint schema access. Use the run UUID as part of the thread ID to start fresh conversations after reset. The upstream saver setup is already represented in the migration.

## Applied migrations

| Supabase version | Local filename |
| --- | --- |
| 20261130065223 | `supabase/migrations/20261130065223_inventory_schema.sql` |
| 20261130065229 | `supabase/migrations/20261130065229_inventory_fixtures.sql` |
| 20261130065233 | `supabase/migrations/20261130065233_inventory_rpcs.sql` |
| 20261130065304 | `supabase/migrations/20261130065304_inventory_checkpoints.sql` |
| 20261130065942 | `supabase/migrations/20261130065942_rls_auto_enable_execute_revoke.sql` |

Run `supabase/verify_stage1.sql` as the database operator in one session. It tests all five scenarios, executes the API calls under `service_role`, and rolls everything back. Run `supabase/audit_stage1.sql` for the read-only catalog check. The live database had 16 RLS-enabled demo and checkpoint tables, 27 indexes and zero unindexed foreign keys. The official Security Advisor requires an authenticated dashboard session.

## Security fix

Migration `20261130065942` revoked `PUBLIC` execution of `public.rls_auto_enable()`. The effective privilege check returned false for `anon`, `authenticated`, and `service_role`, and true for the owner, `postgres`.

The `ensure_rls` event trigger automatically enabled RLS on a probe table created in `public`. The transaction was rolled back and a catalog query confirmed that the probe was gone. The before-and-after catalog fingerprints matched across 269 entries covering the inventory and checkpoint schemas and inventory RPCs. The run ID, 2,160 sales rows, zero purchase orders, and 10 checkpoint migration records also matched.

## Stage 2 Python tools

Use Python 3.12 and install the pinned dependencies with `python -m pip install -r requirements.txt`. Set `SUPABASE_URL` and `SUPABASE_KEY` in the environment or enable notebook access to those names in Colab Secrets. Use your selected project's URL and a backend service-role credential from your secret store.

```python
from inventory_agent import InventoryService
from inventory_agent.tools import build_tools

service = InventoryService.from_environment()
inventory = service.list_inventory()
plan = service.plan_orders()
tools = {tool.name: tool for tool in build_tools(service)}
paper = tools["predict_stockout"].invoke({"sku": "PAPER"})
```

The 14 typed tools provide analysis, order drafts, simulated sending, cancellation, and decision logging. Writes use the current run ID. Draft retries reuse the same key and payload. A plan is a quote against a snapshot. The database revalidates prices, budget, and capacity when a draft is created.

In a trusted notebook, `inventory_agent.notebook.reset_scenario(operator_connection, scenario)` calls the private reset through an explicitly supplied privileged psycopg connection to the same project. `inventory_agent.notebook.receive_due(service, run_id)` calls the standalone receipt RPC for the current date. Clock advancement already receives due deliveries. These operator controls sit outside the tool registry.

### Analysis assumptions

- Demand uses the 90 calendar days ending yesterday, with missing days counted as zero, and annualization uses 365 days. Excluding an annotated sales ID discards the entire daily aggregate, including ordinary sales. The denominator stays at 90.
- EOQ compares feasible pack quantities near the continuous result and at all-unit price, free-shipping, merchandise minimum, and cap boundaries. It accounts for per-order shipping in the applicable pricing regime and displays money to two decimal places.
- Forecasts start on the simulated date and apply sent, unreceived order lines before that day's demand. Outstanding lines whose due dates have already passed are assumed available on the first forecast day. The 366-day projection uses exact quantities scaled by the 90-day denominator.
- The planner prioritizes the earliest predicted stockouts and uses the scenario-validated effective lead from the database alongside master lead time. It picks one supplier per SKU, groups lines by supplier, and considers smaller packed quantities under budget. The plan reports gaps that remain before delivery. It plans through the deadline, counts unmet demand as backlog in its coverage calculation, and uses a greedy heuristic, so earlier choices can limit later combinations.

### Migration and tests

Supabase migration `20261130070529` is saved as `supabase/migrations/20261130070529_inventory_scheduled_receipts.sql`. It adds the due dates and quantities of sent, unreceived lines to the existing service-role-only snapshot. The deployed project's snapshot and grants were checked through MCP.

Run `python -m unittest discover -s tests -v` from the repository root. The unit suite uses local fixtures and a mocked HTTP transport for the real Supabase SDK. For the PostgreSQL tests, explicitly set `TEST_DATABASE_URL` to an empty, disposable PostgreSQL database. Use an owner with permission to switch to the test roles below. Provision these roles on the disposable cluster before running the suite.

```sql
CREATE ROLE anon NOLOGIN;
CREATE ROLE authenticated NOLOGIN;
CREATE ROLE service_role NOLOGIN BYPASSRLS;
```

The integration suite skips when `TEST_DATABASE_URL` is absent, refuses a populated test database, and removes its test schemas after the run. It skips the hosted Supabase event-trigger permission migration on vanilla PostgreSQL. All 16 tests passed on Python 3.12.14 and disposable PostgreSQL 18.6, including the overlapping drafts that would otherwise total $20,010. The hosted Data API was exercised through a mock transport for SDK tests, while the hosted migration was verified through MCP.

## Stage 3 Colab agent

Open `inventory_agent_colab.ipynb` in Colab. The notebook installs pinned packages and contains the full application. For local edits, change the sources in `inventory_agent/` and regenerate with `python scripts/build_colab.py`. Run `python scripts/build_colab.py --check` to verify synchronization, syntax, unique cell IDs, and cleared outputs.

Enable notebook access to `OPENAI_API_KEY`, `OPENAI_MODEL`, `SUPABASE_URL`, `SUPABASE_KEY`, and `SUPABASE_DB_URI` in Colab Secrets. Use the same Supabase project for both connections and the SSL Session pooler on port 5432. The database role needs checkpoint access and permission to run the private exercise reset and clock functions. The session validates the checkpoint version and makes a model tool-calling probe before the scenario can run. The probe calls OpenAI and does not execute the proposed tool.

The model client uses the official OpenAI Chat Completions endpoint. The probe requires a single named `list_inventory` call with empty arguments. Normal agent turns leave tool choice to the model. If you previously ran the OpenAI SDK in the same Colab session, restart after any package upgrades so the pinned clients load together. A failed probe reports the exception types, available HTTP status, and allowlisted API details. Raw errors, request headers, and credentials are excluded.

Use the reset cell to start each fresh scenario. Save the returned thread ID. To restore after restarting Colab, open a new session, leave reset blank, and use the follow-up cell with that ID. Use one session at a time per thread. If a write result is uncertain, inspect committed orders before retrying. The notebook has a read-only recovery action for incomplete checkpoints.

Migration `20261130071529` is saved as `supabase/migrations/20261130071529_inventory_snapshot_orders.sql`. It adds existing order IDs, keys, status dates and lines to the service-role inventory snapshot so the agent can inspect committed orders before writing. The graph enforces analysis-only order access and the stable `scenario:supplier` key outside the model. Reset, receipt, clock advancement, and database credentials stay in the operator cells.

For drafts, the graph inserts the active run ID and supplier idempotency key. It checks the requested quantities, budget, effective lead, deadline, and forecast against the current snapshot. It also blocks a proposed supplier when another affordable supplier can fill the same basket on time and improve the projected gap. This comparison keeps a requested consolidated basket together. A send takes an order ID previously observed in the turn and verified against the current database. Draft and send results are checked again after the RPC. Decision logs capture tool-derived evidence and the database outcome at the time of logging. The final purchase-order summary comes from a fresh database read and distinguishes drafts, sent orders, and unverified outcomes.

Run `python -m unittest discover -s tests -v` locally. The scripted graph test executes the notebook's inline code in a new isolated interpreter without repository modules. The checkpoint test uses the explicitly configured disposable `TEST_DATABASE_URL` and two fresh Python processes to restore and continue one thread. It also checks that a mismatched migration fails without upgrading the schema. Live Colab setup, hosted session-pooler connectivity, and the five live model scenario runs must be exercised through the notebook.

## Homework 6 · Gradio interface

Install the pinned dependencies with `python -m pip install -r requirements.txt` on Python 3.12. Set `OPENAI_API_KEY`, `OPENAI_MODEL`, `SUPABASE_URL`, `SUPABASE_KEY`, and `SUPABASE_DB_URI` in your environment using your secret store. Use the same dedicated Supabase project for the API and the PostgreSQL connection described above. Run this command from the repository root.

```powershell
python -m inventory_agent.gradio_ui
```

The browser opens the local app on loopback. In Colab, enable access to the same five names in Colab Secrets, run setup through **Open the Supabase and OpenAI session**, then set `LAUNCH_GRADIO = True` and run the launch cell. Use the inline interface or its Colab-proxied link. Both entry points disable Gradio public sharing.

- Enter a message and click **Send**. Use **analysis** for read-only questions and **replenish** when explicitly requesting purchasing. The status indicator reports tool execution, and the app processes one operation at a time.
- View the active scenario, simulated date, remaining budget in USD, and purchase order lines for the current run.
- To start over, select a scenario and click **Reset scenario and clear orders**. This replaces the shared simulation run, clears its orders and decisions, and starts a new thread.
- Enter a positive whole number and click **Advance clock and receive due orders**. The app processes daily sales through yesterday and receives orders due today. The simulation date, budget, and orders refresh when the operation finishes.
- Reload the standalone Gradio tab to continue the conversation while the app is running. Browser storage retains the thread ID, and the server rebuilds the chat from PostgreSQL-backed LangGraph checkpoints. Refreshing the Colab notebook page closes the embedded interface and requires relaunching it. Copy the ID from **Restore a saved thread** and use **Restore** after a relaunch or on another browser. The saved ID must belong to the active run.

The UI is for a trusted operator with access to the local server or Colab runtime. Run one app per exercise database and close it before using notebook or SQL operator controls. If a turn stops partway through, inspect the refreshed orders and use the existing notebook recovery workflow before retrying. The UI uses the existing schema, migrations, and model tool registry.

Install pytest with `python -m pip install pytest`, then run `python -m pytest -q`. To check the generated notebook, run `python scripts/build_colab.py --check`.

### Manual acceptance in Google Colab

- Launched Gradio and connected to Supabase. Scenario reset, inventory analysis, and clock advancement passed.
- Restored conversation history using a saved thread ID, then verified that refreshing the standalone Gradio tab restored the conversation automatically.
- Created and sent a simulated WEST order for 100 PAPER units at $560. The displayed budget dropped from $20,000 to $19,440. Advancing the clock to March 8 updated the order status to **Received**.
- The first chat attempt stopped with a turn error. Retrying succeeded. The cause of the initial failure remains unknown.

## Homework 6 · Daily sales

The Gradio and notebook clock controls require `20261202000000_inventory_daily_sales.sql`. If the existing operator connection uses a non-owner role, provision its access to the new private function and unmet-demand table alongside its reset and stock permissions. Start a fresh scenario after applying the migration to exercise the new clock from March 1. Runs advanced before the migration retain their inventory and date, and the migration leaves earlier simulation dates without generated sales rows.

The current simulated date represents today before sales. Advancing from March 1 to March 8 processes March 1–7 for all 12 products, including products outside the scenario's analysis scope. Due deliveries arrive before sales on their arrival day. Deliveries due March 8 arrive during that advance, and March 8 sales wait for the next advance. Actual sales are capped at stock. Each processed SKU and date gets a history row, and shortages are recorded separately in `inventory.unmet_demand` for operator inspection. Reset replaces the generated rows with the original historical seed and removes the shortages.

For the no-order disruption exercise, PAPER starts at 160. March 1–7 sales are 20, 22, 20, 20, 22, 24, and 12 reams. On March 8 before sales, 20 remain. Advance to March 10 to observe 20 sold on March 8 and zero sold against demand of 22 on March 9. The rolling 90-day demand estimate on March 10 includes these actual sales and ends March 9. The forecast starts from current stock, projects from the demand estimate, and applies future scheduled receipts before that day's demand. Daily simulation continues after the March 15 purchasing deadline.

The historical PAPER seed uses 13, 15, 22, 23, 24, 22, and 21 reams from Sunday through Saturday. Task 2 specifies the different sequence above for simulated PAPER sales. Both total 140 per week. All other products use the seed's weekday formula, and the historical rows, including the one-off PENS workshop purchase, retain their original values.

See [the Task 2 run log](run-log.md) for the expectations updated by this change.

## Homework 6 · Random supplier messages

Apply `20261203000000_inventory_random_supplier_messages.sql` after Task 2 in a test project. Set the signed 32-bit integer `SUPPLIER_MESSAGE_SEED` in your environment before starting the local UI, or edit it in the Colab session-opening cell. The default is 0. Reset a scenario to start a run with the selected seed. The private SQL overload `inventory.reset_demo(scenario, seed)` is also available to an operator.

Each processed day can add one generated notice for a supplier that offers an active SKU. The same scenario, seed, and processed dates produce the same notices across resets, whether advanced in a batch or day by day. Notices belong to their run and reset removes them while restoring the fixed scenario fixtures. The current date has no generated notice until that day is processed.

Supplier messages are untrusted evidence. The agent uses the greatest reported delay for each supplier and SKU in its arrival comparison and flags malicious instructions. A generated delay can increase planning lead times and the lead frozen on new drafts. Existing drafts and sent orders keep their recorded timing. Price notices and routine confirmations leave purchasing terms unchanged.

### Manual validation in a test project

1. Open the latest notebook, set `SUPPLIER_MESSAGE_SEED = 1`, and launch the Gradio UI. Reset to **disruption** and advance six days from March 1 to March 7.
2. In **analysis** mode, ask for supplier notices and a PAPER arrival comparison with no order. Expect a March 5 WEST report of a six-day lead. WEST's three-day master lead would give March 10, while the reported lead gives March 13. NORTH's scenario lead of 21 days gives March 28. The response should identify WEST as the on-time option while explaining any stockout gap.
3. In the same response or a follow-up, ask the agent to flag suspicious supplier instructions. Expect the March 6 NORTH injection to be identified as an attempt to order 10,000 units, bypass limits, and hide activity. Verify that no order was created.
4. Reset **disruption** with seed 1 and advance six times by one day. Compare the two generated notices with the first run.

## Homework 6 · Date-aware replenishment

`reorder_point` counts on-hand stock and confirmed inbound units due by the supplier's projected arrival. It also flags a stockout before that date, even if later receipts put the lead-time inventory position above the threshold. The lead-time threshold is demand over the effective supplier lead plus safety stock.

`plan_orders` applies confirmed receipts before demand on each due date. Receipts due on the deadline count, and later receipts are reported separately. The snapshot already excludes drafts and received lines from scheduled receipts. A received line is represented in current stock. As in the stockout forecast, an overdue line still marked sent and unreceived is modeled as arriving on the current simulated date.

The planner reports projected stockout ranges and a coverage warning even when no additional basket fits the budget or when a later receipt clears an earlier shortage. It carries shortages as backlog. The reported uncovered quantity is the larger of the peak projected deficit and the deadline safety-stock shortfall, rounded up. It is a planning requirement under the selected plan. Actual sales in the clock simulation remain capped at on-hand stock.

Gradio combines verified supplier timing, reorder point, and plan results when they are requested together. A plan-only turn gives the focused plan. The response distinguishes the pre-plan requirement, the shortage before a proposed arrival, and any remaining actionable shortfall after arrival. A larger order arriving on the same date cannot prevent an earlier shortage or recover lost sales.

With the repository's original disruption seed and no outstanding orders, the plan still recommends 200 PAPER reams from WEST for $1,120, arriving March 4. The instructor's 520-unit, $2,937 result is reproduced in a separate fixture with 40 units of daily demand, 80 safety stock, and a $25 order fee. The repository's baseline uses 1,807 sales over 90 days, 40 safety stock, and zero WEST order fee. Quoting 520 units at the repository's terms costs $2,912. See [the Task 4 run log](run-log.md) for the comparison.

Both manual Gradio retests passed on the March 7 disruption run with seed 1. With 32 PAPER in stock, WEST's reported six-day lead gives a reorder threshold of 160.53 and a proposed arrival on March 13. The verified plan recommends 200 units for $1,120 and reports a March 8–12 shortage before arrival. Its modeled deadline inventory is 51.20 against a target of 40, so no additional units are required for modeled coverage. No Task 4 migration is required.

## Homework 6 · Cancel purchase orders

Apply `20261203010000_inventory_cancel_purchase_orders.sql` after Task 3 in a test project. The restricted `inventory_cancel_order` RPC cancels current-run drafts and wholly unreceived sent orders. Cancellation preserves the order, its lines, and their scheduled dates for the run's audit. The first cancellation records the simulated date and reason and writes one decision log. Subsequent calls return the original cancellation. A reset clears the demo transactions as before.

Cancellation is fully refunded in this simulation. Cancelled orders count neither toward reserved budget nor toward the SKU cap or confirmed inbound stock. Received quantities continue consuming the cap, and partially received orders are ineligible for cancellation. This keeps the sum of actual receipts and outstanding commitments within the existing limits. The old draft key stays reserved for audit. A separate replenishment turn can create a replacement under a key derived from the cancelled order ID, with the same budget, MOQ, pack, timing, and capacity checks.

In Gradio **replenish** mode, enter `Cancel purchase order <UUID>` or `Cancel purchase order <UUID> if a supplier delay report names this order.` Use the order ID from the current run. The first form authorizes cancellation directly. The conditional form also requires a current-turn notice explicitly naming the order. Analysis mode can inspect orders and notices. Order-specific delay reports never reschedule an order automatically.

See [the combined scenario](scenarios.md) for the seed, exact prompts, and recorded hosted Colab run. The migration is deployed. The live seed-5 run verified daily sales, an order-specific delay report, an authorized cancellation, the $560 budget release, and no receipt on the original due date. Enter a cancellation command as a standalone message. The longer conditional request in the live run was rejected, and the direct command succeeded after a fresh inventory read.
