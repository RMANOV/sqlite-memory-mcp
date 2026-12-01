"""Exercise the normal operator entry against isolated native and memory DBs."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from uuid import UUID


ENTRY = Path(__file__).resolve().parents[1] / "bin" / "debate_ops.py"
THREAD = str(UUID(int=100))
OTHER = str(UUID(int=200))


def receipt(number):
    return str(UUID(int=number))


def test_native_inbox_roundtrip(tmp_path):
    native = tmp_path / "queue_1.sqlite"
    memory = tmp_path / "memory.db"
    private = "Synthetic private input; must never appear in the ledger."
    envelope = json.dumps({"UserInput": {"content": [{"type": "text", "text": private}], "client_id": None}})
    with sqlite3.connect(native) as db:
        db.execute("""CREATE TABLE queued_items (
            id TEXT PRIMARY KEY NOT NULL, thread_id TEXT NOT NULL, payload_json TEXT NOT NULL,
            queue_order INTEGER NOT NULL, created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL
        )""")
        db.execute("CREATE UNIQUE INDEX queued_items_thread_order_idx ON queued_items(thread_id, queue_order)")
        db.execute("INSERT INTO queued_items VALUES (?, ?, ?, 0, 1000, 1000)", (receipt(9), OTHER, envelope))
    with sqlite3.connect(memory) as db:
        db.execute("CREATE TABLE original_debate_state(value TEXT)")
        db.execute("INSERT INTO original_debate_state VALUES ('keep')")

    env = dict(os.environ, CODEX_THREAD_ID=THREAD, SQLITE_MEMORY_DB=str(memory))

    def invoke(*args):
        proc = subprocess.run([sys.executable, str(ENTRY), "native-inbox", "--queue-db", str(native), *args],
                              env=env, check=True, text=True, capture_output=True, timeout=5)
        return json.loads(proc.stdout)

    def add(number, position, sent):
        with sqlite3.connect(native) as db:
            db.execute("INSERT INTO queued_items VALUES (?, ?, ?, ?, ?, ?)",
                       (receipt(number), THREAD, envelope, position, sent, sent))

    def items(result):
        return [row["receipt_id"] for row in result["items"]]

    original = memory.read_bytes()
    empty = invoke()
    assert (empty["unread"], empty["trace"]["status"]) == (0, "empty")
    assert memory.read_bytes() == original

    add(1, 0, 1000)
    one = invoke()
    assert items(one) == [receipt(1)]
    assert one["trace"]["new_receipts"] == 1
    once = one["items"][0]["trace"]["first_observed_at_ms"]
    add(2, 1, 2000)
    two = invoke()
    assert two["order"] == "native" and items(two) == [receipt(1), receipt(2)]
    add(3, 2, 2000)
    three = invoke()
    assert three["order"] == "sent_desc" and items(three) == [receipt(2), receipt(3), receipt(1)]
    add(4, 3, 999)
    four = invoke("--show-content")
    assert four["order"] == "sent_desc"
    assert items(four) == [receipt(x) for x in (2, 3, 1, 4)]
    assert four["items"][0]["content"][0]["text"] == private
    assert four["items"][0]["age_ms"] == four["checked_at_ms"] - 2000

    assert invoke("--decide", receipt(1), "retain")["trace"]["decision"] == "recorded"
    assert invoke("--decide", receipt(4), "superseded", "--superseded-by", receipt(9))["trace"]["decision"] == "replacement_unverified"
    replace = ("--decide", receipt(4), "superseded", "--superseded-by", receipt(2))
    assert invoke(*replace)["trace"]["decision"] == "recorded"
    repeated = invoke(*replace)
    assert repeated["trace"] == {"status": "ok", "new_receipts": 0, "decision": "unchanged"}
    assert repeated["items"][2]["trace"]["first_observed_at_ms"] == once
    assert repeated["items"][2]["trace"]["decision"] == "retain"
    assert all("content" not in row for row in repeated["items"])

    with sqlite3.connect(memory) as db:
        assert db.execute("SELECT count(*) FROM debate_native_inbox_receipts").fetchone()[0] == 4
        assert db.execute("SELECT * FROM original_debate_state").fetchall() == [("keep",)]
        assert private not in "\n".join(db.iterdump())
        db.execute("BEGIN IMMEDIATE")
        locked = invoke()
        assert items(locked) == items(four)
        assert locked["trace"] == {"status": "unavailable", "error": "SQLITE_BUSY"}
    missing = tmp_path / "missing.db"
    degraded = invoke("--memory-db", str(missing))
    assert items(degraded) == items(four) and degraded["trace"]["status"] == "unavailable"
    assert not missing.exists()
    native_preimage = native.read_bytes()
    alias = invoke("--memory-db", str(native))
    assert items(alias) == items(four)
    assert alias["trace"] == {"status": "unavailable", "error": "native_queue_is_read_only"}
    assert native.read_bytes() == native_preimage

    with sqlite3.connect(native) as db:
        db.execute("DELETE FROM queued_items WHERE thread_id=?", (THREAD,))
    after_consumption = invoke(*replace)
    assert after_consumption["unread"] == 0
    assert after_consumption["trace"]["decision"] == "unchanged"
