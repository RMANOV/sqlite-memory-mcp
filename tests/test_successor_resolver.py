"""Synthetic actual SQLite lifecycle; independent expected outcomes."""

import hashlib
import hmac
import json
import sqlite3
from datetime import datetime, timezone

import pytest

from schema import init_db
from memory_audit import govern_fact
from successor_resolver import Scope, Authorization, capture, digest, resolve

TS = "2026-01-03T00:00:00+00:00"
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
SCOPE = Scope("books", "Needle", "at")
AUTH = Authorization(SCOPE, "policy-2", "2026-12-31T12:05:00+00:00")
KEY = b"synthetic-authority-key-not-production"


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "synthetic.db"
    init_db(str(p))
    c = sqlite3.connect(p, isolation_level=None)
    c.row_factory = sqlite3.Row
    for key in ("A", "B", "C"):
        body = "synthetic: " + key
        sha = hashlib.sha256(body.encode()).hexdigest()
        c.execute(
            "INSERT INTO canonical_facts(fact_id,subject,predicate,object_text,"
            "fact_scope,confidence,provenance_summary,validation_mode,created_at,updated_at)"
            " VALUES(?,'Needle','at',?,'books',1,'synthetic','manual',?,?)",
            (key, key, TS, TS),
        )
        c.execute(
            "INSERT INTO context_chunks(chunk_id,source_type,source_ref,source_hash,"
            "body,state,created_at,updated_at) VALUES(?,'text',?,?,?,'no_enrich',?,?)",
            (key, key, sha, body, TS, TS),
        )
        c.execute(
            "INSERT INTO provenance_links(provenance_id,subject_kind,subject_ref,"
            "source_kind,source_ref,created_at) VALUES(?,'fact',?,'chunk',?,?)",
            (key, key, key, TS),
        )
    assert govern_fact(c, "A", "supersede", target_fact_id="B", effective_at=TS)[
        "changed"
    ]
    assert govern_fact(c, "B", "supersede", target_fact_id="C", effective_at=TS)[
        "changed"
    ]
    c.execute("UPDATE canonical_facts SET updated_at=?", (TS,))
    yield c
    c.close()


def snapshot(c):
    c.execute("PRAGMA query_only=ON")
    c.execute("BEGIN")
    rows = capture(c, SCOPE)
    c.rollback()
    c.execute("PRAGMA query_only=OFF")
    return rows


def manifest(rows):
    a, b, c = rows
    return dict(
        schema=1,
        complete=True,
        scope=["books", "Needle", "at"],
        epoch="epoch-7",
        policy_revision="policy-2",
        captured_at=NOW.isoformat(),
        rows_digest=digest(rows),
        anchors=[dict(fact_id="A", fingerprint=digest(a))],
        edges=[
            dict(
                from_id="A",
                from_fingerprint=digest(a),
                to_id="B",
                to_fingerprint=digest(b),
            ),
            dict(
                from_id="B",
                from_fingerprint=digest(b),
                to_id="C",
                to_fingerprint=digest(c),
            ),
        ],
    )


def run(c, m, **kw):
    raw = json.dumps(
        m, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()
    sha = hashlib.sha256(raw).hexdigest()
    opts = dict(
        authorization=AUTH,
        current_authorization=lambda: AUTH,
        current_snapshot=lambda: ("epoch-7", sha),
        manifest_bytes=raw,
        signature=hmac.new(KEY, raw, hashlib.sha256).hexdigest(),
        trust_key=KEY,
        expected_manifest_sha256=sha,
        expected_epoch="epoch-7",
        old_id="A",
        now=NOW,
    )
    opts.update(kw)
    before = c.total_changes
    c.execute("PRAGMA query_only=ON")
    c.execute("BEGIN")
    try:
        decision = resolve(c, **opts)
        assert c.in_transaction and c.total_changes == before
        return decision
    finally:
        c.rollback()
        c.execute("PRAGMA query_only=OFF")


def test_retained_and_authoritative_tombstone(db):
    rows = snapshot(db)
    m = manifest(rows)
    assert run(db, m).successor_id == "C"
    assert run(db, m).status == "PASS"
    db.execute("DELETE FROM knowledge_links WHERE subject_ref='A' OR object_ref='A'")
    db.execute("DELETE FROM canonical_facts WHERE fact_id='A'")
    m["rows_digest"] = digest(snapshot(db))
    assert run(db, m).successor_id == "C"
    assert run(db, m).status == "PASS"


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE canonical_facts SET object_text='reused' WHERE fact_id='B'",
        "UPDATE canonical_facts SET valid_to='2026-01-04T00:00:00+00:00' WHERE fact_id='C'",
        "UPDATE canonical_facts SET contradiction_count=1 WHERE fact_id='C'",
        "UPDATE context_chunks SET body='tampered' WHERE chunk_id='C'",
        "DELETE FROM provenance_links WHERE subject_ref='C'",
        "UPDATE canonical_facts SET fact_scope='other' WHERE fact_id='B'",
        "DELETE FROM knowledge_links WHERE subject_ref='A' AND relation_type='superseded_by'",
        "INSERT INTO knowledge_links(link_id,subject_kind,subject_ref,relation_type,object_kind,object_ref,created_at) VALUES('branch','fact','A','superseded_by','fact','C','2026-01-03')",
        "UPDATE canonical_facts SET superseded_by_fact_id='A' WHERE fact_id='B'",
    ],
)
def test_native_changed_or_incomplete(db, sql):
    m = manifest(snapshot(db))
    db.execute(sql)
    result = run(db, m)
    assert result.status == "HOLD" and result.successor_id is None


