"""A corrected session and an invalidated fact have separate readers."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from context_packer import build_context_pack
from examples.session_context_hook import get_recent_sessions
from memory_audit import govern_fact
from schema import init_db


ROOT = Path(__file__).resolve().parents[1]
OLD = "Nimbus"
NEW = "Tern каталог"
NEIGHBOR = "Tallow"


def seed(db):
    init_db(str(db))
    now = datetime.now(timezone.utc)
    first, second, end = [(now - timedelta(minutes=m)).isoformat() for m in (3, 2, 1)]
    with closing(sqlite3.connect(db)) as conn:
        conn.executemany(
            "INSERT INTO sessions "
            "(id,session_id,project,summary,active_files,started_at,ended_at) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (41, "exact", "catalog", OLD, '["a.txt"]', first, end),
                (42, "neighbor", "archive", NEIGHBOR, None, second, end),
            ],
        )
        for name, value in (("old", OLD), ("current", NEW)):
            conn.execute(
                "INSERT INTO canonical_facts "
                "(fact_id,subject,predicate,object_text,object_type,fact_scope,"
                "provenance_summary,confidence,validation_mode,created_at,updated_at) "
                "VALUES (?, 'Catalog', 'label', ?, 'text', 'task', "
                "'synthetic', .95, 'manual', ?, ?)",
                (name, value, first, first),
            )
            conn.execute(
                "INSERT INTO provenance_links "
                "(provenance_id,subject_kind,subject_ref,source_kind,source_ref,"
                "excerpt,confidence,created_at) "
                "VALUES (?, 'fact', ?, 'chunk', ?, 'synthetic', 1, ?)",
                (f"prov-{name}", name, f"source-{name}", first),
            )
        conn.commit()


def invalidate(db):
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        assert govern_fact(conn, "old", "invalidate")["changed"]
        conn.commit()


def revise(db, expected, replacement):
    digest = hashlib.sha256(
        json.dumps(expected, ensure_ascii=False).encode()
    ).hexdigest()
    text = db.parent / "replacement.txt"
    text.write_text(replacement, encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "bin" / "revise_session_summary.py"),
            "--db",
            str(db),
            "--session-id",
            "exact",
            "--project",
            "catalog",
            "--expect-sha256",
            digest,
            "--summary-file",
            str(text),
        ],
        text=True,
        capture_output=True,
        timeout=10,
    )
    return result.returncode, json.loads(result.stdout)["status"]


def read_both(db):
    recall = get_recent_sessions(str(db))
    assert len(recall) == 3 and recall[0] == "LAST SESSIONS:"
    assert recall[1].endswith(f"[archive]: {NEIGHBOR}")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        pack = build_context_pack(conn, pack_type="executor", persist=False)
    assert NEW in pack["body"]
    return recall[2].rsplit(": ", 1)[1], OLD in pack["body"]


def snapshot(db):
    with closing(sqlite3.connect(db)) as conn:
        rows = list(conn.execute("SELECT * FROM sessions ORDER BY id"))
        other = [
            s for s in conn.iterdump() if not s.startswith('INSERT INTO "sessions" ')
        ]
    return rows, other


def test_summary_revision_does_not_change_canonical_context(tmp_path):
    db = tmp_path / "synthetic.db"
    seed(db)
    # First prove each path exposes the old marker. A permanently empty
    # context or a fact omitted for missing provenance must fail this test.
    assert read_both(db) == (OLD, True)
    invalidate(db)
    assert read_both(db) == (OLD, False)
    (target, neighbor), other = snapshot(db)

    assert revise(db, OLD, NEW) == (0, "updated")
    changed = target[:3] + (NEW,) + target[4:]
    assert snapshot(db) == ([changed, neighbor], other)
    assert read_both(db) == (NEW, False)

    assert revise(db, OLD, NEW) == (0, "unchanged")
    assert revise(db, OLD, "unreviewed") == (1, "conflict")
    assert snapshot(db) == ([changed, neighbor], other)

    # Reversing the summary edit cannot revive a retired canonical fact.
    assert revise(db, NEW, OLD) == (0, "updated")
    assert snapshot(db) == ([target, neighbor], other)
    assert read_both(db) == (OLD, False)
