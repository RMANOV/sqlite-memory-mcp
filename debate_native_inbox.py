"""Read the current Codex native inbox and close out verified service inputs."""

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
CLOSEOUT_TABLE = "debate_native_inbox_closeouts"
SUPPORTED_CODEX_VERSIONS = ("0.172.0", "0.173.0", "0.175.0")
# sqlite_schema of queue_1.sqlite created by the verified Windows builds.
QUEUE_SCHEMA_SHA256 = "b021545b6b9efca95fd43843f25da83c0c97e5e2aafe08e7d23855154022ac92"
CLOSEOUT_SCHEMA = f"""CREATE TABLE IF NOT EXISTS {CLOSEOUT_TABLE} (
    thread_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    first_read_at_ms INTEGER NOT NULL,
    sender_receipt_sha256 TEXT,
    result_sha256 TEXT,
    disposition TEXT CHECK (disposition IN ('completed', 'handed-off')),
    result_committed_at_ms INTEGER,
    deleted_at_ms INTEGER,
    PRIMARY KEY (thread_id, receipt_id)
)"""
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


def json_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def native_schema_matches(db: sqlite3.Connection) -> bool:
    schema = db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    return sha256(json_bytes([tuple(row) for row in schema])) == QUEUE_SCHEMA_SHA256


def require_active_codex(queue_path: Path, thread_id: str) -> None:
    """Limit writes to a foreground tool in its own supported Codex runtime."""
    try:
        import psutil
    except ImportError as exc:
        raise ValueError("active_codex_runtime_unverified") from exc

    try:
        shell, codex, *_ = psutil.Process().parents()
        shell_env = shell.environ()
        codex_home = Path(codex.environ().get("CODEX_HOME") or Path.home() / ".codex")
        if (
            os.name != "nt"
            or shell.name().lower() not in ("pwsh.exe", "powershell.exe")
            or codex.name().lower() != "codex.exe"
            or shell_env.get("CODEX_THREAD_ID") != thread_id
            or shell_env.get("CODEX_VERSION") not in SUPPORTED_CODEX_VERSIONS
            or not queue_path.samefile(codex_home / "queue_1.sqlite")
        ):
            raise ValueError("active_codex_runtime_unverified")
    except (OSError, psutil.Error) as exc:
        raise ValueError("active_codex_runtime_unverified") from exc


def native_item(
    db: sqlite3.Connection, thread_id: str, receipt: str
) -> tuple[dict, str, list] | None:
    row = db.execute(
        "SELECT q.payload_json, q.created_at_ms, q.updated_at_ms, r.revision "
        "FROM queued_items AS q LEFT JOIN queued_thread_revisions AS r "
        "ON q.thread_id = r.thread_id WHERE q.thread_id = ? AND q.id = ?",
        (thread_id, receipt),
    ).fetchone()
    if row is None:
        return None
    payload = row["payload_json"]
    user_input = json.loads(payload)["UserInput"]
    content = user_input["content"]
    if (
        not isinstance(content, list)
        or len(content) != 1
        or not isinstance(content[0], dict)
        or set(content[0]) != {"type", "text", "text_elements"}
        or content[0]["type"] != "text"
        or not isinstance(content[0]["text"], str)
        or content[0]["text_elements"] != []
    ):
        raise ValueError("plain_text_service_input_required")
    if (
        not 0 < row["created_at_ms"] <= row["updated_at_ms"] <= now_ms()
        or not row["revision"]
    ):
        raise ValueError("native_item_metadata_unverified")
    snapshot = {
        "thread_id": thread_id,
        "receipt_id": receipt,
        "client_message_id": str(UUID(user_input["client_id"])),
        "input_sha256": sha256(json_bytes(content)),
        "payload_sha256": sha256(payload.encode("utf-8")),
        "revision": row["revision"],
        "created_at_ms": row["created_at_ms"],
        "updated_at_ms": row["updated_at_ms"],
    }
    return snapshot, payload, content


def read_closeout(
    db: sqlite3.Connection, thread_id: str, receipt: str
) -> sqlite3.Row | None:
    return db.execute(
        f"SELECT * FROM {CLOSEOUT_TABLE} WHERE thread_id = ? AND receipt_id = ?",
        (thread_id, receipt),
    ).fetchone()


