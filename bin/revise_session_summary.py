#!/usr/bin/env python3
"""Compare and replace only the summary of one closed SQLite Memory session."""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def summary_sha256(value: str | None) -> str:
    """Hash the JSON value in UTF-8 so SQL NULL differs from empty text."""
    wire = json.dumps(value, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(wire).hexdigest()


def revise_session_summary(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    expected_project: str,
    expected_summary_sha256: str,
    new_summary: str | None,
) -> dict[str, str]:
    """Apply the change on an idle connection under one SQLite writer lock."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        receipt = _revise_locked(
            conn, session_id, expected_project, expected_summary_sha256, new_summary
        )
        conn.execute("COMMIT")
        return receipt
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _revise_locked(
    conn, session_id, expected_project, expected_summary_sha256, new_summary
):
    row = conn.execute(
        "SELECT project, summary, ended_at FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    identity = {"session_id": session_id}
    if row is None:
        return {**identity, "status": "not_found"}

    project, current_summary, ended_at = row
    if project != expected_project:
        return {**identity, "status": "conflict"}
    if not ended_at:
        return {**identity, "status": "not_closed"}

    before_sha256 = summary_sha256(current_summary)
    if current_summary == new_summary:
        return {
            **identity,
            "status": "unchanged",
            "before_sha256": before_sha256,
            "after_sha256": before_sha256,
        }
    if before_sha256 != expected_summary_sha256.lower():
        return {**identity, "status": "conflict", "before_sha256": before_sha256}

    after_sha256 = summary_sha256(new_summary)
    conn.execute(
        "UPDATE sessions SET summary = ? WHERE session_id = ?",
        (new_summary, session_id),
    )
    return {
        **identity,
        "status": "updated",
        "before_sha256": before_sha256,
        "after_sha256": after_sha256,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Preimage is SHA-256 of json.dumps(current_summary, ensure_ascii=False).encode('utf-8'). "
            "For rollback supply the previous text or --set-null and use the postimage SHA as the preimage."
        ),
    )
    parser.add_argument(
        "--db", required=True, type=Path, help="existing local SQLite database"
    )
    parser.add_argument("--session-id", required=True, help="exact existing session ID")
    parser.add_argument("--project", required=True, help="exact stored project name")
    parser.add_argument(
        "--expect-sha256",
        required=True,
        help="preimage of the previously reviewed summary",
    )
    replacement = parser.add_mutually_exclusive_group(required=True)
    replacement.add_argument(
        "--summary-file", type=Path, help="UTF-8 text file, including an empty file"
    )
    replacement.add_argument("--set-null", action="store_true", help="restore SQL NULL")
    args = parser.parse_args()
    if not args.session_id or not args.project:
        parser.error("--session-id and --project must be nonempty")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", args.expect_sha256):
        parser.error("--expect-sha256 must be a SHA-256 hex digest")

    try:
        db_uri = args.db.resolve(strict=True).as_uri() + "?mode=rw"
        new_summary = (
            None if args.set_null else args.summary_file.read_bytes().decode("utf-8")
        )
        with closing(sqlite3.connect(db_uri, uri=True, isolation_level=None)) as conn:
            receipt = revise_session_summary(
                conn,
                session_id=args.session_id,
                expected_project=args.project,
                expected_summary_sha256=args.expect_sha256,
                new_summary=new_summary,
            )
    except (OSError, sqlite3.Error, UnicodeError) as error:
        print(f"revise-session-summary: {error}", file=sys.stderr)
        return 2

    print(json.dumps(receipt))
    return 0 if receipt["status"] in {"updated", "unchanged"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
