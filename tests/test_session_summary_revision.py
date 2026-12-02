import hashlib
import json
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from schema import _SCHEMA_SQL


CLI = Path(__file__).resolve().parents[1] / "bin" / "revise_session_summary.py"
NULL_HASH = hashlib.sha256(b"null").hexdigest()
EMPTY_HASH = hashlib.sha256(b'""').hexdigest()
OLD_HASH = hashlib.sha256('"ретиран маркер"'.encode("utf-8")).hexdigest()


class SessionSummaryRevisionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.db = self.directory / "fixture #1.sqlite"
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(_SCHEMA_SQL)
            conn.executemany(
                """INSERT INTO sessions
                   (id, session_id, project, summary, active_files, started_at, ended_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    (41, "exact", "project-a", "ретиран маркер", '["a.txt"]', "a", "b"),
                    (42, "neighbor", "project-b", "independent", None, "c", "d"),
                    (43, "running", "project-a", "retired", None, "e", None),
                    (44, "null", "project-a", None, None, "f", "g"),
                ],
            )
            conn.commit()

    def rows(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT * FROM sessions ORDER BY id").fetchall()

    def cli(
        self,
        location=None,
        *,
        target="exact",
        project="project-a",
        preimage=OLD_HASH,
        new="corrected",
    ):
        command = [
            sys.executable,
            "-B",
            str(CLI),
            "--db",
            str(location or self.db),
            "--session-id",
            target,
            "--project",
            project,
            "--expect-sha256",
            preimage,
        ]
        if new is None:
            command.append("--set-null")
        else:
            body = self.directory / "summary.txt"
            body.write_bytes(new.encode("utf-8"))
            command.extend(["--summary-file", str(body)])
        return subprocess.run(
            command, capture_output=True, encoding="utf-8", timeout=10
        )

    def test_cli_changes_only_summary_at_exact_existing_closed_row(self):
        before = self.rows()
        replacement = "Проверено\r\nСъхрани точно редовете."
        result = self.cli(new=replacement)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(
            set(receipt), {"session_id", "status", "before_sha256", "after_sha256"}
        )
        self.assertEqual(receipt["status"], "updated")
        self.assertEqual(receipt["session_id"], "exact")
        self.assertEqual(receipt["before_sha256"], OLD_HASH)
        self.assertEqual(
            receipt["after_sha256"],
            hashlib.sha256(
                b'"'
                + "Проверено".encode()
                + b"\\r\\n"
                + "Съхрани точно редовете.".encode()
                + b'"'
            ).hexdigest(),
        )
        self.assertEqual(
            self.rows(), [before[0][:3] + (replacement,) + before[0][4:], *before[1:]]
        )

    def test_rejects_wrong_project_before_idempotence_and_missing_or_open_rows(self):
        before = self.rows()
        for target, project, new, status in (
            ("exact", "project-b", "ретиран маркер", "conflict"),
            ("unknown", "project-a", "corrected", "not_found"),
            ("running", "project-a", "retired", "not_closed"),
        ):
            with self.subTest(target=target, project=project):
                result = self.cli(target=target, project=project, new=new)
                self.assertEqual(result.returncode, 1, result.stderr)
                receipt = json.loads(result.stdout)
                self.assertEqual(receipt, {"session_id": target, "status": status})
        self.assertEqual(self.rows(), before)

    def test_missing_database_is_not_created(self):
        missing = self.directory / "missing.sqlite"
        result = self.cli(missing)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("revise-session-summary:", result.stderr)
        self.assertFalse(missing.exists())

    def test_repeat_is_noop_but_changed_summary_requires_fresh_preimage(self):
        updated = self.cli()
        self.assertEqual(updated.returncode, 0, updated.stderr)
        repeated = self.cli()
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(json.loads(repeated.stdout)["status"], "unchanged")
        stale = self.cli(new="different")
        self.assertEqual(stale.returncode, 1, stale.stderr)
        self.assertEqual(json.loads(stale.stdout)["status"], "conflict")
        self.assertEqual(self.rows()[0][3], "corrected")

    def test_null_and_empty_have_distinct_preimages_and_round_trip(self):
        emptied = self.cli(target="null", preimage=NULL_HASH, new="")
        self.assertEqual(emptied.returncode, 0, emptied.stderr)
        self.assertEqual(json.loads(emptied.stdout)["after_sha256"], EMPTY_HASH)
        self.assertEqual(self.rows()[3][3], "")
        stale = self.cli(target="null", preimage=NULL_HASH, new=None)
        self.assertEqual(stale.returncode, 1, stale.stderr)
        self.assertEqual(self.rows()[3][3], "")
        restored = self.cli(target="null", preimage=EMPTY_HASH, new=None)
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(json.loads(restored.stdout)["after_sha256"], NULL_HASH)
        self.assertIsNone(self.rows()[3][3])

    def test_concurrent_writer_commits_before_cas_reads_preimage(self):
        self.assertTrue(CLI.is_file(), f"CLI missing: {CLI}")
        revise = runpy.run_path(str(CLI))["revise_session_summary"]
        acquiring = threading.Event()

        def apply_after_writer():
            with closing(
                sqlite3.connect(self.db, isolation_level=None, timeout=5)
            ) as other:

                def trace(statement):
                    if statement.strip().upper() == "BEGIN IMMEDIATE":
                        acquiring.set()

                other.set_trace_callback(trace)
                return revise(
                    other,
                    session_id="exact",
                    expected_project="project-a",
                    expected_summary_sha256=OLD_HASH,
                    new_summary="must not overwrite",
                )

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            closing(sqlite3.connect(self.db)) as writer,
        ):
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "UPDATE sessions SET summary = 'concurrent correction' WHERE session_id = 'exact'"
            )
            pending = pool.submit(apply_after_writer)
            try:
                self.assertTrue(
                    acquiring.wait(3), "revision did not request the writer lock"
                )
            finally:
                writer.commit()
            self.assertEqual(pending.result(timeout=6)["status"], "conflict")
        self.assertEqual(self.rows()[0][3], "concurrent correction")
