"""Controlled multi-process recovery on two synthetic catalog tasks."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import multiprocessing
import os
import sqlite3

import pytest

import reflection_dao as dao
from db_utils import apply_task_mutation, create_task_with_ledger, get_status_version
from schema import init_db
from tools import reflection_stream_pilot as pilot

TS = "2024-01-03T00:00:00+00:00"
WINDOW = timedelta(minutes=10)  # Test parameter only.


def connect(db):
    c = sqlite3.connect(db, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA synchronous=FULL")
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    return c


def act(conn, stream):
    return pilot.apply_reviewed_task(
        conn,
        run_id="batch",
        candidate_id="review-" + stream,
        stream_id=stream,
        max_age=WINDOW,
    )


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "catalog.db"
    init_db(str(path))
    with closing(connect(path)) as c:
        c.execute("BEGIN IMMEDIATE")
        run = dao.create_run(c, run_id="batch")
        dao.start_run(c, run)
        for key in ("A", "B"):
            create_task_with_ledger(c, key, "Catalog " + key, TS, due_date="2024-01-01")
            dao.add_candidate(
                c,
                run,
                candidate_type="stale_overdue_tasks",
                suggested_action="archive",
                target_kind="task",
                target_ref=key,
                evidence={"source": key},
                candidate_id="review-" + key,
            )
        dao.finish_run(c, run, "completed")
        for key in ("A", "B"):
            assert dao.decide_candidate(
                c, "review-" + key, "accept", "synthetic-reviewer"
            )
        c.commit()
    return path


def _writer(db, operation, commit, channel):
    with closing(connect(db)) as c:
        c.execute("BEGIN IMMEDIATE")
        if operation == "change":
            mutation = apply_task_mutation(
                c, "A", {"status": "in_progress"}, timestamp=TS
            )
            if mutation["updated"] != 1:
                raise RuntimeError("controlled task update failed")
        elif act(c, "B") != "applied":
            raise RuntimeError("controlled task action failed")
        channel.send("uncommitted")
        if not channel.poll(15) or channel.recv() != "exit":
            raise RuntimeError("parent did not finish its observation")
        if commit:
            c.commit()
        os._exit(71 if commit else 70)


def interrupted(db, operation, commit):
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe()
    child = ctx.Process(target=_writer, args=(db, operation, commit, writer))
    child.start()
    writer.close()
    try:
        assert reader.poll(15) and reader.recv() == "uncommitted"
        with closing(connect(db)) as c:
            assert [
                r[0] for r in c.execute("SELECT status FROM tasks ORDER BY id")
            ] == ["not_started", "not_started"]
            assert (
                c.execute("SELECT count(*) FROM reflection_apply_snapshots").fetchone()[
                    0
                ]
                == 0
            )
        reader.send("exit")
        child.join(15)
        assert child.exitcode == (71 if commit else 70)
    finally:
        reader.close()
        if child.is_alive():
            child.kill()
            child.join(5)


@pytest.mark.parametrize("publish_A", [False, True])
@pytest.mark.parametrize("publish_B", [False, True])
def test_stream_change_and_lost_acknowledgment(db, publish_A, publish_B):
    with closing(connect(db)) as c:
        first_A = get_status_version(c, "A")
        first_B = get_status_version(c, "B")
        old = dao.task_review_state(c, "A")["task"]
    interrupted(db, "change", publish_A)
    with closing(connect(db)) as c:
        assert get_status_version(c, "B") == first_B
        if publish_A:
            assert get_status_version(c, "A")[0] > first_A[0]
            assert dao.task_review_state(c, "A")["task"]["status"] == "in_progress"
            c.execute("BEGIN IMMEDIATE")
            assert (
                apply_task_mutation(c, "A", {"status": "not_started"}, timestamp=TS)[
                    "updated"
                ]
                == 1
            )
            c.commit()
        else:
            assert get_status_version(c, "A") == first_A
        # A value-only comparator accepts both, a global change stamp
        # rejects B on published changes. Both are incorrect on ABA.
        assert dao.task_review_state(c, "A")["task"] == old
        assert (get_status_version(c, "A") != first_A) is publish_A
        assert get_status_version(c, "B") == first_B
    interrupted(db, "apply", publish_B)
    with closing(connect(db)) as c:
        assert act(c, "B") == ("already_applied" if publish_B else "applied")
        assert act(c, "B") == "already_applied"
        assert act(c, "A") == ("stale_review" if publish_A else "applied")
    with closing(connect(db)) as c:
        assert act(c, "A") == (
            "candidate_requires_new_review" if publish_A else "already_applied"
        )
        targets = [
            r[0]
            for r in c.execute(
                "SELECT target_ref FROM reflection_apply_snapshots ORDER BY target_ref"
            )
        ]
        assert targets == (["B"] if publish_A else ["A", "B"])
        events = [
            r[0]
            for r in c.execute(
                "SELECT aggregate_id FROM memory_events "
                "WHERE tool_name='reflect_apply' AND field_name='status' ORDER BY aggregate_id"
            )
        ]
        assert events == targets
        actual = dict(c.execute("SELECT id,status FROM tasks"))
        assert actual == {
            "A": "not_started" if publish_A else "archived",
            "B": "archived",
        }
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not c.execute("PRAGMA foreign_key_check").fetchall()


def test_expiry_and_revocation_are_distinct(db, monkeypatch):
    with closing(connect(db)) as c:
        when = datetime.fromisoformat(dao.get_candidate(c, "review-A")["decided_at"])
        monkeypatch.setattr(pilot, "_utc_now", lambda: when + WINDOW)
        assert act(c, "A") == "expired_review"
        assert dao.decide_candidate(c, "review-B", "reject", "reviewer")
        assert act(c, "B") == "decision_not_accepted"
    with closing(connect(db)) as c:
        monkeypatch.setattr(pilot, "_utc_now", lambda: when)
        assert act(c, "A") == "candidate_requires_new_review"
        assert act(c, "B") == "decision_not_accepted"
        assert (
            c.execute("SELECT count(*) FROM reflection_apply_snapshots").fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    "bad", [None, "invalid", "2026-01-01", "2999-01-01T00:00:00+00:00"]
)
def test_missing_or_unusable_decision_clock(db, bad):
    with closing(connect(db)) as c:
        c.execute(
            "UPDATE reflection_candidates SET decided_at=? WHERE candidate_id='review-A'",
            (bad,),
        )
        assert act(c, "A") == (
            "future_decision"
            if bad and bad.startswith("2999")
            else "unknown_decision_time"
        )
        assert act(c, "B") == "applied"


def test_binding_and_last_valid_instant(db, monkeypatch):
    with closing(connect(db)) as c:

        def apply(key, run, age):
            return pilot.apply_reviewed_task(
                c, run_id=run, candidate_id="review-A", stream_id=key, max_age=age
            )

        assert apply("B", "batch", WINDOW) == "binding_mismatch"
        assert apply("A", "other-batch", WINDOW) == "binding_mismatch"
        for key in ("", None, " A"):
            with pytest.raises(ValueError):
                apply(key, "batch", WINDOW)
        with pytest.raises(ValueError):
            apply("A", "batch", timedelta(0))
        when = datetime.fromisoformat(dao.get_candidate(c, "review-A")["decided_at"])
        assert when.tzinfo == timezone.utc
        monkeypatch.setattr(
            pilot, "_utc_now", lambda: when + WINDOW - timedelta(microseconds=1)
        )
        assert act(c, "A") == "applied"


def reviewed(c):
    rows, _ = dao.list_candidates(c, "batch")
    items = tuple(
        pilot.ScopedTask(
            row["target_ref"],
            row["candidate_id"],
            row["reviewed_state_sha256"],
            row["decided_at"],
            "catalog",
            "reader",
            "desk",
            "proofread",
        )
        for row in sorted(rows, key=lambda x: x["target_ref"])
    )
    return pilot.BatchReceipt("batch", pilot._utc_now() + WINDOW, items)


def apply_batch(c, receipt, results):
    return pilot.apply_scoped_batch(
        c, run_id="batch", receipt=receipt, results=results, max_age=WINDOW
    )


def untouched(c):
    assert dict(c.execute("SELECT id,status FROM tasks")) == {
        "A": "not_started",
        "B": "not_started",
    }
    assert not c.execute("SELECT 1 FROM reflection_apply_snapshots").fetchone()
    assert not c.execute(
        "SELECT 1 FROM memory_events WHERE tool_name='reflect_apply'"
    ).fetchone()


def test_independent_receipt_and_complete_key_set(db, monkeypatch):
    with closing(connect(db)) as c:
        receipt = reviewed(c)
        a, b = receipt.items
        assert apply_batch(c, None, (a, b)) == "missing_receipt"
        for results in [
            (),
            (a,),
            (a, a),
            (a, b, b),
            (b, replace(a, stream_id="")),
            (a, replace(b, candidate_id=a.candidate_id)),
        ]:
            assert apply_batch(c, receipt, results) != "applied"
        for field in (
            "stream_id",
            "recipient",
            "reader",
            "room",
            "purpose",
            "reviewed_state_sha256",
        ):
            assert (
                apply_batch(c, receipt, (a, replace(b, **{field: "other"})))
                == "binding_mismatch"
            )
        assert (
            apply_batch(
                c, receipt, (replace(a, stream_id="B"), replace(b, stream_id="A"))
            )
            == "binding_mismatch"
        )
        monkeypatch.setattr(pilot, "_utc_now", lambda: receipt.expires_at)
        assert apply_batch(c, receipt, (a, b)) == "expired_receipt"
        untouched(c)


def test_scoped_reorder_and_replay(db):
    with closing(connect(db)) as c:
        receipt = reviewed(c)
        backwards = tuple(reversed(receipt.items))
        assert apply_batch(c, receipt, backwards) == "applied"
    with closing(connect(db)) as c:
        assert apply_batch(c, receipt, backwards) != "applied"
        assert (
            c.execute("SELECT count(*) FROM reflection_apply_snapshots").fetchone()[0]
            == 2
        )
        assert dict(c.execute("SELECT id,status FROM tasks")) == {
            "A": "archived",
            "B": "archived",
        }


def test_scoped_writer_sees_changed_revision_before_any_effect(db):
    with closing(connect(db)) as c, closing(connect(db)) as other:
        receipt = reviewed(c)
        other.execute("BEGIN IMMEDIATE")
        apply_task_mutation(other, "B", {"description": "1375 cents"}, timestamp=TS)
        other.commit()
        assert apply_batch(c, receipt, receipt.items) == "stale_review"
        untouched(c)
        assert act(c, "A") == "applied"


def test_scoped_changed_review_and_old_receipt_do_not_mix(db):
    with closing(connect(db)) as c:
        receipt = reviewed(c)
        c.execute(
            "UPDATE reflection_candidates SET decided_at=? WHERE candidate_id='review-B'",
            (TS,),
        )
        assert apply_batch(c, receipt, receipt.items) == "review_mismatch"
        untouched(c)


def test_scoped_failure_does_not_commit_earlier_row_or_outer_edits(db):
    with closing(connect(db)) as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""CREATE TEMP TRIGGER stop_b BEFORE UPDATE OF status ON tasks
          WHEN old.id='B' BEGIN SELECT RAISE(ABORT,'simulated failure'); END""")
        receipt = reviewed(c)
        with pytest.raises(dao.ReflectionStateError):
            apply_batch(c, receipt, receipt.items)
        assert c.in_transaction
        untouched(c)
        c.rollback()
    with closing(connect(db)) as c:
        untouched(c)


def test_scoped_agreement_between_inputs_does_not_replace_database_check(db):
    with closing(connect(db)) as c:
        receipt = reviewed(c)
        a, b = receipt.items
        bad = replace(receipt, items=(a, replace(b, reviewed_state_sha256="a" * 64)))
        assert apply_batch(c, bad, bad.items) == "review_mismatch"
        untouched(c)


def test_scoped_deadline_crossed_mid_batch_rolls_back(db, monkeypatch):
    with closing(connect(db)) as c:
        receipt = reviewed(c)
        ticks = iter([pilot._utc_now()] * 3 + [receipt.expires_at])
        monkeypatch.setattr(pilot, "_utc_now", lambda: next(ticks))
        with pytest.raises(dao.ReflectionStateError, match="expired_receipt"):
            apply_batch(c, receipt, receipt.items)
        untouched(c)
