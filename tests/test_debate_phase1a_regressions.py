"""Phase 1A regression gate — narrow assertions for the four internal refactors.

Scope is deliberately tight. Each test guards exactly one property the Phase 1A
change could plausibly break, per ADVOCATE verdict c4065439a6ed:

  1. Z SUFFIX          — post_message must still stamp an ISO_UTC_RE-valid
                         timestamp after the always-true guard was removed.
  2. FIRST-OCCURRENCE  — _dedupe_preserve_order must keep the FIRST occurrence
                         and the original order after the dict.fromkeys rewrite.
  3. line / body SHAPE — the `line` and `body` wire keys must survive in every
                         read-DAO code path the tray consumes. This does not
                         test Phase 1A; it is a tripwire for [1.2]/[1.3], which
                         are on HOLD because the tray consumes those keys.

Live consumer map (task_tray.py), verified verbatim:

    tray call site        tray render         DAO producer          DAO lines
    ------------------    -----------------   -------------------   ----------
    :2295 board_search    :2566 snippet|body  board_search          825, 826
                          :2572 body
    :2298 .recent()       :2360 line          recent                598, 599
                          :2364 body
    :2300 waiting_a       :2386 line          waiting_section_a     316/317 L1
                          :2390 body                                381/382 L2
                                                                    412/413 L3
    :2311 topic_thread    :2497 line          topic_thread          730, 731
                          :2501 body

board_search is the one producer with no `line`: the tray uses
``r.get('snippet', '') or r.get('body', '')`` there, i.e. `body` is the
FALLBACK and an empty snippet makes it load-bearing, not decorative.

WHY THE FIXTURE LOOKS OVER-BUILT
--------------------------------
waiting_section_a() has three mutually exclusive layers, and which one fires
is decided by the DATA, not by an argument:

  L1 :316/317  addressed mode — fires when ANY message has a `human-*`
               recipient; then only addressed rows qualify.
  L2 :381/382  live-await — same rows, but qualified by _A_OP_AWAIT language
               in the body. Starts with `continue  # dedup vs layer 1`, so a
               row already taken by L1 can never reach it.
  L3 :412/413  typed packet — needs an open row in debate_human_packets.

Because L1's mode flips on the mere existence of a `human-*` recipient
(:277 ``if have_human_data``), a fixture without one makes L1 swallow the
regex case and leaves L2 permanently dead. A single simple message therefore
covers ONE layer and silently leaves four key sites unguarded. The fixture
seeds one row per layer so all three are live at once.

MUTATION PROOF
--------------
Each of the 14 mutations below turns this file red; that is what makes green
here a claim rather than a formality:

  reverting [1.1] · reverting [1.4] · deleting `line` or `body` at any of
  :316 :317 :381 :382 :412 :413 :598 :599 :730 :731, or `snippet`/`body` at
  :825 :826.

Run: pytest tests/test_debate_phase1a_regressions.py -q
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import debate  # noqa: E402
import db_utils  # noqa: E402
from schema import init_db  # noqa: E402

TOPIC = "PHASE1A_FIXTURE"

# Frozen "now". recent() filters on ts >= now - hours*3600 and
# waiting_section_a() drops anything older than 21 days, so a live clock would
# make this file start failing on its own a day after it was written.
FROZEN_NOW = datetime(2026, 8, 27, 12, 0, 0, tzinfo=timezone.utc)
FIXTURE_TS = "2026-08-27T11:00:00Z"

# msg_id, kind, role, body, reply_to.
#
# Every body string below is load-bearing, not decorative — see the module
# docstring. In particular "pending operator" must stay a PHRASE: _A_OP_AWAIT
# (debate_read_dao.py:41-49) matches `pending\s+operator`, so trimming it to
# "... - pending" silently empties layer 2. Do not "tidy" these strings.
FIXTURE_ROWS = (
    # plain thread pair — topic_thread + board_search
    ("aaaa1111", "Q", "ADVOCATE", "phase1a fixture question body", None),
    ("bbbb2222", "A", "EXECUTOR_4", "phase1a fixture answer body", "aaaa1111"),
    # DECISION — recent() (its default kinds are DECISION/STATE/STATUS)
    ("cccc3333", "DECISION", "ADVOCATE", "phase1a fixture decision body", None),
    # waiting_section_a layer 1 — carries the human-* recipient seeded below
    ("dddd4444", "Q", "ADVOCATE", "phase1a addressed question for the operator", None),
    # waiting_section_a layer 2 — qualifies by _A_OP_AWAIT language only
    (
        "eeee5555",
        "Q",
        "ADVOCATE",
        "phase1a regex question - pending operator input",
        None,
    ),
    # waiting_section_a layer 3 — has the open debate_human_packets row below
    ("ffff6666", "Q", "ADVOCATE", "phase1a packet question body", None),
)

# The three `fwd` markers waiting_section_a stamps, one per layer. Asserting on
# these is what proves all three code paths ran — without it the test passes
# while four key sites go unguarded.
FWD_LAYER1 = "адресиран до оператора (human-)"
FWD_LAYER2 = "live-await: pending operator"
FWD_LAYER3 = "typed ESCALATE packet"


@pytest.fixture
def db(tmp_path):
    """A seeded fixture DB: one topic, six messages, one recipient, one packet.

    roles_json holds a list of DICTS ({"role": ...}), not bare strings —
    debate.role_in_debate() reads ``r.get("role")`` (debate.py:591).
    """
    path = str(tmp_path / "memory.db")
    init_db(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO debates (topic_id, title, roles_json, state, created_at, "
        "created_by_role) VALUES (?, ?, ?, 'ACTIVE', ?, 'ADVOCATE')",
        (
            TOPIC,
            "phase 1a fixture",
            '[{"role": "ADVOCATE"}, {"role": "EXECUTOR_4"}]',
            FIXTURE_TS,
        ),
    )
    for msg_id, kind, role, body, reply_to in FIXTURE_ROWS:
        conn.execute(
            "INSERT INTO debate_messages (msg_id, topic_id, role, ts, priority, "
            "kind, reply_to, body, created_at) VALUES (?, ?, ?, ?, 'H', ?, ?, ?, ?)",
            (msg_id, TOPIC, role, FIXTURE_TS, kind, reply_to, body, FIXTURE_TS),
        )
    # Flips waiting_section_a layer 1 into addressed mode (:277 have_human_data).
    # recipient_mode is CHECK-constrained to ('normal', 'diagnostic') by schema.
    conn.execute(
        "INSERT INTO debate_message_recipients (msg_id, recipient, recipient_mode) "
        "VALUES ('dddd4444', 'human-operator', 'normal')"
    )
    # Feeds waiting_section_a layer 3 (:394 debate_human_packets, state='open').
    conn.execute(
        "INSERT INTO debate_human_packets (topic_id, protocol_generation, msg_id, "
        "state, exact_human_action, payload_json, created_at) VALUES (?, 1, "
        "'ffff6666', 'open', 'phase1a exact human action line', '{}', ?)",
        (TOPIC, FIXTURE_TS),
    )
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def dao(db):
    from debate_read_dao import DebateReadDAO

    return DebateReadDAO(db, clock=lambda: FROZEN_NOW)


# -- 1 . Z suffix ([1.1]) --------------------------------------------------


def test_now_iso_needs_normalising_so_the_removed_guard_was_dead():
    """The guard removed in [1.1] was always true — pin the reason, not just
    the result. If now_iso() ever switches to Z-form, this fails and tells the
    next reader that [1.1]'s premise no longer holds."""
    raw = db_utils.now_iso()
    assert not debate.ISO_UTC_RE.fullmatch(raw), (
        "now_iso() unexpectedly returns Z-form; the [1.1] rewrite assumed "
        "offset form. Re-check debate.py before trusting that refactor."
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


# -- 2 . first-occurrence dedupe ([1.4]) ----------------------------------


@pytest.mark.parametrize(
    "items,expected",
    [
        (["b", "a", "b", "c", "a"], ["b", "a", "c"]),  # first wins, order kept
        (["x", "x", "x"], ["x"]),  # all duplicates
        ([], []),  # empty
        (["only"], ["only"]),  # single
        (["a", "b", "c"], ["a", "b", "c"]),  # already unique
        (["z", "y", "x"], ["z", "y", "x"]),  # reverse-sorted input
    ],
)
def test_dedupe_keeps_first_occurrence_and_order(items, expected):
    assert debate._dedupe_preserve_order(items) == expected


def test_dedupe_returns_a_new_list_not_the_input():
    src = ["a", "b"]
    out = debate._dedupe_preserve_order(src)
    assert out == src and out is not src, "must not alias or mutate the caller's list"


# -- 3 . line / body wire shape — guards the HOLD on [1.2]/[1.3] ---------
#
# One test per tray-consumed producer. Each asserts non-empty results FIRST:
# a producer that returned nothing would make the key assertions vacuously
# true, which is how a shape gate silently stops guarding anything.


def test_recent_carries_line_and_body(dao):
    """Feeds task_tray.py:2360 (`line`) and :2364 (`body`). Guards :598/:599."""
    items = dao.recent(24, None, None).get("items") or []
    assert items, "fixture yielded no recent() items — gate would be vacuous"
    for it in items:
        assert "line" in it, "`line` gone from recent() — task_tray.py:2360 breaks"
        assert "body" in it, "`body` gone from recent() — task_tray.py:2364 breaks"
    assert any(it["body"] for it in items), "`body` present but empty everywhere"


def test_waiting_section_a_exercises_all_three_layers(dao):
    """All three layers must actually run, else the shape test below is partial.

    Guards the fixture itself: if a future edit makes one layer stop firing,
    four of the twelve key sites go unguarded and no other test notices.
    """
    items, _candidates = dao.waiting_section_a()
    fwds = {it.get("fwd", "") for it in items}
    for want, layer, lines in (
        (FWD_LAYER1, "layer 1", ":316/:317"),
        (FWD_LAYER2, "layer 2", ":381/:382"),
        (FWD_LAYER3, "layer 3", ":412/:413"),
    ):
        assert want in fwds, (
            f"waiting_section_a {layer} did not fire, so {lines} are unguarded. "
            f"Saw fwd markers: {sorted(fwds)}"
        )


def test_waiting_section_a_carries_line_and_body(dao):
    """Feeds task_tray.py:2386 (`line`) and :2390 (`body`).

    Guards :316/:317 (L1), :381/:382 (L2) and :412/:413 (L3) — the layer
    coverage itself is asserted by the test above.
    """
    items, _candidates = dao.waiting_section_a()
    assert items, "fixture yielded no waiting_section_a() items — gate vacuous"
    for it in items:
        assert "line" in it, "`line` gone from waiting_section_a() — :2386 breaks"
        assert "body" in it, "`body` gone from waiting_section_a() — :2390 breaks"
        assert it["line"], f"`line` empty for {it.get('msg_id')} — tray renders blank"
    assert any(it["body"] for it in items), "`body` present but empty everywhere"


def test_topic_thread_carries_line_and_body(dao):
    """Feeds task_tray.py:2497 (`line`) and :2501 (`body`). Guards :730/:731."""
    msgs = dao.topic_thread(TOPIC).get("messages") or []
    assert len(msgs) == len(FIXTURE_ROWS), (
        f"expected {len(FIXTURE_ROWS)} thread messages, got {len(msgs)}"
    )
    for m in msgs:
        assert "line" in m, "`line` gone from topic_thread() — task_tray.py:2497 breaks"
        assert "body" in m, "`body` gone from topic_thread() — task_tray.py:2501 breaks"
    assert any(m["body"] for m in msgs), "`body` present but empty everywhere"


def test_board_search_carries_body_as_snippet_fallback(dao):
    """Feeds task_tray.py:2566 (`snippet` or `body`) and :2572 (`body`).

    Guards :825/:826. `line` is intentionally absent here — the tray never asks
    for it on this path. `body` is the fallback when `snippet` is empty, so it
    is load-bearing.
    """
    hits = dao.board_search("phase1a").get("debate") or []
    assert hits, "fixture yielded no board_search() debate hits — gate vacuous"
    for h in hits:
        assert "body" in h, "`body` gone from board_search() — :2566/:2572 break"
        assert "snippet" in h, "`snippet` gone from board_search() — :2566 breaks"
    assert any(h["body"] for h in hits), "`body` present but empty everywhere"
