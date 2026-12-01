"""Read the current Codex native inbox and optionally mirror receipt metadata."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import UUID


DECISIONS = ("act", "retain", "superseded")
TABLE = "debate_native_inbox_receipts"
SCHEMA = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    receipt_id TEXT PRIMARY KEY NOT NULL,
    thread_id TEXT NOT NULL,
    sent_at_ms INTEGER NOT NULL,
    first_observed_at_ms INTEGER NOT NULL,
    decision TEXT NOT NULL DEFAULT 'observed'
        CHECK (decision IN ('observed', 'act', 'retain', 'superseded')),
    decided_at_ms INTEGER,
    superseded_by TEXT
)"""


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def connect(path: Path, mode: str) -> sqlite3.Connection:
    db = sqlite3.connect(path.expanduser().resolve().as_uri() + f"?mode={mode}",
                         uri=True, timeout=0.15)
    db.row_factory = sqlite3.Row
    return db


def read_native(path: Path, thread_id: str, show_content: bool) -> list[dict]:
    fields = "id AS receipt_id, created_at_ms AS sent_at_ms, queue_order"
    if show_content:
        fields += ", payload_json"
    with closing(connect(path, "ro")) as db:
        rows = [dict(row) for row in db.execute(
            f"SELECT {fields} FROM queued_items WHERE thread_id = ? "
            "ORDER BY queue_order, id", (thread_id,)
        )]
    if len(rows) > 2:
        rows.sort(key=lambda row: (-row["sent_at_ms"], row["queue_order"], row["receipt_id"]))
    if show_content:
        for row in rows:
            envelope = json.loads(row.pop("payload_json"))
            row["content"] = envelope.get("UserInput", {}).get("content", [])
    return rows


def record_decision(db: sqlite3.Connection, thread_id: str, receipt: str,
                    decision: str, replacement: str | None, checked_at: int) -> str:
    def find(receipt_id: str) -> sqlite3.Row | None:
        return db.execute(
            f"SELECT sent_at_ms, decision, superseded_by FROM {TABLE} "
            "WHERE receipt_id = ? AND thread_id = ?", (receipt_id, thread_id)
        ).fetchone()

    source = find(receipt)
    if source is None or source["sent_at_ms"] > checked_at:
        return "receipt_unverified"
    if source["decision"] == decision and source["superseded_by"] == replacement:
        return "unchanged"
    if source["decision"] not in ("observed", "retain"):
        return "decision_conflict"
    if replacement:
        target = find(replacement)
        if (target is None or replacement == receipt or target["decision"] == "superseded"
                or not source["sent_at_ms"] <= target["sent_at_ms"] <= checked_at):
            return "replacement_unverified"
    db.execute(
        f"UPDATE {TABLE} SET decision = ?, decided_at_ms = ?, superseded_by = ? "
        "WHERE receipt_id = ? AND thread_id = ?", (decision, checked_at, replacement, receipt, thread_id)
    )
    return "recorded"


def mirror(path: Path, native_path: Path, thread_id: str, rows: list[dict], checked_at: int,
           decision: tuple[str, str] | None, replacement: str | None) -> dict:
    if not rows and decision is None:
        return {"status": "empty"}
    try:
        if path.expanduser().samefile(native_path.expanduser()):
            return {"status": "unavailable", "error": "native_queue_is_read_only"}
        with closing(connect(path, "rw")) as db, db:
            if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name IN ('queued_items', 'queued_thread_revisions')"
            ).fetchone():
                return {"status": "unavailable", "error": "native_queue_is_read_only"}
            db.execute("BEGIN IMMEDIATE")
            db.execute(SCHEMA)
            before = db.total_changes
            db.executemany(
                f"INSERT INTO {TABLE}(receipt_id, thread_id, sent_at_ms, first_observed_at_ms) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(receipt_id) DO NOTHING",
                ((row["receipt_id"], thread_id, row["sent_at_ms"], checked_at) for row in rows),
            )
            trace = {"status": "ok", "new_receipts": db.total_changes - before}
            if decision:
                trace["decision"] = record_decision(db, thread_id, *decision, replacement, checked_at)
            for row in rows:
                stored = db.execute(
                    f"SELECT first_observed_at_ms, decision, decided_at_ms, superseded_by FROM {TABLE} "
                    "WHERE receipt_id = ? AND thread_id = ? AND sent_at_ms = ?",
                    (row["receipt_id"], thread_id, row["sent_at_ms"]),
                ).fetchone()
                row["trace"] = dict(stored) if stored is not None else {"status": "receipt_conflict"}
        return trace
    except (OSError, sqlite3.Error) as exc:
        for row in rows:
            row.pop("trace", None)
        return {"status": "unavailable", "error": getattr(exc, "sqlite_errorname", type(exc).__name__)}


def cmd_native_inbox(args: argparse.Namespace) -> int:
    try:
        thread_id = str(UUID(os.environ.get("CODEX_THREAD_ID", "")))
        if args.decide:
            receipt, decision = args.decide
            if decision not in DECISIONS or args.no_trace or (decision == "superseded") != bool(args.superseded_by):
                raise ValueError("use --decide RECEIPT act|retain|superseded; superseded requires --superseded-by")
            args.decide = (str(UUID(receipt)), decision)
        elif args.superseded_by:
            raise ValueError("--superseded-by requires --decide RECEIPT superseded")
        if args.superseded_by:
            args.superseded_by = str(UUID(args.superseded_by))
    except ValueError as exc:
        print(json.dumps({"status": "invalid_input", "error": str(exc), "thread_env": "CODEX_THREAD_ID"}))
        return 2
    try:
        rows = read_native(args.queue_db, thread_id, args.show_content)
    except (OSError, sqlite3.Error, ValueError, AttributeError) as exc:
        print(json.dumps({"status": "native_unavailable", "error": getattr(exc, "sqlite_errorname", type(exc).__name__)}))
        return 1
    checked_at = now_ms()
    for row in rows:
        row["age_ms"] = checked_at - row["sent_at_ms"]
    trace = {"status": "disabled"} if args.no_trace else mirror(
        args.memory_db, args.queue_db, thread_id, rows, checked_at, args.decide, args.superseded_by
    )
    print(json.dumps({"status": "ok", "thread_id": thread_id, "checked_at_ms": checked_at,
                      "unread": len(rows), "order": "sent_desc" if len(rows) > 2 else "native",
                      "items": rows, "trace": trace}))
    return 0


def add_command(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("native-inbox", help="Read this Codex thread's native queue and mirror metadata.")
    codex_root = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    parser.add_argument("--queue-db", type=Path, default=codex_root / "queue_1.sqlite")
    parser.add_argument("--memory-db", type=Path, default=Path(os.environ.get("SQLITE_MEMORY_DB") or
                                                               (Path.home() / ".claude/memory/memory.db")))
    parser.add_argument("--show-content", action="store_true", help="Show pending content on stdout only.")
    parser.add_argument("--no-trace", action="store_true", help="Read native without opening the memory DB.")
    parser.add_argument("--decide", nargs=2, metavar=("RECEIPT", "DECISION"))
    parser.add_argument("--superseded-by", metavar="RECEIPT")
    parser.set_defaults(func=cmd_native_inbox)
