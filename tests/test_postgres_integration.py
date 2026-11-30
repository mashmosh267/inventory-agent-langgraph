"""Real PostgreSQL RPC tests. Run only against a fresh disposable database."""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from queue import Queue
from time import monotonic, sleep

URL = os.environ.get("TEST_DATABASE_URL")
MIGRATIONS = Path(__file__).resolve().parents[1] / "supabase" / "migrations"

if URL:
    import psycopg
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
            conn.execute("select inventory.advance_clock(%s,3)", (run,))
            conn.execute("set local role service_role")
            self.assertEqual(conn.execute("select public.inventory_receive_due(%s)", (run,)).fetchone()[0], 1)
            self.assertEqual(conn.execute("select public.inventory_receive_due(%s)", (run,)).fetchone()[0], 0)
            self.assertEqual(conn.execute("select public.inventory_snapshot()->'scheduled_receipts'").fetchone()[0], [])
            conn.rollback()
        with connect() as observer:
            self.assertEqual(observer.execute("select count(*) from inventory.purchase_orders").fetchone()[0], 0)
            self.assertEqual(observer.execute("select on_hand from inventory.stock where sku='PAPER'").fetchone()[0], 160)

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

