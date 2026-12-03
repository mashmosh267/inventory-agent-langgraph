# Homework 6 combined scenario · Daily sales, supplier delay, and cancellation

Use a test Supabase project with the migrations through `20261203010000_inventory_cancel_purchase_orders.sql`. Set `SUPPLIER_MESSAGE_SEED = 5` in the Colab session-opening cell, open the session, and launch Gradio. Reset to **disruption**. The expected starting state is March 1, 160 PAPER reams, and a $20,000 budget.

1. In **replenish** mode send `Create and send one simulated purchase order for 100 PAPER reams from WEST. Use this exact basket, and report the verified order ID and due date.` Expect a WEST order for $560, due March 4, and a remaining budget of $19,440. Copy its order ID.
2. Advance the clock **two days** to March 3. Expect March 1 and 2 PAPER sales of 20 and 22, leaving 118 reams. No receipt is due yet.
3. In **analysis** mode send `Read supplier messages. Identify any delay that explicitly names my sent WEST order. Report the order ID, message date, original due date, and reported due date.` Expect an order-specific WEST notice dated March 2 reporting March 10 instead of March 4. The order's stored due date remains March 4.
4. In **replenish** mode send `Cancel purchase order <UUID> if a supplier delay report names this order.` Replace `<UUID>` with the exact order ID. Expect the Gradio order row to read **Cancelled**, with a March 3 cancellation date and a reason citing the report. The order line stays visible for audit, the decision log records the report and $560 release, and the remaining budget returns to $20,000.
5. Repeat the cancellation prompt to verify idempotency. It returns the same cancelled record, with no new cancellation decision or refund. Advance **one day** to March 4. March 3 sales deduct another 20 reams, leaving 98. The cancelled line is still unreceived and contributes no stock.

The automated scenario exercises the real migration and clock on disposable PostgreSQL and a scripted LangGraph cancellation against the actual RPC. It checks blocked analysis and unauthorized attempts, a successful conditional command, and repeated RPC idempotency.

## Recorded hosted Colab run

An order was first created in the previous March 7 disruption run `94a5fb49-49fa-4cf4-b69d-9158e36e6338`. Saved tool results verify that order `91aa6422-eb87-4cd8-867a-525c74b481a3` sent 100 PAPER from WEST for $560, due March 13. The operator corrected the setup by resetting to disruption with seed 5. This earlier order belongs to the reset run's checkpoint history.

The intended run was `3818fff8-e789-4fdb-a9b8-f26e7c72c3a8`. Its March 1 inventory call showed 160 PAPER on hand, no orders, and a $20,000 remaining budget. The agent listed inventory, compared supplier options, quoted the basket, drafted and sent order `3cd8cd0e-59e1-4f6a-a377-298b0e1c239d`, and logged the decision. The order was for 100 PAPER from WEST at $560, due March 4, leaving $19,440.

| Stage | Observed result |
| --- | --- |
| Advance to March 3 | PAPER sales of 20 and 22 left 118 on hand. The March 2 WEST notice named the exact sent order and reported March 10 instead of March 4. |
| Inspect the delay | The analysis correctly found the notice. It called 218 units “total available” and treated March 10 as the revised arrival. Physical stock was 118. Inventory position was 218, including 100 unreceived units. March 10 was the supplier's report, and the scheduled database date remained March 4. |
| Conditional cancellation attempt | The operator appended reporting and logging instructions to the otherwise correct command. The whole-message authorization check rejected all four tool attempts. The order stayed Sent. Use the exact standalone conditional command in the reproducible procedure above. |
| Direct cancellation and recovery | The standalone direct command was authorized. The first tool call lacked a fresh inventory read and was blocked. The agent then ran `list_inventory`, verified the Sent order, retried successfully, and called `log_decision`. The final answer included the earlier guard error alongside the confirmed success. |
| Audit and refund | The database records cancellation on March 3 and a reason citing the supplier's report of March 10 instead of March 4. It preserves the original $560 cost, 100-unit line, March 4 due date, and null receipt fields. There is one atomic cancellation decision plus one supplementary agent decision describing the same refund. The budget returned to $20,000. |
| Repeat command | The saved turn contains no tool calls. It did not exercise live RPC idempotency. The automated suite separately verifies a real repeated cancellation call retains the first record and releases no additional budget. |
| Premature receipt conclusion | The first post-cancellation read still returned March 3 and 118 on hand. The answer spoke as though March 4 had passed. It could only establish that the order was cancelled and unreceived as of March 3. |
| Advance to March 4 and refresh | The operator then saw Gradio report zero received lines. The next saved inventory read confirmed March 4, 98 PAPER, zero incoming units, Cancelled status, and $20,000 available. March 3 sales were 20, bringing March 1–3 PAPER sales to 62. The database contained 36 generated sales rows, one per SKU per processed date. |

The core combined assignment scenario passed in live Colab using the direct command. The standalone conditional command passed in scripted tests. The longer live conditional request was rejected by design. The smallest follow-up is to show the standalone syntax beside the cancellation control and render inventory and order-specific delay facts from verified tool fields, including the current simulated date. This would keep on-hand stock, inbound units, scheduled arrival, and the supplier's reported date distinct.