@pytest.mark.parametrize(
    "scenario",
    [
        "branch",
        "missing-edge",
        "missing-anchor",
        "stale",
        "future",
        "partial",
        "scope",
        "wrong-fingerprint",
        "depth",
        "signature",
        "manifest-revision",
        "snapshot-revision",
        "auth-revision",
        "auth-change",
        "snapshot-change",
        "authority-error",
        "tombstone-reuse",
        "tombstone-link",
    ],
)
def test_negative_authority(db, scenario):
    m = manifest(snapshot(db))
    kw = {}
    if scenario == "branch":
        m["edges"].append(dict(m["edges"][0]))
    elif scenario == "missing-edge":
        m["edges"].pop()
    elif scenario == "missing-anchor":
        m["anchors"] = []
    elif scenario == "stale":
        m["captured_at"] = TS
    elif scenario == "future":
        m["captured_at"] = "2027-01-01T00:00:00+00:00"
    elif scenario == "partial":
        m["complete"] = False
    elif scenario == "scope":
        m["scope"][0] = "other"
    elif scenario == "wrong-fingerprint":
        m["edges"][0]["to_fingerprint"] = "0" * 64
    elif scenario == "depth":
        kw["max_depth"] = 1
    elif scenario == "signature":
        kw["signature"] = "0" * 64
    elif scenario == "manifest-revision":
        kw["expected_manifest_sha256"] = "0" * 64
    elif scenario == "snapshot-revision":
        kw["current_snapshot"] = lambda: ("old", "old")
    elif scenario == "auth-revision":
        kw["current_authorization"] = lambda: Authorization(
            SCOPE, "policy-3", AUTH.expires_at
        )
    elif scenario == "auth-change":
        checks = iter([AUTH, Authorization(SCOPE, "policy-3", AUTH.expires_at)])
        kw["current_authorization"] = lambda: next(checks)
    elif scenario == "snapshot-change":
        raw = json.dumps(
            m, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
        checks = iter(
            [("epoch-7", hashlib.sha256(raw).hexdigest()), ("epoch-8", "changed")]
        )
        kw["current_snapshot"] = lambda: next(checks)
    elif scenario == "authority-error":

        def unavailable():
            raise RuntimeError("unavailable")

        kw["current_authorization"] = unavailable
    elif scenario == "tombstone-reuse":
        db.execute(
            "DELETE FROM knowledge_links WHERE subject_ref='A' OR object_ref='A'"
        )
        db.execute("UPDATE canonical_facts SET fact_scope='other' WHERE fact_id='A'")
        m["rows_digest"] = digest(snapshot(db))
    elif scenario == "tombstone-link":
        db.execute("DELETE FROM canonical_facts WHERE fact_id='A'")
        m["rows_digest"] = digest(snapshot(db))
    result = run(db, m, **kw)
    assert result.status == "HOLD" and result.successor_id is None


def test_cycle_even_if_authentic_native_edges(db):
    assert govern_fact(db, "C", "supersede", target_fact_id="A", effective_at=TS)[
        "changed"
    ]
    db.execute("UPDATE canonical_facts SET updated_at=?", (TS,))
    rows = snapshot(db)
    m = manifest(rows)
    m["edges"].append(
        dict(
            from_id="C",
            from_fingerprint=digest(rows[2]),
            to_id="A",
            to_fingerprint=digest(rows[0]),
        )
    )
    assert run(db, m).reason == "cycle"


def test_current_exact_id_and_read_only_connection(db):
    rows = snapshot(db)
    m = manifest(rows)
    m["anchors"].append(dict(fact_id="C", fingerprint=digest(rows[-1])))
    decision = run(db, m, old_id="C")
    assert decision.status == "PASS" and decision.successor_id == "C"
    with pytest.raises(ValueError):
        capture(db, SCOPE)
    db.execute("BEGIN")
    try:
        with pytest.raises(ValueError):
            capture(db, SCOPE)
    finally:
        db.rollback()


def test_stale_terminal_even_when_new_snapshot_signed(db):
    db.execute("UPDATE canonical_facts SET valid_to=? WHERE fact_id='C'", (TS,))
    rows = snapshot(db)
    assert run(db, manifest(rows)).reason == "not-current"


def contradiction(db, *, subject, object_ref, active=1, key="opposition"):
    db.execute(
        "INSERT INTO knowledge_links(link_id,subject_kind,subject_ref,relation_type,"
        "object_kind,object_ref,created_at,active) VALUES (?,'fact',?,'contradicts','fact',?,?,?)",
        (key, subject, object_ref, TS, active),
    )


@pytest.mark.parametrize("target_id", ["A", "B", "C"])
@pytest.mark.parametrize("direction", ["outgoing", "incoming", "reciprocal"])
def test_active_contradiction_with_stale_cached_zero(db, target_id, direction):
    # The other fact is deliberately outside this authorization scope.
    db.execute(
        "INSERT INTO canonical_facts(fact_id,subject,predicate,object_text,"
        "fact_scope,confidence,provenance_summary,validation_mode,created_at,updated_at)"
        " VALUES('outside','Unrelated','at','private synthetic','other',1,'synthetic','manual',?,?)",
        (TS, TS),
    )
    m = manifest(snapshot(db))
    if direction in ("outgoing", "reciprocal"):
        contradiction(db, subject=target_id, object_ref="outside", key="out")
    if direction in ("incoming", "reciprocal"):
        contradiction(db, subject="outside", object_ref=target_id, key="in")
    assert (
        db.execute(
            "SELECT contradiction_count FROM canonical_facts WHERE fact_id=?",
            (target_id,),
        ).fetchone()[0]
        == 0
    )
    assert run(db, m).status == "HOLD"


@pytest.mark.parametrize("direction", ["outgoing", "incoming", "reciprocal"])
def test_inactive_contradiction_not_an_active_veto(db, direction):
    if direction in ("outgoing", "reciprocal"):
        contradiction(db, subject="C", object_ref="outside", key="out", active=0)
    if direction in ("incoming", "reciprocal"):
        contradiction(db, subject="outside", object_ref="C", key="in", active=0)
    assert run(db, manifest(snapshot(db))).status == "PASS"


@pytest.mark.parametrize("direction", ["outgoing", "incoming", "reciprocal"])
def test_tombstone_active_contradiction(db, direction):
    m = manifest(snapshot(db))
    db.execute("DELETE FROM knowledge_links WHERE subject_ref='A' OR object_ref='A'")
    db.execute("DELETE FROM canonical_facts WHERE fact_id='A'")
    m["rows_digest"] = digest(snapshot(db))
    if direction in ("outgoing", "reciprocal"):
        contradiction(db, subject="A", object_ref="outside", key="out")
    if direction in ("incoming", "reciprocal"):
        contradiction(db, subject="outside", object_ref="A", key="in")
    assert run(db, m).status == "HOLD"


def test_fresh_capture_refuses_active_contradiction(db):
    contradiction(db, subject="outside", object_ref="C")
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    try:
        with pytest.raises(ValueError, match="active contradiction"):
            capture(db, SCOPE)
    finally:
        db.rollback()
        db.execute("PRAGMA query_only=OFF")


@pytest.mark.parametrize("direction", ["outgoing", "incoming", "reciprocal"])
def test_tombstone_inactive_contradiction(db, direction):
    m = manifest(snapshot(db))
    db.execute("DELETE FROM knowledge_links WHERE subject_ref='A' OR object_ref='A'")
    db.execute("DELETE FROM canonical_facts WHERE fact_id='A'")
    m["rows_digest"] = digest(snapshot(db))
    if direction in ("outgoing", "reciprocal"):
        contradiction(db, subject="A", object_ref="outside", key="out", active=0)
    if direction in ("incoming", "reciprocal"):
        contradiction(db, subject="outside", object_ref="A", key="in", active=0)
    assert run(db, m).status == "PASS"
