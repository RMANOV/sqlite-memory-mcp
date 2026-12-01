"""Read the current Codex native inbox and optionally mirror receipt metadata."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import hashlib
from itertools import islice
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
    superseded_by TEXT,
    transport TEXT NOT NULL DEFAULT 'codex',
    native_received_at_ms INTEGER,
    evidence_sha256 TEXT
)"""


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def connect(path: Path, mode: str) -> sqlite3.Connection:
    db = sqlite3.connect(
        path.expanduser().resolve().as_uri() + f"?mode={mode}", uri=True, timeout=0.15
    )
    db.row_factory = sqlite3.Row
    return db


def prepare_ledger(db: sqlite3.Connection) -> bool:
    if db.execute(
        "SELECT 1 FROM sqlite_schema WHERE name IN ('queued_items', 'queued_thread_revisions')"
    ).fetchone():
        return False
    db.execute("BEGIN IMMEDIATE")
    db.execute(SCHEMA)
    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({TABLE})")}
    for name, spec in (
        ("transport", "TEXT NOT NULL DEFAULT 'codex'"),
        ("native_received_at_ms", "INTEGER"),
        ("evidence_sha256", "TEXT"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name} {spec}")
    return True


def read_native(path: Path, thread_id: str, show_content: bool) -> list[dict]:
    fields = "id AS receipt_id, created_at_ms AS sent_at_ms, queue_order"
    if show_content:
        fields += ", payload_json"
    with closing(connect(path, "ro")) as db:
        rows = [
            dict(row)
            for row in db.execute(
                f"SELECT {fields} FROM queued_items WHERE thread_id = ? "
                "ORDER BY queue_order, id",
                (thread_id,),
            )
        ]
    if show_content:
        for row in rows:
            envelope = json.loads(row.pop("payload_json"))
            row["content"] = envelope.get("UserInput", {}).get("content", [])
    return rows


def inbox_order(rows: list[dict], trace: dict) -> tuple[list[dict], int | None, str]:
    def send_order(row: dict) -> tuple[int, int, str]:
        return -row["sent_at_ms"], row["queue_order"], row["receipt_id"]

    if not rows:
        return rows, 0, "native"
    if trace["status"] != "ok" or any(
        "decision" not in row.get("trace", {}) for row in rows
    ):
        for row in rows:
            row["unread"] = None
        if len(rows) > 2:
            return sorted(rows, key=send_order), None, "pending_sent_desc"
        return rows, None, "pending_native"

    unread, decided = [], []
    for row in rows:
        row["unread"] = row["trace"]["decision"] == "observed"
        (unread if row["unread"] else decided).append(row)
    if len(unread) > 2:
        return sorted(unread, key=send_order) + decided, len(unread), "sent_desc"
    return unread + decided, len(unread), "native"


def record_decision(
    db: sqlite3.Connection,
    thread_id: str,
    receipt: str,
    decision: str,
    replacement: str | None,
    checked_at: int,
    transport: str = "codex",
) -> str:
    def find(receipt_id: str) -> sqlite3.Row | None:
        return db.execute(
            f"SELECT sent_at_ms, decision, superseded_by FROM {TABLE} "
            "WHERE receipt_id = ? AND thread_id = ? AND transport = ?",
            (receipt_id, thread_id, transport),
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
        if (
            target is None
            or replacement == receipt
            or target["decision"] == "superseded"
            or not source["sent_at_ms"] <= target["sent_at_ms"] <= checked_at
        ):
            return "replacement_unverified"
    db.execute(
        f"UPDATE {TABLE} SET decision = ?, decided_at_ms = ?, superseded_by = ? "
        "WHERE receipt_id = ? AND thread_id = ?",
        (decision, checked_at, replacement, receipt, thread_id),
    )
    return "recorded"


def mirror(
    path: Path,
    native_path: Path,
    thread_id: str,
    rows: list[dict],
    checked_at: int,
    decision: tuple[str, str] | None,
    replacement: str | None,
) -> dict:
    if not rows and decision is None:
        return {"status": "empty"}
    try:
        if path.expanduser().samefile(native_path.expanduser()):
            return {"status": "unavailable", "error": "native_queue_is_read_only"}
        with closing(connect(path, "rw")) as db, db:
            if not prepare_ledger(db):
                return {"status": "unavailable", "error": "native_queue_is_read_only"}
            before = db.total_changes
            db.executemany(
                f"INSERT INTO {TABLE}(receipt_id, thread_id, sent_at_ms, first_observed_at_ms) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(receipt_id) DO NOTHING",
                (
                    (row["receipt_id"], thread_id, row["sent_at_ms"], checked_at)
                    for row in rows
                ),
            )
            trace = {"status": "ok", "new_receipts": db.total_changes - before}
            if decision:
                trace["decision"] = record_decision(
                    db, thread_id, *decision, replacement, checked_at
                )
            for row in rows:
                stored = db.execute(
                    f"SELECT first_observed_at_ms, decision, decided_at_ms, superseded_by FROM {TABLE} "
                    "WHERE receipt_id = ? AND thread_id = ? AND sent_at_ms = ? AND transport = 'codex'",
                    (row["receipt_id"], thread_id, row["sent_at_ms"]),
                ).fetchone()
                row["trace"] = (
                    dict(stored)
                    if stored is not None
                    else {"status": "receipt_conflict"}
                )
        return trace
    except (OSError, sqlite3.Error) as exc:
        for row in rows:
            row.pop("trace", None)
        return {
            "status": "unavailable",
            "error": getattr(exc, "sqlite_errorname", type(exc).__name__),
        }


def review_closeout(path: Path, thread_id: str, rows: list[dict]) -> dict:
    decisions = {}
    trace_status = "empty"
    if rows:
        try:
            with closing(connect(path, "ro")) as db:
                for row in rows:
                    receipt = row["receipt_id"]
                    trace = db.execute(
                        f"SELECT decision FROM {TABLE} WHERE receipt_id = ? AND thread_id = ? "
                        "AND sent_at_ms = ? AND transport = 'codex'",
                        (receipt, thread_id, row["sent_at_ms"]),
                    ).fetchone()
                    if trace is not None:
                        decisions[receipt] = trace["decision"]
            trace_status = "ok"
        except (OSError, sqlite3.Error):
            trace_status = "unavailable"
            decisions.clear()

    return {
        "status": "ok",
        "thread_id": thread_id,
        "pending": len(rows),
        "queue_closeout": {
            "status": "blocked",
            "blockers": [
                "authenticated_sender_unavailable",
                "conditional_delete_unavailable",
            ],
            "trace_status": trace_status,
        },
        "items": [
            {
                "trace_receipt": row["receipt_id"],
                "sent_at_ms": row["sent_at_ms"],
                "triage_decision": decisions.get(row["receipt_id"]),
                "disposition": "retain",
            }
            for row in rows
        ],
    }


def cmd_native_inbox(args: argparse.Namespace) -> int:
    try:
        thread_id = str(UUID(os.environ.get("CODEX_THREAD_ID", "")))
        if args.review_closeout and any(
            (args.show_content, args.no_trace, args.decide, args.superseded_by)
        ):
            raise ValueError("--review-closeout is a standalone read-only check")
        if args.decide:
            receipt, decision = args.decide
            if (
                decision not in DECISIONS
                or args.no_trace
                or (decision == "superseded") != bool(args.superseded_by)
            ):
                raise ValueError(
                    "use --decide RECEIPT act|retain|superseded; superseded requires --superseded-by"
                )
            args.decide = (str(UUID(receipt)), decision)
        elif args.superseded_by:
            raise ValueError("--superseded-by requires --decide RECEIPT superseded")
        if args.superseded_by:
            args.superseded_by = str(UUID(args.superseded_by))
    except ValueError as exc:
        print(
            json.dumps(
                {
                    "status": "invalid_input",
                    "error": str(exc),
                    "thread_env": "CODEX_THREAD_ID",
                }
            )
        )
        return 2
    try:
        rows = read_native(args.queue_db, thread_id, args.show_content)
    except (OSError, sqlite3.Error, ValueError, AttributeError) as exc:
        print(
            json.dumps(
                {
                    "status": "native_unavailable",
                    "error": getattr(exc, "sqlite_errorname", type(exc).__name__),
                }
            )
        )
        return 1
    if args.review_closeout:
        print(json.dumps(review_closeout(args.memory_db, thread_id, rows)))
        return 0
    checked_at = now_ms()
    for row in rows:
        row["age_ms"] = checked_at - row["sent_at_ms"]
    trace = (
        {"status": "disabled"}
        if args.no_trace
        else mirror(
            args.memory_db,
            args.queue_db,
            thread_id,
            rows,
            checked_at,
            args.decide,
            args.superseded_by,
        )
    )
    rows, unread, order = inbox_order(rows, trace)
    print(
        json.dumps(
            {
                "status": "ok",
                "thread_id": thread_id,
                "checked_at_ms": checked_at,
                "pending": len(rows),
                "unread": unread,
                "order": order,
                "items": rows,
                "trace": trace,
            }
        )
    )
    return 0


def evidence_metadata(
    args: argparse.Namespace, checked_at: int
) -> tuple[int, int, int | None, str]:
    if args.transport == "claude":
        if not args.line or args.line < 1:
            raise ValueError("a Claude JSONL event needs its positive --line number")
        with args.evidence.open("rb") as handle:
            raw = next(islice(handle, args.line - 1, args.line), b"").rstrip(b"\r\n")
        event = json.loads(raw)
        origin = event.get("origin", {})
        if (
            event.get("type") != "user"
            or event.get("sessionId") != args.recipient
            or event.get("promptSource") != "system"
            or origin.get("kind") != "peer"
            or origin.get("verifiedLocal") is not True
            or origin.get("msg_id") != args.receipt
        ):
            raise ValueError(
                "Claude recipient event does not match the verified native receipt"
            )
        instant = datetime.fromisoformat(event["timestamp"])
        if instant.utcoffset() is None:
            raise ValueError("Claude recipient event timestamp needs a timezone")
        sent_at = event.get("sentAtMs")
        received_at = int(instant.timestamp() * 1000)
        observed_at = checked_at
    else:
        if args.line is not None:
            raise ValueError("a Codex native-inbox snapshot is JSON, without --line")
        raw = args.evidence.read_bytes()
        snapshot = json.loads(raw.decode("utf-8-sig"))
        if (
            snapshot.get("status") != "ok"
            or snapshot.get("thread_id") != args.recipient
        ):
            raise ValueError(
                "Codex snapshot does not match the native recipient thread"
            )
        rows = [
            row for row in snapshot["items"] if row.get("receipt_id") == args.receipt
        ]
        if len(rows) != 1:
            raise ValueError("Codex snapshot needs exactly one matching receipt")
        sent_at = rows[0]["sent_at_ms"]
        observed_at = snapshot["checked_at_ms"]
        received_at = None
    if (
        type(sent_at) is not int
        or type(observed_at) is not int
        or not 0 < sent_at <= observed_at <= checked_at
        or received_at is not None
        and not sent_at <= received_at <= checked_at
    ):
        raise ValueError(
            "native receipt timestamps do not match the source or current clock"
        )
    return sent_at, observed_at, received_at, hashlib.sha256(raw).hexdigest()


def cmd_native_receipt(args: argparse.Namespace) -> int:
    try:
        args.receipt = str(UUID(args.receipt))
        args.recipient = str(UUID(args.recipient))
        if (args.decision == "superseded") != bool(args.superseded_by):
            raise ValueError(
                "a superseded decision requires --superseded-by, and vice versa"
            )
        if args.superseded_by:
            args.superseded_by = str(UUID(args.superseded_by))
        sent_at, observed_at, received_at, digest = evidence_metadata(args, now_ms())
        if args.evidence_sha256 and args.evidence_sha256.lower() != digest:
            raise ValueError(
                "evidence SHA-256 does not match the reviewed local artifact"
            )
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "status": "evidence_unverified",
                    "error": str(exc)
                    if type(exc) is ValueError
                    else type(exc).__name__,
                }
            )
        )
        return 2
    status = {
        "receipt_id": args.receipt,
        "recipient": args.recipient,
        "transport": args.transport,
        "sent_at_ms": sent_at,
        "native_received_at_ms": received_at,
        "evidence_sha256": digest,
    }
    try:
        with closing(connect(args.memory_db, "rw")) as db, db:
            if not prepare_ledger(db):
                print(
                    json.dumps(
                        status
                        | {
                            "status": "unavailable",
                            "error": "native_queue_is_read_only",
                        }
                    )
                )
                return 1
            prior = db.execute(
                f"SELECT thread_id, sent_at_ms, first_observed_at_ms, decision, transport, "
                f"native_received_at_ms, evidence_sha256 FROM {TABLE} WHERE receipt_id = ?",
                (args.receipt,),
            ).fetchone()
            if prior is None:
                db.execute(
                    f"INSERT INTO {TABLE}(receipt_id, thread_id, sent_at_ms, first_observed_at_ms, "
                    "transport, native_received_at_ms, evidence_sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        args.receipt,
                        args.recipient,
                        sent_at,
                        observed_at,
                        args.transport,
                        received_at,
                        digest,
                    ),
                )
                status |= {
                    "status": "recorded",
                    "first_observed_at_ms": observed_at,
                    "decision": "observed",
                }
            elif (
                prior["thread_id"],
                prior["sent_at_ms"],
                prior["transport"],
                prior["native_received_at_ms"],
            ) != (args.recipient, sent_at, args.transport, received_at):
                print(json.dumps(status | {"status": "receipt_conflict"}))
                return 2
            else:
                status |= {
                    "first_observed_at_ms": prior["first_observed_at_ms"],
                    "decision": prior["decision"],
                }
                if prior["evidence_sha256"] is None:
                    db.execute(
                        f"UPDATE {TABLE} SET evidence_sha256 = ? WHERE receipt_id = ?",
                        (digest, args.receipt),
                    )
                    status["status"] = "linked"
                elif args.transport == "claude" and prior["evidence_sha256"] != digest:
                    print(
                        json.dumps(
                            status
                            | {
                                "status": "evidence_conflict",
                                "stored_evidence_sha256": prior["evidence_sha256"],
                            }
                        )
                    )
                    return 2
                else:
                    status |= {
                        "status": "unchanged",
                        "evidence_sha256": prior["evidence_sha256"],
                    }
                    if prior["evidence_sha256"] != digest:
                        status["presented_evidence_sha256"] = digest
            if args.decision:
                outcome = record_decision(
                    db,
                    args.recipient,
                    args.receipt,
                    args.decision,
                    args.superseded_by,
                    now_ms(),
                    args.transport,
                )
                status["decision_result"] = outcome
                if outcome in ("recorded", "unchanged"):
                    status["decision"] = args.decision
    except (OSError, sqlite3.Error) as exc:
        print(
            json.dumps(
                status
                | {
                    "status": "unavailable",
                    "error": getattr(exc, "sqlite_errorname", type(exc).__name__),
                }
            )
        )
        return 1
    print(json.dumps(status))
    return 0