def start_closeout_ledger(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    if (
        args.memory_db.samefile(args.queue_db)
        or db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name IN ('queued_items', 'queued_thread_revisions')"
        ).fetchone()
    ):
        raise ValueError("memory_db_is_native_queue")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("BEGIN IMMEDIATE")
    db.execute(CLOSEOUT_SCHEMA)


def observe_closeout(args: argparse.Namespace, thread_id: str, receipt: str) -> dict:
    with closing(connect(args.queue_db, "ro")) as native, native:
        native.execute("BEGIN")
        if not native_schema_matches(native):
            raise ValueError("native_schema_unrecognized")
        item = native_item(native, thread_id, receipt)
    if item is None:
        raise ValueError("receipt_not_pending_in_own_thread")
    snapshot, _, content = item
    with closing(connect(args.memory_db, "rw")) as ledger, ledger:
        start_closeout_ledger(ledger, args)
        old = read_closeout(ledger, thread_id, receipt)
        if old is not None:
            previous = json.loads(old["snapshot_json"])
            if old["deleted_at_ms"] or not same_native_item(previous, snapshot):
                raise ValueError("receipt_changed_since_read")
            snapshot = previous
        else:
            ledger.execute(
                f"INSERT INTO {CLOSEOUT_TABLE} "
                "(thread_id, receipt_id, snapshot_json, first_read_at_ms) VALUES (?, ?, ?, ?)",
                (thread_id, receipt, json_bytes(snapshot).decode("utf-8"), now_ms()),
            )
    return snapshot | {
        "status": "read",
        "content": content,
        "result_committed_at_ms": old["result_committed_at_ms"] if old else None,
    }


def verified_artifact(path: Path, expected_digest: str) -> bytes:
    data = path.read_bytes()
    if not data or sha256(data) != expected_digest.lower():
        raise ValueError("evidence_hash_mismatch")
    return data


def sender_evidence(args: argparse.Namespace, snapshot: dict) -> str:
    if args.sender_receipt:
        raw = verified_artifact(args.sender_receipt, args.sender_receipt_sha256)
    else:
        root = args.queue_db.resolve().parent / "native-service-receipts"
        proof = root / snapshot["thread_id"] / (snapshot["receipt_id"] + ".json")
        if not proof.is_file() or proof.resolve() != proof:
            raise ValueError("trusted_sender_receipt_missing")
        raw = proof.read_bytes()
    sender = json.loads(raw.decode("utf-8-sig"))
    for key in ("thread_id", "receipt_id", "input_sha256", "client_message_id"):
        if key == "client_message_id" and key not in sender:
            continue
        if sender.get(key) != snapshot[key]:
            raise ValueError("sender_receipt_does_not_match")
    return sha256(raw)


def commit_result(args: argparse.Namespace, thread_id: str, receipt: str) -> dict:
    with closing(connect(args.memory_db, "rw")) as ledger, ledger:
        start_closeout_ledger(ledger, args)
        old = read_closeout(ledger, thread_id, receipt)
        if old is None:
            raise ValueError("read_for_closeout_required")
        snapshot = json.loads(old["snapshot_json"])
        if args.result_evidence:
            sender_digest = sender_evidence(args, snapshot)
            result = verified_artifact(
                args.result_evidence, args.result_evidence_sha256
            )
            proof = (sender_digest, sha256(result), args.disposition)
            if old["result_committed_at_ms"] is None:
                ledger.execute(
                    f"UPDATE {CLOSEOUT_TABLE} SET sender_receipt_sha256 = ?, result_sha256 = ?, "
                    "disposition = ?, result_committed_at_ms = ? WHERE thread_id = ? AND receipt_id = ?",
                    (*proof, now_ms(), thread_id, receipt),
                )
            elif proof != (
                old["sender_receipt_sha256"],
                old["result_sha256"],
                old["disposition"],
            ):
                raise ValueError("closeout_evidence_conflict")
        elif old["result_committed_at_ms"] is None:
            raise ValueError("sender_and_result_evidence_required")
        return dict(read_closeout(ledger, thread_id, receipt))


def same_native_item(snapshot: dict, current: dict) -> bool:
    # Appending or consuming other items advances the thread-wide revision.
    return (
        snapshot["revision"] <= current["revision"]
        and (snapshot | {"revision": current["revision"]}) == current
    )


