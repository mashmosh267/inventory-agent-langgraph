"""Exercise generated cells without repository modules or OpenAI calls."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "inventory_agent_colab.ipynb"
RUNNER = Path(__file__).with_name("colab_inline_runner.py")
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


def run_inline(*args):
    env = os.environ.copy()
    env["LANGSMITH_TRACING"] = "false"
    dependency_dirs = [
        value for value in sys.path
        if value and Path(value).is_dir() and not Path(value).resolve().is_relative_to(ROOT)
    ]
    env["INVENTORY_TEST_THIRD_PARTY_PATHS"] = json.dumps(dependency_dirs)
    with tempfile.TemporaryDirectory() as temporary:
        shutil.copyfile(NOTEBOOK, Path(temporary) / "notebook.ipynb")
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", RUNNER.read_text(encoding="utf-8"), *args],
            cwd=temporary, env=env, text=True, capture_output=True, timeout=45,
        )


class ColabTests(unittest.TestCase):
    def test_generated_notebook_matches_sources_and_has_cleared_outputs(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "build_colab.py"), "--check"],
            cwd=ROOT, text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_inline_scripted_graph_without_project_imports(self):
        result = run_inline("scripted")
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(TEST_DATABASE_URL, "Explicit empty TEST_DATABASE_URL is required")
    def test_reconnect_with_preapplied_migration_and_restore_same_thread(self):
        import psycopg
        try:
            conn = psycopg.connect(TEST_DATABASE_URL, connect_timeout=5)
        except Exception:
            self.fail("Could not connect to the explicit TEST_DATABASE_URL.")

        with conn:
            occupied = conn.execute("""
                select exists (select 1 from pg_namespace
                    where nspname not in ('public','information_schema') and nspname !~ '^pg_')
                  or exists (select 1 from pg_class where relnamespace='public'::regnamespace)
                  or exists (select 1 from pg_proc where pronamespace='public'::regnamespace)
                  or exists (select 1 from pg_type where typnamespace='public'::regnamespace)
                  or exists (select 1 from pg_event_trigger)
            """).fetchone()[0]
            if occupied:
                self.fail("TEST_DATABASE_URL must point to an empty disposable database.")
            migration = ROOT / "supabase" / "migrations" / "20261130065304_inventory_checkpoints.sql"
            conn.execute(migration.read_text(encoding="utf-8"))
            conn.commit()

            try:
                thread_id = f"checkpoint-test:{uuid4()}"
                for phase in ("write", "read"):
                    result = run_inline(phase, thread_id)
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertGreater(conn.execute(
                    "SELECT count(*) FROM inventory_checkpoints.checkpoints WHERE thread_id=%s", (thread_id,)
                ).fetchone()[0], 1)
                conn.execute("DELETE FROM inventory_checkpoints.checkpoint_migrations WHERE v=9")
                conn.commit()
                result = run_inline("mismatch")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(conn.execute(
                    "SELECT max(v) FROM inventory_checkpoints.checkpoint_migrations"
                ).fetchone()[0], 8)
            finally:
                conn.rollback()
                conn.execute("DROP SCHEMA inventory_checkpoints CASCADE")
                conn.commit()

