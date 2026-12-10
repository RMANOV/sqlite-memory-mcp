"""Verify exact-row closeout and recovery through the native-inbox CLI."""

import json
import sqlite3
import sys
from types import SimpleNamespace
from uuid import UUID

import pytest

import debate_native_inbox as inbox
from debate_ops import main


THREAD = str(UUID(int=100))
OTHER = str(UUID(int=101))
SERVICE = str(UUID(int=200))
HUMAN = str(UUID(int=201))
CLIENT = str(UUID(int=300))


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ("0.172.0", True),
        ("0.173.0", True),
        ("0.173.0-dev", False),
        ("0.174.0", False),
        ("0.175.0", True),
        ("0.175.0-dev", False),
        ("0.176.0", False),
    ],
)
def test_active_windows_runtime_version_is_explicit(
    monkeypatch, tmp_path, version, supported
):
    queue = tmp_path / "queue_1.sqlite"
    queue.touch()
    shell = SimpleNamespace(
        name=lambda: "pwsh.exe",
        environ=lambda: {"CODEX_THREAD_ID": THREAD, "CODEX_VERSION": version},
    )
    codex = SimpleNamespace(
        name=lambda: "codex.exe", environ=lambda: {"CODEX_HOME": str(tmp_path)}
    )
    process = SimpleNamespace(parents=lambda: [shell, codex])
    monkeypatch.setitem(
        sys.modules, "psutil", SimpleNamespace(Process=lambda: process, Error=OSError)
    )
    monkeypatch.setattr(inbox, "os", SimpleNamespace(name="nt"))

    if supported:
        inbox.require_active_codex(queue, THREAD)
    else:
        with pytest.raises(ValueError, match="active_codex_runtime_unverified"):
            inbox.require_active_codex(queue, THREAD)


@pytest.fixture
def operator(tmp_path, monkeypatch, capsys):
    queue = tmp_path / "queue_1.sqlite"
    memory = tmp_path / "memory.db"
    proof = tmp_path / "native-service-receipts" / THREAD / f"{SERVICE}.json"
    proof.parent.mkdir(parents=True)
    with sqlite3.connect(queue) as db:
        db.executescript("""
            CREATE TABLE queued_items (
                id TEXT PRIMARY KEY NOT NULL, thread_id TEXT NOT NULL, payload_json TEXT NOT NULL,
                queue_order INTEGER NOT NULL, created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL
            );
            CREATE TABLE queued_thread_revisions (
                revision INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL UNIQUE
            );
            CREATE TRIGGER queued_items_revision_after_delete
            AFTER DELETE ON queued_items
            BEGIN
                UPDATE queued_thread_revisions SET revision = revision + 1
                WHERE thread_id = OLD.thread_id;
            END;
        """)
        db.execute(
            "INSERT INTO queued_thread_revisions(thread_id) VALUES (?)", (THREAD,)
        )
        for order, receipt, body in [
            (0, SERVICE, "private service work"),
            (1, HUMAN, "user input"),
        ]:
            content = [{"type": "text", "text": body, "text_elements": []}]
            payload = json.dumps(
                {"UserInput": {"content": content, "client_id": CLIENT}}
            )
            db.execute(
                "INSERT INTO queued_items VALUES (?, ?, ?, ?, 1, 1)",
                (receipt, THREAD, payload, order),
            )
            if receipt == SERVICE:
                proof.write_bytes(
                    inbox.json_bytes(
                        {
                            "thread_id": THREAD,
                            "receipt_id": receipt,
                            "input_sha256": inbox.sha256(inbox.json_bytes(content)),
                        }
                    )
                )
    with sqlite3.connect(memory):
        pass
    result = tmp_path / "validated-result.txt"
    result.write_bytes(b"durable synthetic workflow result")
    evidence = (
        "--result-evidence",
        str(result),
        "--result-evidence-sha256",
        inbox.sha256(result.read_bytes()),
        "--disposition",
        "completed",
    )
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    monkeypatch.setattr(inbox, "require_active_codex", lambda *args: None)
    # A separate native app-server test verifies the exact production fingerprint.
    monkeypatch.setattr(inbox, "native_schema_matches", lambda db: True)

    def invoke(*args):
        code = main(
            [
                "native-inbox",
                "--queue-db",
                str(queue),
                "--memory-db",
                str(memory),
                *args,
            ]
        )
        return code, json.loads(capsys.readouterr().out)

    return queue, memory, evidence, invoke