def add_command(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser(
        "native-inbox",
        help="Read this Codex thread's native queue and mirror metadata.",
    )
    codex_root = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    memory_db = Path(
        os.environ.get("SQLITE_MEMORY_DB") or (Path.home() / ".claude/memory/memory.db")
    )
    parser.add_argument("--queue-db", type=Path, default=codex_root / "queue_1.sqlite")
    parser.add_argument("--memory-db", type=Path, default=memory_db)
    parser.add_argument(
        "--show-content",
        action="store_true",
        help="Show pending content on stdout only.",
    )
    parser.add_argument(
        "--no-trace",
        action="store_true",
        help="Read native without opening the memory DB.",
    )
    parser.add_argument(
        "--review-closeout",
        action="store_true",
        help="Review retention for this thread without changing either database.",
    )
    parser.add_argument("--decide", nargs=2, metavar=("RECEIPT", "DECISION"))
    parser.add_argument("--superseded-by", metavar="RECEIPT")
    parser.set_defaults(func=cmd_native_inbox)

    receipt = sub.add_parser(
        "native-receipt",
        help="Correlate a verified native receipt from local evidence.",
    )
    receipt.add_argument("--transport", choices=("codex", "claude"), required=True)
    receipt.add_argument("--receipt", required=True)
    receipt.add_argument("--recipient", required=True)
    receipt.add_argument("--evidence", type=Path, required=True)
    receipt.add_argument(
        "--evidence-sha256",
        help="Expected SHA-256 of exact Claude event bytes or Codex snapshot file.",
    )
    receipt.add_argument(
        "--line",
        type=int,
        help="Exact line number of a verified Claude recipient JSONL event.",
    )
    receipt.add_argument("--decision", choices=DECISIONS)
    receipt.add_argument("--superseded-by", metavar="RECEIPT")
    receipt.add_argument("--memory-db", type=Path, default=memory_db)
    receipt.set_defaults(func=cmd_native_receipt)
