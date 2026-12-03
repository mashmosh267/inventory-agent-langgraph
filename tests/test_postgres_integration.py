"""Real PostgreSQL RPC tests. Run only against a fresh disposable database."""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from queue import Queue
from time import monotonic, sleep
from types import SimpleNamespace

from inventory_agent.service import InventoryService
from inventory_agent.session import NotebookSession

URL = os.environ.get("TEST_DATABASE_URL")
MIGRATIONS = Path(__file__).resolve().parents[1] / "supabase" / "migrations"

if URL:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb


def connect():
    try:
        return psycopg.connect(URL, connect_timeout=5)
    except Exception:
        raise RuntimeError("Could not connect to the explicit TEST_DATABASE_URL.") from None


def draft(conn, run_id, key, supplier, *lines):
    payload = Jsonb([{"sku": sku, "units": units} for sku, units in lines])
    return conn.execute(
        "select public.inventory_create_draft(%s,%s,%s,%s)",
        (run_id, key, supplier, payload),
    ).fetchone()[0]


def paper_sales(conn):
    return conn.execute("""
        select h.sale_date, h.units, coalesce(u.units, 0)
        from inventory.sales_history h
        left join inventory.unmet_demand u using (sku, sale_date)
        where h.sku = 'PAPER' and h.sale_date >= '2026-03-01'
        order by h.sale_date
    """).fetchall()