def conditional_delete(
    path: Path, snapshot: dict, deleted_at: int | None
) -> tuple[str, int | None]:
    thread_id, receipt = snapshot["thread_id"], snapshot["receipt_id"]
    with closing(connect(path, "rw")) as native, native:
        native.execute("BEGIN IMMEDIATE")
        if not native_schema_matches(native):
            raise ValueError("native_schema_unrecognized")
        item = native_item(native, thread_id, receipt)
        if item is None:
            return ("already_deleted" if deleted_at else "no_longer_pending"), None
        current, payload, _ = item
        if deleted_at or not same_native_item(snapshot, current):
            return "native_item_changed", current["revision"]
        row = native.execute(
            "DELETE FROM queued_items WHERE thread_id = ? AND id = ? AND payload_json = ? "
            "AND created_at_ms = ? AND updated_at_ms = ? AND EXISTS "
            "(SELECT 1 FROM queued_thread_revisions WHERE thread_id = ? AND revision = ?) "
            "RETURNING id",
            (
                thread_id,
                receipt,
                payload,
                snapshot["created_at_ms"],
                snapshot["updated_at_ms"],
                thread_id,
                current["revision"],
            ),
        ).fetchall()
        revision = native.execute(
            "SELECT revision FROM queued_thread_revisions WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()[0]
        if len(row) != 1 or revision <= current["revision"]:
            raise ValueError("native_delete_readback_failed")
    return "deleted", revision


def cmd_closeout(args: argparse.Namespace, thread_id: str) -> int:
    receipt = str(UUID(args.read_for_closeout or args.consume))
    require_active_codex(args.queue_db, thread_id)
    if args.read_for_closeout:
        print(json.dumps(observe_closeout(args, thread_id, receipt)))
        return 0
    record = commit_result(args, thread_id, receipt)
    require_active_codex(args.queue_db, thread_id)
    state, revision = conditional_delete(
        args.queue_db, json.loads(record["snapshot_json"]), record["deleted_at_ms"]
    )
    output = {
        "status": state,
        "receipt_id": receipt,
        "thread_id": thread_id,
        "native_revision": revision,
        "result_committed_at_ms": record["result_committed_at_ms"],
        "repeat_work": False,
    }
    if state == "deleted":
        try:
            with closing(connect(args.memory_db, "rw")) as ledger, ledger:
                start_closeout_ledger(ledger, args)
                ledger.execute(
                    f"UPDATE {CLOSEOUT_TABLE} SET deleted_at_ms = ? WHERE thread_id = ? AND receipt_id = ?",
                    (now_ms(), thread_id, receipt),
                )
        except (OSError, sqlite3.Error):
            output["delete_confirmation_stored"] = False
    print(json.dumps(output))
    return 2 if state == "native_item_changed" else 0


def closeout_requested(args: argparse.Namespace) -> bool:
    evidence = (args.result_evidence, args.result_evidence_sha256, args.disposition)
    sender = (args.sender_receipt, args.sender_receipt_sha256)
    if any(evidence + sender) and not args.consume:
        raise ValueError("closeout evidence requires --consume")
    if bool(sender[0]) != bool(sender[1]) or any(sender) and not all(evidence):
        raise ValueError(
            "manual sender receipt requires its hash and verified result evidence"
        )
    if any(evidence) and not all(evidence):
        raise ValueError("provide --result-evidence, its hash and --disposition")
    if args.read_for_closeout or args.consume:
        if any((args.show_content, args.no_trace, args.decide, args.superseded_by)):
            raise ValueError("closeout is a standalone native-inbox operation")
        return True
    return False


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
        closeout = closeout_requested(args)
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
    if closeout:
        try:
            return cmd_closeout(args, thread_id)
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as exc:
            print(
                json.dumps(
                    {
                        "status": "closeout_unavailable",
                        "error": str(exc)
                        if type(exc) is ValueError
                        else getattr(exc, "sqlite_errorname", type(exc).__name__),
                        "thread_id": thread_id,
                        "receipt_id": args.read_for_closeout or args.consume,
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
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--review-closeout",
        action="store_true",
        help="Review retention for this thread without changing either database.",
    )
    action.add_argument("--read-for-closeout", metavar="RECEIPT")
    action.add_argument("--consume", metavar="RECEIPT")
    parser.add_argument("--sender-receipt", type=Path)
    parser.add_argument("--sender-receipt-sha256")
    parser.add_argument("--result-evidence", type=Path)
    parser.add_argument("--result-evidence-sha256")
    parser.add_argument("--disposition", choices=("completed", "handed-off"))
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
