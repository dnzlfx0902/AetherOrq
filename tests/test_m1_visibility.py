#!/usr/bin/env python3
"""M1 operator-visibility tests: `logs`, `runs`, and `--json` for status/runs.

Reuses the M0 harness, which leaves tests/test_engine.py untouched.
Run: python3 -m unittest discover -s tests -v
"""
import json
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_engine import AETHER, FlowTestCase, py  # noqa: E402


class OperatorVisibilityTests(FlowTestCase):
    def logs(self, task, *extra):
        return self.cli("logs", "--db", str(self.db), "--task", task, *extra)

    def runs(self, *extra):
        return self.cli("runs", "--db", str(self.db), *extra)

    def test_logs_tails_the_last_stored_attempt(self):
        first = self.write_flow([{"id": "job", "argv": py("print('attempt-one')")}])
        self.assertEqual(self.run_flow(first).returncode, 0)
        second = self.write_flow([{"id": "job", "argv": py("print('attempt-two')")}])
        self.assertEqual(self.run_flow(second).returncode, 0)

        res = self.logs("job")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("attempt-two", res.stdout, "the newest attempt must win")
        self.assertNotIn("attempt-one", res.stdout, "an older attempt must not be returned")
        self.assertIn("status succeeded", res.stdout)
        self.assertIn("stdout", res.stdout)

    def test_logs_limits_to_the_tail_and_reports_missing_task(self):
        code = "print('\\n'.join(f'line{n}' for n in range(1, 21)))"
        flow = self.write_flow([{"id": "chatty", "argv": py(code)}])
        self.assertEqual(self.run_flow(flow).returncode, 0)

        res = self.logs("chatty", "--lines", "3")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("line18", res.stdout)
        self.assertIn("line20", res.stdout)
        self.assertNotIn("line17", res.stdout)

        missing = self.logs("ghost")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("no stored attempt", missing.stderr)

    def test_logs_tail_survives_the_capture_limit(self):
        code = "for n in range(1, 20001): print(f'line{n:05d}')"
        flow = self.write_flow([{"id": "chatty", "argv": py(code)}])
        self.assertEqual(self.run_flow(flow).returncode, 0)

        res = self.logs("chatty", "--lines", "2")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("line20000", res.stdout, "logs must show the real end of a capped output")
        self.assertIn("line19999", res.stdout)
        self.assertNotIn("line00001", res.stdout, "the uncapped head is not the tail")
        self.assertIn("capture truncated", res.stdout, "a capped capture must say so")

    def test_logs_skips_rows_that_never_ran_a_process(self):
        flow = self.write_flow([{"id": "a", "argv": py("print('real-output')")}])
        self.assertEqual(self.run_flow(flow).returncode, 0)
        self.assertEqual(self.run_flow(flow).returncode, 0)
        self.assertIn("skipped  a", self.run_flow(flow).stdout)

        res = self.logs("a")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("real-output", res.stdout, "a skipped row carries no output")

    def test_runs_lists_history_with_status_and_timing(self):
        flow = self.write_flow([{"id": "a", "argv": py("raise SystemExit(4)")}])
        self.assertEqual(self.run_flow(flow).returncode, 1)
        flow = self.write_flow([{"id": "a", "argv": py("pass")}])
        self.assertEqual(self.run_flow(flow).returncode, 0)

        res = self.runs()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("failed", res.stdout)
        self.assertIn("succeeded", res.stdout)
        self.assertIn("started", res.stdout)

    def test_runs_json_parses_with_json_loads(self):
        flow = self.write_flow([{"id": "a", "argv": py("pass")}])
        self.assertEqual(self.run_flow(flow).returncode, 0)

        res = self.cli("runs", "--db", str(self.db), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(len(data["runs"]), 1)
        run = data["runs"][0]
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(run["tasks"], 1)
        self.assertEqual(run["succeeded"], 1)
        self.assertIsInstance(run["duration_seconds"], float)
        self.assertGreaterEqual(run["duration_seconds"], 0.0)
        self.assertTrue(run["started_at"])

    def test_status_json_parses_with_json_loads(self):
        flow = self.write_flow([{"id": "a", "argv": py("pass")}])
        self.assertEqual(self.run_flow(flow).returncode, 0)

        res = self.cli("status", "--db", str(self.db), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["runs"], 1)
        self.assertEqual([t["task_id"] for t in data["tasks"]], ["a"])
        self.assertEqual(data["tasks"][0]["status"], "succeeded")


class ReadOnlyCommandsNeverWriteTests(FlowTestCase):
    """§10: `status`, `runs` and `logs` only read the database.

    `connect()` creates the schema, so pointing a read-only command at somebody
    else's sqlite file used to add `runs`/`task_runs` to it and exit 0 with "no
    attempts recorded": the command wrote, and reported a foreign db as ours.
    """

    def foreign_db(self):
        other = self.dir / "other.db"
        conn = sqlite3.connect(other)
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO users (name) VALUES ('keep me')")
        conn.commit()
        conn.close()
        return other

    def test_foreign_sqlite_file_is_refused_and_untouched(self):
        other = self.foreign_db()
        before = other.read_bytes()
        for args in (["status"], ["runs"], ["logs", "--task", "job"]):
            with self.subTest(command=args[0]):
                res = self.cli(*args, "--db", str(other))
                self.assertEqual(res.returncode, 2, f"{args[0]} rc={res.returncode}: {res.stderr}")
                self.assertIn("is not an AetherOrq database", res.stderr)
                self.assertNotIn("Traceback", res.stderr)
        self.assertEqual(other.read_bytes(), before, "a read-only command must not modify the file")
        conn = sqlite3.connect(other)
        try:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.assertEqual(names, {"users"}, f"foreign schema was modified: {sorted(names)}")

    def test_foreign_db_with_lookalike_tables_is_refused_and_untouched(self):
        """H1: table names alone do not make it ours — the columns must match too."""
        other = self.dir / "lookalike.db"
        conn = sqlite3.connect(other)
        conn.executescript(
            "CREATE TABLE runs (rid INTEGER PRIMARY KEY);"
            "CREATE TABLE task_runs (tid INTEGER PRIMARY KEY);"
        )
        conn.close()
        before = other.read_bytes()

        def journal_mode():
            probe = sqlite3.connect(other)
            try:
                return probe.execute("PRAGMA journal_mode").fetchone()[0]
            finally:
                probe.close()

        self.assertEqual(journal_mode(), "delete")
        for args in (["status"], ["runs"], ["logs", "--task", "job"]):
            with self.subTest(command=args[0]):
                res = self.cli(*args, "--db", str(other))
                self.assertEqual(res.returncode, 2, f"{args[0]} rc={res.returncode}: {res.stderr}")
                self.assertIn("is not an AetherOrq database", res.stderr)
                self.assertNotIn("Traceback", res.stderr)
        self.assertEqual(other.read_bytes(), before, "a read-only command must not modify the file")
        self.assertEqual(journal_mode(), "delete", "journal_mode must not be switched")

    def test_non_sqlite_file_is_refused_without_a_traceback(self):
        junk = self.dir / "notes.txt"
        junk.write_text("not a database\n", encoding="utf-8")
        res = self.cli("status", "--db", str(junk))
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("is not an AetherOrq database", res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        self.assertEqual(junk.read_text(encoding="utf-8"), "not a database\n")


class RunRefusesAForeignDbTests(FlowTestCase):
    """README: `run` exits `2` when `--db` is not an AetherOrq database.

    `run` executes commands and writes, so pointing it at somebody else's sqlite
    file did not merely misread it: the tasks ran and `runs`/`task_runs` were
    added to that file, with exit 0.
    """

    def foreign_db(self):
        other = self.dir / "other.db"
        conn = sqlite3.connect(other)
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO users (name) VALUES ('keep me')")
        conn.commit()
        conn.close()
        return other

    def test_foreign_db_is_refused_before_anything_runs(self):
        other = self.foreign_db()
        before = other.read_bytes()
        marker = self.dir / "executed"
        flow = self.write_flow([{"id": "job", "argv": py(f"open({str(marker)!r}, 'w').close()")}])

        res = self.cli("run", str(flow), "--db", str(other))
        self.assertEqual(res.returncode, 2, f"rc={res.returncode}: {res.stderr}")
        self.assertIn("is not an AetherOrq database", res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        self.assertFalse(marker.exists(), "a refused run must execute nothing")
        self.assertEqual(other.read_bytes(), before, "a refused run must not modify the file")
        conn = sqlite3.connect(other)
        try:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.assertEqual(names, {"users"}, f"foreign schema was modified: {sorted(names)}")

    def test_foreign_db_with_lookalike_tables_is_refused(self):
        other = self.dir / "lookalike.db"
        conn = sqlite3.connect(other)
        conn.executescript(
            "CREATE TABLE runs (rid INTEGER PRIMARY KEY);"
            "CREATE TABLE task_runs (tid INTEGER PRIMARY KEY);"
        )
        conn.close()
        flow = self.write_flow([{"id": "job", "argv": py("pass")}])
        res = self.cli("run", str(flow), "--db", str(other))
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("is not an AetherOrq database", res.stderr)

    def test_non_sqlite_file_is_refused_without_a_traceback(self):
        junk = self.dir / "notes.txt"
        junk.write_text("not a database\n", encoding="utf-8")
        flow = self.write_flow([{"id": "job", "argv": py("pass")}])
        res = self.cli("run", str(flow), "--db", str(junk))
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("is not an AetherOrq database", res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        self.assertEqual(junk.read_text(encoding="utf-8"), "not a database\n")

    def test_a_new_or_empty_db_still_runs(self):
        """The gate must not block the ordinary first run on a fresh file."""
        flow = self.write_flow([{"id": "job", "argv": py("pass")}])
        fresh = self.dir / "fresh.db"
        res = self.cli("run", str(flow), "--db", str(fresh))
        self.assertEqual(res.returncode, 0, f"new db rc={res.returncode}: {res.stderr}")
        empty = self.dir / "empty.db"
        empty.write_bytes(b"")
        res = self.cli("run", str(flow), "--db", str(empty))
        self.assertEqual(res.returncode, 0, f"empty db rc={res.returncode}: {res.stderr}")


class RunDurationTests(FlowTestCase):
    """CONTRACT §7: a run still in flight has no duration."""

    def test_in_flight_run_has_no_duration(self):
        started = self.dir / "started"
        code = f"import time; open({str(started)!r},'w').close(); time.sleep(3)"
        flow = self.write_flow([{"id": "job", "argv": py(code)}])
        proc = subprocess.Popen(
            [sys.executable, str(AETHER), "run", str(flow), "--db", str(self.db)],
            cwd=self.dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 20
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started.exists(), "the task never started")

            res = self.cli("runs", "--db", str(self.db), "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            run = json.loads(res.stdout)["runs"][0]
            self.assertEqual(run["status"], "running")
            self.assertIsNone(run["duration_seconds"], "an in-flight run has no duration")
        finally:
            proc.communicate(timeout=60)

        res = self.cli("runs", "--db", str(self.db), "--json")
        self.assertIsInstance(json.loads(res.stdout)["runs"][0]["duration_seconds"], float)


if __name__ == "__main__":
    unittest.main()