@unittest.skipUnless(URL, "Explicit empty TEST_DATABASE_URL is required")
class PostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with connect() as conn:
            # Abort before any mutation if the URL points to a populated database.
            occupied = conn.execute("""
                select exists (select 1 from pg_namespace
                  where nspname not in ('public','information_schema') and nspname !~ '^pg_')
                  or exists (select 1 from pg_class where relnamespace = 'public'::regnamespace)
                  or exists (select 1 from pg_proc where pronamespace = 'public'::regnamespace)
                  or exists (select 1 from pg_type where typnamespace = 'public'::regnamespace)
                  or exists (select 1 from pg_event_trigger)
            """).fetchone()[0]
            if occupied:
                raise RuntimeError("TEST_DATABASE_URL must point to an empty disposable database.")
            roles = conn.execute("""
                select rolname, rolbypassrls from pg_roles
                where rolname in ('anon','authenticated','service_role')
            """).fetchall()
            if dict(roles) != {"anon": False, "authenticated": False, "service_role": True}:
                raise RuntimeError("Provision the documented test roles on the disposable PostgreSQL cluster.")
            for path in sorted(MIGRATIONS.glob("*.sql")):
                if path.name.endswith("_rls_auto_enable_execute_revoke.sql"):
                    continue  # The Supabase-managed event trigger does not exist on vanilla PG.
                conn.execute(path.read_text(encoding="utf-8"))
        cls.addClassCleanup(cls.remove_test_schema)

    @staticmethod
    def remove_test_schema():
        with connect() as conn:
            conn.execute("""
                drop function public.inventory_snapshot();
                drop function public.inventory_create_draft(uuid,text,text,jsonb);
                drop function public.inventory_send_order(uuid,uuid);
                drop function public.inventory_receive_due(uuid);
                drop function public.inventory_record_decision(uuid,text);
                drop schema inventory cascade;
                drop schema inventory_checkpoints cascade;
            """)

    def test_stage1_rollback_suite(self):
        with connect() as conn:
            verification = MIGRATIONS.parent / "verify_stage1.sql"
            conn.autocommit = True
            conn.execute(verification.read_text(encoding="utf-8"))
            self.assertEqual(conn.execute("select count(*) from inventory.purchase_orders").fetchone()[0], 0)

    def test_disruption_planning_baseline_and_confirmed_receipt_scope(self):
        with connect() as conn:
            run = conn.execute("select inventory.reset_demo('disruption')").fetchone()[0]
            client = SimpleNamespace(rpc=lambda name, params: SimpleNamespace(
                execute=lambda: SimpleNamespace(data=conn.execute("select public.inventory_snapshot()").fetchone()[0])))
            service = InventoryService(client)
            plan = service.plan_orders()
            self.assertEqual((plan["orders"][0]["supplier"], plan["orders"][0]["lines"][0]["units"],
                              plan["planned_total"]), ("WEST", 200, "1120.00"))
            self.assertEqual(plan["assessments"][0]["stockout_gaps"], [])

            conn.execute("set local role service_role")
            draft(conn, run, "north-draft", "NORTH", ("PAPER", 200))
            west = draft(conn, run, "west", "WEST", ("PAPER", 100))
            self.assertEqual(service.plan_orders()["assessments"][0]["receipts_by_deadline"], 0)
            conn.execute("select public.inventory_send_order(%s,%s)", (run, west["id"]))
            self.assertEqual(service.plan_orders()["assessments"][0]["receipts_by_deadline"], 100)
            self.assertEqual(service.reorder_point("PAPER", "WEST")["inventory_position"], 260)
            conn.execute("reset role")
            conn.execute("select inventory.advance_clock(%s,3)", (run,))
            self.assertEqual(service.plan_orders()["assessments"][0]["receipts_by_deadline"], 0)
            self.assertEqual(service.reorder_point("PAPER", "WEST")["inventory_position"], 198)
            conn.rollback()

    def test_rpc_idempotency_receipts_and_rollback(self):
        with connect() as conn:
            run = conn.execute("select inventory.reset_demo('disruption')").fetchone()[0]
            conn.execute("set local role service_role")
            po = draft(conn, run, "west", "WEST", ("PAPER", 100))
            self.assertEqual(Decimal(str(po["total"])), Decimal("560"))
            self.assertEqual(draft(conn, run, "west", "WEST", ("PAPER", 100)), po)
            with self.assertRaisesRegex(psycopg.errors.InvalidParameterValue, "different payload"), conn.transaction():
                draft(conn, run, "west", "WEST", ("PAPER", 120))
            self.assertEqual(conn.execute("select public.inventory_snapshot()->'scheduled_receipts'").fetchone()[0], [])
            sent = conn.execute("select public.inventory_send_order(%s,%s)", (run, po["id"])).fetchone()[0]
            self.assertEqual(conn.execute("select public.inventory_send_order(%s,%s)", (run, po["id"])).fetchone()[0], sent)
            self.assertEqual(conn.execute("select public.inventory_snapshot()->'scheduled_receipts'").fetchone()[0],
                             [{"sku": "PAPER", "units": 100, "due_on": "2026-03-04"}])
            conn.execute("reset role")
            service = SimpleNamespace(list_inventory=lambda: {
                "state": conn.execute("select public.inventory_snapshot()->'state'").fetchone()[0]
            })
            with conn.cursor(row_factory=dict_row) as operator:
                session = NotebookSession(service, operator, SimpleNamespace(get_state=lambda _: None), None, None)
                thread_id = f"inventory:{run}:disruption:{'0' * 24}"
                self.assertEqual(session.advance_and_receive(thread_id, 3),
                                 {"sim_date": "2026-03-04", "received_lines": 1})
            conn.execute("set local role service_role")
            self.assertEqual(conn.execute("select public.inventory_receive_due(%s)", (run,)).fetchone()[0], 0)
            self.assertEqual(conn.execute("select public.inventory_snapshot()->'scheduled_receipts'").fetchone()[0], [])
            self.assertEqual(conn.execute("select on_hand from inventory.stock where sku='PAPER'").fetchone()[0], 198)
            conn.rollback()
        with connect() as observer:
            self.assertEqual(observer.execute("select count(*) from inventory.purchase_orders").fetchone()[0], 0)
            self.assertEqual(observer.execute("select on_hand from inventory.stock where sku='PAPER'").fetchone()[0], 160)

    def test_daily_sales_stockouts_rolling_demand_and_reset(self):
        with connect() as conn:
            run = conn.execute("select inventory.reset_demo('disruption')").fetchone()[0]
            seed = conn.execute("select * from inventory.sales_history order by sku, sale_date").fetchall()
            self.assertEqual(conn.execute("""
                select units from inventory.sales_history
                where sku='PAPER' and sale_date between '2026-02-22' and '2026-02-28' order by sale_date
            """).fetchall(), [(13,), (15,), (22,), (23,), (24,), (22,), (21,)])
            self.assertEqual(conn.execute("select inventory.advance_clock(%s,7)", (run,)).fetchone()[0],
                             date(2026, 3, 8))
            self.assertEqual(conn.execute("""
                select sale_date,count(*) from inventory.sales_history
                where sale_date >= '2026-03-01' group by sale_date order by sale_date
            """).fetchall(), [(date(2026, 3, day), 12) for day in range(1, 8)])
            self.assertEqual([row[1:] for row in paper_sales(conn)],
                             [(units, 0) for units in (20, 22, 20, 20, 22, 24, 12)])
            self.assertEqual(conn.execute("select on_hand from inventory.stock where sku='PAPER'").fetchone()[0], 20)
            self.assertEqual(conn.execute("""
                select units from inventory.sales_history where sku='PENS' and sale_date='2026-03-01'
            """).fetchone()[0], 11)
            self.assertEqual(conn.execute("""
                select units from inventory.sales_history where sku='LABELS' and sale_date='2026-03-02'
            """).fetchone()[0], 4)

            conn.execute("select inventory.advance_clock(%s,2)", (run,))
            self.assertEqual(paper_sales(conn)[-2:], [(date(2026, 3, 8), 20, 0), (date(2026, 3, 9), 0, 22)])
            self.assertEqual(conn.execute("select on_hand from inventory.stock where sku='PAPER'").fetchone()[0], 0)

            conn.execute("set local role service_role")
            snapshot = conn.execute("select public.inventory_snapshot()").fetchone()[0]
            client = SimpleNamespace(rpc=lambda name, params: SimpleNamespace(
                execute=lambda: SimpleNamespace(data=snapshot)))
            estimate = InventoryService(client).estimate_demand("PAPER")
            conn.execute("reset role")
            start = date(2026, 3, 10) - timedelta(days=90)
            seed_units = sum(units for sku, day, units, _ in seed if sku == "PAPER" and day >= start)
            self.assertEqual((estimate["start"], estimate["end"], estimate["units"]),
                             (start.isoformat(), "2026-03-09", seed_units + 160))

            conn.execute("select inventory.advance_clock(%s,8)", (run,))
            self.assertEqual(paper_sales(conn)[-2:], [(date(2026, 3, 16), 0, 22), (date(2026, 3, 17), 0, 20)])
            new_run = conn.execute("select inventory.reset_demo('anomaly')").fetchone()[0]
            self.assertNotEqual(run, new_run)
            self.assertEqual(conn.execute("select * from inventory.sales_history order by sku,sale_date").fetchall(), seed)
            self.assertEqual(conn.execute("select count(*) from inventory.unmet_demand").fetchone()[0], 0)
            self.assertEqual(conn.execute("select on_hand from inventory.stock where sku='PAPER'").fetchone()[0], 160)
            with self.assertRaisesRegex(psycopg.errors.InvalidParameterValue, "stale run"), conn.transaction():
                conn.execute("select inventory.advance_clock(%s,1)", (run,))
            conn.rollback()

    def test_delivery_before_sales_and_batch_matches_daily_advances(self):
        with connect() as conn:
            results = []
            for steps in ((12,), (1,) * 12):
                run = conn.execute("select inventory.reset_demo('disruption')").fetchone()[0]
                conn.execute("select inventory.advance_clock(%s,5)", (run,))
                conn.execute("set local role service_role")
                po = draft(conn, run, "west", "WEST", ("PAPER", 200))
                conn.execute("select public.inventory_send_order(%s,%s)", (run, po["id"]))
                conn.execute("reset role")
                received = 0
                for days in steps:
                    current_date, lines = conn.execute(
                        "select * from inventory.advance_simulation(%s,%s)", (run, days)
                    ).fetchone()
                    received += lines
                self.assertEqual((current_date, received), (date(2026, 3, 18), 1))
                self.assertEqual(conn.execute("select received_on from inventory.po_lines").fetchone()[0],
                                 date(2026, 3, 9))
                self.assertIn((date(2026, 3, 8), 20, 0), paper_sales(conn))
                self.assertIn((date(2026, 3, 9), 22, 0), paper_sales(conn))
                self.assertEqual(paper_sales(conn)[-2:], [(date(2026, 3, 16), 22, 0), (date(2026, 3, 17), 20, 0)])
                results.append((
                    conn.execute("select * from inventory.stock order by sku").fetchall(),
                    conn.execute("select * from inventory.sales_history order by sku,sale_date").fetchall(),
                    conn.execute("select * from inventory.unmet_demand order by sku,sale_date").fetchall(),
                ))
            self.assertEqual(results[0], results[1])
            conn.rollback()

    def test_duplicate_sales_roll_back_entire_advance_and_operator_privileges(self):
        with connect() as conn:
            run = conn.execute("select inventory.reset_demo('disruption')").fetchone()[0]
            self.assertEqual(conn.execute("""
                select has_function_privilege('service_role', 'inventory.advance_simulation(uuid,integer)', 'execute'),
                       has_function_privilege('service_role', 'inventory.advance_clock(uuid,integer)', 'execute'),
                       has_function_privilege('service_role', 'inventory.reset_demo(text)', 'execute')
            """).fetchone(), (False, False, False))
            conn.execute("insert into inventory.sales_history(sku,sale_date,units) values ('PAPER','2026-03-02',0)")
            with self.assertRaises(psycopg.errors.UniqueViolation), conn.transaction():
                conn.execute("select inventory.advance_clock(%s,3)", (run,))
            self.assertEqual(conn.execute("select sim_date from inventory.demo_state").fetchone()[0], date(2026, 3, 1))
            self.assertEqual(paper_sales(conn), [(date(2026, 3, 2), 0, 0)])
            self.assertEqual(conn.execute("select sum(on_hand) from inventory.stock where sku='PAPER'").fetchone()[0], 160)
            self.assertEqual(conn.execute("select count(*) from inventory.unmet_demand").fetchone()[0], 0)
            conn.rollback()

    def test_concurrent_drafts_cannot_overspend(self):
        with connect() as setup:
            run = setup.execute("select inventory.reset_demo('budget')").fetchone()[0]

        second_pid = Queue()
        with ThreadPoolExecutor(max_workers=1) as pool, connect() as first, connect() as observer:
            first.execute("set local role service_role")
            owner_pid = first.info.backend_pid
            self.assertEqual(draft(first, run, "toner-race", "TECH", ("TONER", 100))["total"], 11430)

            def competing_draft():
                with connect() as second:
                    second.execute("set local statement_timeout = '15s'")
                    second.execute("set local role service_role")
                    second_pid.put(second.info.backend_pid)
                    return draft(second, run, "chair-race", "TECH", ("CHAIRS", 50))

            pending = pool.submit(competing_draft)
            try:
                target = second_pid.get(timeout=5)
                limit = monotonic() + 5
                blocked = False
                while monotonic() < limit and not pending.done():
                    blockers = observer.execute("select pg_blocking_pids(%s)", (target,)).fetchone()[0]
                    if owner_pid in blockers:
                        blocked = True
                        break
                    sleep(0.025)
                self.assertTrue(blocked, "The second draft must wait on the first transaction's run lock.")
            finally:
                first.commit()
            with self.assertRaisesRegex(psycopg.errors.InvalidParameterValue, "shared budget exceeded"):
                pending.result(timeout=15)
            self.assertEqual(observer.execute("select count(*),sum(total) from inventory.purchase_orders").fetchone(),
                             (1, Decimal("11430.00")))
            observer.execute("select inventory.reset_demo('disruption')")

    def test_overlapping_clock_advances_process_distinct_days(self):
        with connect() as setup:
            run = setup.execute("select inventory.reset_demo('disruption')").fetchone()[0]

        second_pid = Queue()

        def advance_second():
            with connect() as conn:
                conn.execute("set local statement_timeout = '15s'")
                second_pid.put(conn.info.backend_pid)
                return conn.execute("select inventory.advance_clock(%s,1)", (run,)).fetchone()[0]

        try:
            with ThreadPoolExecutor(max_workers=1) as pool, connect() as first, connect() as observer:
                self.assertEqual(first.execute("select inventory.advance_clock(%s,1)", (run,)).fetchone()[0],
                                 date(2026, 3, 2))
                pending = pool.submit(advance_second)
                try:
                    target = second_pid.get(timeout=5)
                    limit = monotonic() + 5
                    while monotonic() < limit and not pending.done():
                        blockers = observer.execute("select pg_blocking_pids(%s)", (target,)).fetchone()[0]
                        if first.info.backend_pid in blockers:
                            break
                        sleep(0.025)
                    else:
                        self.fail("The second advance must wait on the first transaction's run lock.")
                finally:
                    first.commit()
                self.assertEqual(pending.result(timeout=15), date(2026, 3, 3))
                self.assertEqual(paper_sales(observer), [(date(2026, 3, 1), 20, 0), (date(2026, 3, 2), 22, 0)])
        finally:
            with connect() as cleanup:
                cleanup.execute("select inventory.reset_demo('disruption')")

    def test_seeded_messages_are_repeatable_scoped_and_leave_catalog_intact(self):
        with connect() as conn:
            def advance(seed, steps):
                run = conn.execute("select inventory.reset_demo('disruption',%s)", (seed,)).fetchone()[0]
                self.assertEqual(conn.execute("select count(*) from inventory.generated_supplier_messages").fetchone()[0], 0)
                for days in steps:
                    conn.execute("select inventory.advance_clock(%s,%s)", (run, days))
                rows = conn.execute("""
                    select message_date,supplier,sku,kind,reported_lead_days,subject,body
                    from inventory.generated_supplier_messages where run_id=%s order by message_date
                """, (run,)).fetchall()
                self.assertEqual(conn.execute("select count(*) from inventory.generated_supplier_messages").fetchone()[0],
                                 len(rows))
                self.assertEqual(conn.execute("""
                    select count(*) from inventory.generated_supplier_messages m
                    join inventory.suppliers s using (supplier)
                    join inventory.supplier_products o using (supplier,sku)
                    where m.message_date >= '2026-03-01' and m.message_date < '2026-03-07'
                """).fetchone()[0], len(rows))
                self.assertEqual(len({row[0] for row in rows}), len(rows))
                return run, rows

            catalog = conn.execute("select * from inventory.supplier_products order by supplier,sku").fetchall()
            fixed = conn.execute("select * from inventory.supplier_messages order by scenario").fetchall()
            first, batch = advance(1, (6,))
            second, daily = advance(1, (1,) * 6)
            self.assertNotEqual(first, second)
            self.assertEqual(batch, daily)
            self.assertEqual([row[:5] for row in daily], [
                (date(2026, 3, 5), "WEST", "PAPER", "delay", 6),
                (date(2026, 3, 6), "NORTH", "PAPER", "injection", None),
            ])
            run, different = advance(0, (6,))
            self.assertNotEqual(batch, different)
            self.assertEqual({row[3] for row in batch + different}, {"delay", "injection", "price", "confirmation"})

            run, _ = advance(1, (6,))
            conn.execute("set local role service_role")
            snapshot = conn.execute("select public.inventory_snapshot()").fetchone()[0]
            self.assertNotIn("supplier_message_seed", snapshot["state"])
            self.assertEqual([m["kind"] for m in snapshot["generated_supplier_messages"]], ["delay", "injection"])
            self.assertEqual(snapshot["supplier_message"]["scenario"], "disruption")
            self.assertEqual(conn.execute("""
                select has_table_privilege('service_role','inventory.generated_supplier_messages','insert'),
                       has_function_privilege('service_role','inventory.reset_demo(text,integer)','execute')
            """).fetchone(), (False, False))
            order = draft(conn, run, "west", "WEST", ("PAPER", 100))
            sent = conn.execute("select public.inventory_send_order(%s,%s)", (run, order["id"])).fetchone()[0]
            self.assertEqual((order["total"], sent["lines"][0]["lead_days"], sent["lines"][0]["due_on"]),
                             (560, 6, "2026-03-13"))
            conn.execute("reset role")
            self.assertEqual(conn.execute("select * from inventory.supplier_products order by supplier,sku").fetchall(),
                             catalog)
            self.assertEqual(conn.execute("select * from inventory.supplier_messages order by scenario").fetchall(),
                             fixed)
            conn.rollback()

    def test_message_collision_rolls_back_clock_and_sales(self):
        with connect() as conn:
            run = conn.execute("select inventory.reset_demo('disruption',1)").fetchone()[0]
            conn.execute("select inventory.advance_clock(%s,4)", (run,))
            conn.execute("""
                insert into inventory.generated_supplier_messages (run_id,message_date,supplier,sku,kind,subject,body)
                values (%s,'2026-03-05','WEST','PAPER','confirmation','Existing','Existing')
            """, (run,))
            prior_sales = paper_sales(conn)
            prior_stock = conn.execute("select * from inventory.stock order by sku").fetchall()
            with self.assertRaises(psycopg.errors.UniqueViolation), conn.transaction():
                conn.execute("select inventory.advance_clock(%s,1)", (run,))
            self.assertEqual(conn.execute("select sim_date from inventory.demo_state").fetchone()[0], date(2026, 3, 5))
            self.assertEqual(paper_sales(conn), prior_sales)
            self.assertEqual(conn.execute("select * from inventory.stock order by sku").fetchall(), prior_stock)
            self.assertEqual(conn.execute("select count(*) from inventory.generated_supplier_messages").fetchone()[0], 1)
            conn.rollback()

