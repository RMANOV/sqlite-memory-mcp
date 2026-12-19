"""Offline reflection adapter for one reviewed task and one bounded decision window.

This module opens no database, registers no service, and issues no approvals.
The caller supplies a trusted maximum age and the exact independently expected
task ID. The server's existing per-task generation and revocation checks remain
authoritative. The pilot only adds restrictions for an isolated local consumer.
"""

from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
import sqlite3

import reflection_dao as dao
from reflection_apply import apply_run


def _utc_now():
    return datetime.now(timezone.utc)


def apply_reviewed_task(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    candidate_id: str,
    stream_id: str,
    max_age: timedelta,
) -> str:
    """Apply at most one matching task. The caller owns any outer transaction."""
    for name in (run_id, candidate_id, stream_id):
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise ValueError("invalid identifier")
    if not isinstance(max_age, timedelta) or max_age <= timedelta(0):
        raise ValueError("maximum age must be positive")

    # The savepoint acquires SQLite's writer lock before checking the binding
    # or the decision age. A competing reviewer cannot race the operation.
    with dao.candidate_write_transaction(conn, candidate_id):
        row = dao.get_candidate(conn, candidate_id)
        if not row or (row["run_id"], row["target_kind"], row["target_ref"]) != (
            run_id,
            "task",
            stream_id,
        ):
            return "binding_mismatch"
        if dao.has_apply_snapshot(conn, run_id, candidate_id):
            return "already_applied"
        if row["human_decision"] != "accept":
            return "decision_not_accepted"
        if row["apply_error"] is not None:
            return "candidate_requires_new_review"
        try:
            when = datetime.fromisoformat(row["decided_at"])
            elapsed = _utc_now() - when
        except (ValueError, TypeError, OverflowError):
            return "unknown_decision_time"
        if elapsed < timedelta(0):
            return "future_decision"
        if elapsed >= max_age:
            dao.record_apply_refusal(
                conn, candidate_id, "expired_review", "offline-pilot"
            )
            return "expired_review"

        result = apply_run(
            conn, run_id, candidate_ids=[candidate_id], applied_by="offline-pilot"
        )
        if result["failed"] or result["considered"] != 1:
            raise dao.ReflectionStateError("review could not be applied")
        if result["applied"] == 1 and not result["skipped"]:
            return "applied"
        if result["applied"] == 0 and len(result["skipped"]) == 1:
            return result["skipped"][0]["reason"]
        raise dao.ReflectionStateError("unexpected review result")


@dataclass(frozen=True)
class ScopedTask:
    """One result with the application scope and reviewed source revision."""

    stream_id: str
    candidate_id: str
    reviewed_state_sha256: str
    decided_at: str
    recipient: str
    reader: str
    room: str
    purpose: str


@dataclass(frozen=True)
class BatchReceipt:
    """Independent application evidence, never inferred from memory or results."""

    run_id: str
    expires_at: datetime
    items: tuple[ScopedTask, ...]


def _by_key(items: tuple[ScopedTask, ...]) -> dict[str, ScopedTask]:
    if not items:
        raise ValueError("empty batch")
    keyed = {}
    seen = set()
    for item in items:
        for field in fields(ScopedTask):
            value = getattr(item, field.name)
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError("missing or malformed binding")
        if item.stream_id in keyed or item.candidate_id in seen:
            raise ValueError("duplicate task or candidate")
        keyed[item.stream_id] = item
        seen.add(item.candidate_id)
    return keyed


def apply_scoped_batch(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    receipt: BatchReceipt | None,
    results: tuple[ScopedTask, ...],
    max_age: timedelta,
) -> str:
    """Apply one complete batch of local task edits or none.

    The caller must independently verify the receipt and supply current scope.
    Only task state and review decisions in this SQLite database are serialized.
    External documents, identity verification and delivery are out of scope.
    """
    if receipt is None or receipt.run_id != run_id:
        return "missing_receipt"
    try:
        by_key = _by_key(results)
        if by_key != _by_key(receipt.items):
            return "binding_mismatch"
    except ValueError:
        return "invalid_batch"

    # Take the writer lock before checking any mutable sources. Validate every
    # member, even the last, before the first task edit. Never match by position.
    with dao.candidate_write_transaction(
        conn, next(iter(by_key.values())).candidate_id
    ):
        if receipt.expires_at.tzinfo is None or _utc_now() >= receipt.expires_at:
            return "expired_receipt"
        candidates, total = dao.list_candidates(conn, run_id, limit=1000)
        if len(candidates) != total:
            return "incomplete_review"
        indexed = {row["candidate_id"]: row for row in candidates}
        for item in by_key.values():
            row = indexed.get(item.candidate_id)
            if (
                not row
                or row["target_kind"] != "task"
                or row["target_ref"] != item.stream_id
                or row["reviewed_state_sha256"] != item.reviewed_state_sha256
                or row["decided_at"] != item.decided_at
                or row["human_decision"] != "accept"
                or row["apply_error"] is not None
            ):
                return "review_mismatch"
            candidate = dao.get_candidate(conn, item.candidate_id)
            current = dao.task_review_state(conn, item.stream_id)
            if not current or candidate["reviewed_state"] != current:
                return "stale_review"

        for item in by_key.values():
            outcome = apply_reviewed_task(
                conn,
                run_id=run_id,
                candidate_id=item.candidate_id,
                stream_id=item.stream_id,
                max_age=max_age,
            )
            if outcome != "applied":
                # Raising out of the savepoint rolls back earlier rows,
                # including their events and apply snapshots.
                raise dao.ReflectionStateError(f"batch_refused: {outcome}")
        if _utc_now() >= receipt.expires_at:
            raise dao.ReflectionStateError("batch_refused: expired_receipt")
        return "applied"