def test_removal_is_durable_exact_and_idempotent(operator, monkeypatch):
    queue, memory, evidence, invoke = operator
    assert (
        invoke("--consume", SERVICE, *evidence)[1]["error"]
        == "read_for_closeout_required"
    )
    assert invoke("--decide", SERVICE, "act")[1]["trace"]["decision"] == "recorded"
    assert (
        invoke("--consume", SERVICE, *evidence)[1]["error"]
        == "read_for_closeout_required"
    )
    assert invoke("--read-for-closeout", HUMAN)[0] == 0
    assert (
        invoke("--consume", HUMAN, *evidence)[1]["error"]
        == "trusted_sender_receipt_missing"
    )
    read = invoke("--read-for-closeout", SERVICE)[1]
    assert read["client_message_id"] == CLIENT

    delete = inbox.conditional_delete

    def crash_before_native_write(*_):
        raise sqlite3.OperationalError("simulated crash after result commit")

    monkeypatch.setattr(inbox, "conditional_delete", crash_before_native_write)
    assert invoke("--consume", SERVICE, *evidence)[0] == 2
    with sqlite3.connect(memory) as db:
        row = db.execute(
            f"SELECT * FROM {inbox.CLOSEOUT_TABLE} WHERE receipt_id = ?", (SERVICE,)
        ).fetchone()
        assert row[6] == "completed" and row[7] > 0 and row[8] is None
        assert "private service work" not in repr(row)
    with sqlite3.connect(queue) as db:
        assert db.execute("SELECT COUNT(*) FROM queued_items").fetchone()[0] == 2

    monkeypatch.setattr(inbox, "conditional_delete", delete)
    deleted = invoke("--consume", SERVICE)[1]
    assert (deleted["status"], deleted["native_revision"], deleted["repeat_work"]) == (
        "deleted",
        read["revision"] + 1,
        False,
    )
    assert invoke("--consume", SERVICE)[1]["status"] == "already_deleted"
    with sqlite3.connect(queue) as db:
        assert db.execute("SELECT id FROM queued_items").fetchall() == [(HUMAN,)]


def test_changed_naturally_removed_and_foreign_input(operator, monkeypatch):
    queue, _, evidence, invoke = operator
    assert invoke("--read-for-closeout", SERVICE)[0] == 0
    monkeypatch.setenv("CODEX_THREAD_ID", OTHER)
    assert (
        invoke("--consume", SERVICE, *evidence)[1]["error"]
        == "read_for_closeout_required"
    )
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    with sqlite3.connect(queue) as db:
        db.execute(
            "UPDATE queued_items SET payload_json = replace(payload_json, 'private', 'edited'), "
            "updated_at_ms = updated_at_ms + 1 WHERE id = ?",
            (SERVICE,),
        )
    assert invoke("--consume", SERVICE, *evidence)[1]["status"] == "native_item_changed"
    assert (
        invoke("--read-for-closeout", SERVICE)[1]["error"]
        == "receipt_changed_since_read"
    )
    with sqlite3.connect(queue) as db:
        assert db.execute(
            "SELECT id FROM queued_items ORDER BY queue_order"
        ).fetchall() == [
            (SERVICE,),
            (HUMAN,),
        ]
        db.execute("DELETE FROM queued_items WHERE id = ?", (SERVICE,))
    absent = invoke("--consume", SERVICE)[1]
    assert (absent["status"], absent["repeat_work"]) == ("no_longer_pending", False)
    monkeypatch.setattr(inbox, "native_schema_matches", lambda db: False)
    assert (
        invoke("--read-for-closeout", HUMAN)[1]["error"] == "native_schema_unrecognized"
    )


def test_unrelated_arrival_and_first_closeout_preserve_other_reads(operator, tmp_path):
    queue, _, evidence, invoke = operator
    before = invoke("--read-for-closeout", SERVICE)[1]["revision"]
    second = str(UUID(int=202))
    content = [{"type": "text", "text": "second service work", "text_elements": []}]
    payload = json.dumps({"UserInput": {"content": content, "client_id": CLIENT}})
    with sqlite3.connect(queue) as db:
        db.execute(
            "INSERT INTO queued_items VALUES (?, ?, ?, 2, 1, 1)",
            (second, THREAD, payload),
        )
        db.execute(
            "UPDATE queued_thread_revisions SET revision = revision + 1 WHERE thread_id = ?",
            (THREAD,),
        )
    proof = tmp_path / "native-service-receipts" / THREAD / f"{second}.json"
    proof.write_bytes(
        inbox.json_bytes(
            {
                "thread_id": THREAD,
                "receipt_id": second,
                "input_sha256": inbox.sha256(inbox.json_bytes(content)),
            }
        )
    )
    second_read = invoke("--read-for-closeout", second)[1]
    assert second_read["revision"] == before + 1
    first_delete = invoke("--consume", SERVICE, *evidence)[1]
    assert (first_delete["status"], first_delete["native_revision"]) == (
        "deleted",
        before + 2,
    )
    second_delete = invoke("--consume", second, *evidence)[1]
    assert (second_delete["status"], second_delete["native_revision"]) == (
        "deleted",
        before + 3,
    )
    with sqlite3.connect(queue) as db:
        assert db.execute("SELECT id FROM queued_items").fetchall() == [(HUMAN,)]
