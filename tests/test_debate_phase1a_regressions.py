"""Phase 1A regression gate — narrow assertions for the four internal refactors.

Scope is deliberately tight. Each test guards exactly one property that the
Phase 1A change could plausibly break, per ADVOCATE verdict c4065439a6ed:

  1. Z SUFFIX          — post_message must still stamp an ISO_UTC_RE-valid
                         timestamp after the always-true guard was removed.
  2. FIRST-OCCURRENCE  — _dedupe_preserve_order must keep the FIRST occurrence
                         and the original order after the dict.fromkeys rewrite.
  3. line / body SHAPE — the wire keys `line` and `body` must still be present
                         in the read DAO payloads. They have live consumers in
                         task_tray.py (:2497 line, :2501 body, :2566 body as
                         snippet fallback, :2572 body in copy payload), so
                         removing them is a UI contract regression, not an
                         optimisation. [1.2]/[1.3] are on HOLD for that reason;
                         this test exists so a future attempt fails loudly.

Run: pytest tests/test_debate_phase1a_regressions.py -q
"""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import debate  # noqa: E402
import db_utils  # noqa: E402
from schema import init_db  # noqa: E402

TOPIC = "PHASE1A_FIXTURE"


@pytest.fixture
def db(tmp_path):
    """A seeded fixture DB: one topic, two messages (a Q and its A).

    roles_json holds a list of DICTS ({"role": ...}), not bare strings —
    debate.role_in_debate() reads ``r.get("role")`` (debate.py:591).
    """
    path = str(tmp_path / "memory.db")
    init_db(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO debates (topic_id, title, roles_json, state, created_at, "
        "created_by_role) VALUES (?, ?, ?, 'ACTIVE', '2026-08-27T00:00:00Z', "
        "'ADVOCATE')",
        (TOPIC, "phase 1a fixture", '[{"role": "ADVOCATE"}, {"role": "EXECUTOR_4"}]'),
    )
    for msg_id, kind, body, reply_to in (
        ("aaaa1111", "Q", "phase1a fixture question body", None),
        ("bbbb2222", "A", "phase1a fixture answer body", "aaaa1111"),
    ):
        conn.execute(
            "INSERT INTO debate_messages (msg_id, topic_id, role, ts, priority, "
            "kind, reply_to, body, created_at) VALUES (?, ?, 'ADVOCATE', "
            "'2026-08-27T01:00:00Z', 'H', ?, ?, ?, '2026-08-27T01:00:00Z')",
            (msg_id, TOPIC, kind, reply_to, body),
        )
    conn.commit()
    conn.close()
    return path


# ── 1 · Z suffix ──────────────────────────────────────────────────────────


def test_now_iso_needs_normalising_so_the_removed_guard_was_dead():
    """The guard removed in [1.1] was always true — pin that fact."""
    raw = db_utils.now_iso()
    assert not debate.ISO_UTC_RE.fullmatch(raw), (
        "now_iso() unexpectedly returns Z-form; the [1.1] rewrite assumed "
        "offset form. Re-check debate.py before trusting this refactor."
    )


def test_posted_message_ts_is_iso_utc_z(db):
    """post_message must still produce a Z-suffixed, ISO_UTC_RE-valid ts."""
    with db_utils.get_conn(db) as conn:
        res = debate.post_message(
            conn,
            topic_id=TOPIC,
            role="EXECUTOR_4",
            priority="H",
            kind="STATUS",
            body="phase 1a z-suffix probe",
        )
    ts = res["ts"]
    assert ts.endswith("Z"), f"ts must end with Z, got {ts!r}"
    assert "+00:00" not in ts, f"offset form leaked into ts: {ts!r}"
    assert debate.ISO_UTC_RE.fullmatch(ts), f"ts fails ISO_UTC_RE: {ts!r}"


# ── 2 · first-occurrence dedupe ────────────────────────────────────────────


@pytest.mark.parametrize(
    "items,expected",
    [
        (["b", "a", "b", "c", "a"], ["b", "a", "c"]),  # first wins, order kept
        (["x", "x", "x"], ["x"]),  # all duplicates
        ([], []),  # empty
        (["only"], ["only"]),  # single
        (["a", "b", "c"], ["a", "b", "c"]),  # already unique
    ],
)
def test_dedupe_keeps_first_occurrence_and_order(items, expected):
    assert debate._dedupe_preserve_order(items) == expected


def test_dedupe_returns_a_new_list_not_the_input():
    src = ["a", "b"]
    out = debate._dedupe_preserve_order(src)
    assert out == src and out is not src, "must not alias or mutate the caller's list"


# ── 3 · line / body wire shape (guards the HOLD on [1.2]/[1.3]) ───────────


def _dao(db_path):
    from debate_read_dao import DebateReadDAO

    return DebateReadDAO(db_path)


def test_topic_thread_still_carries_line_and_body(db):
    """task_tray.py:2497 renders `line`; :2501 copies `body`."""
    msgs = _dao(db).topic_thread(TOPIC).get("messages") or []
    assert msgs, "fixture produced no thread messages"
    for m in msgs:
        assert "line" in m, "wire key `line` disappeared — task_tray.py:2497 breaks"
        assert "body" in m, "wire key `body` disappeared — task_tray.py:2501 breaks"
    assert any(m["body"] for m in msgs), "`body` present but empty for every row"


def test_board_search_debate_hits_still_carry_body(db):
    """task_tray.py:2566 falls back to `body` when `snippet` is empty; :2572 copies it."""
    hits = _dao(db).board_search("phase1a").get("debate") or []
    if not hits:
        pytest.skip("board_search returned no debate hits in this fixture")
    for h in hits:
        assert "body" in h, "wire key `body` disappeared — task_tray.py:2566/2572 break"
