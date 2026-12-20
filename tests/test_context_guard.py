"""Fresh executor reads and independently checked task sources, without effects."""
import hashlib
import re
import sqlite3
from contextlib import closing

import pytest

import context_guard as guard
from context_packer import build_context_pack
from schema import init_db


TIME = "2026-01-03T00:00:00+00:00"


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "source.db")
    init_db(path)
    with closing(sqlite3.connect(path, isolation_level=None)) as c:
        c.row_factory = sqlite3.Row
        c.execute("ATTACH DATABASE ? AS ledger", (str(tmp_path / "ledger.db"),))
        c.execute("CREATE TABLE ledger.queue (op TEXT PRIMARY KEY)")
        c.execute("BEGIN")
        c.execute("INSERT INTO tasks(id,title,created_at,updated_at) VALUES('T','Needle',?,?)",
                  (TIME, TIME))
        for key in ("A", "B"):
            body = "Needle at " + key
            sha = hashlib.sha256(body.encode()).hexdigest()
            c.execute("INSERT INTO canonical_facts(fact_id,subject,predicate,object_text,"
                      "fact_scope,confidence,provenance_summary,validation_mode,created_at,updated_at)"
                      " VALUES(?,'Needle','at',?,'books',1,'synthetic','manual',?,?)",
                      (key, key, TIME, TIME))
            c.execute("INSERT INTO context_chunks(chunk_id,source_type,source_ref,source_hash,"
                      "body,state,created_at,updated_at) VALUES(?,'text',?,?,?,'no_enrich',?,?)",
                      (key, key, "sha256:" + sha if key == "A" else sha, body, TIME, TIME))
            c.execute("INSERT INTO provenance_links(provenance_id,subject_kind,subject_ref,"
                      "source_kind,source_ref,created_at) VALUES(?,'fact',?,'chunk',?,?)",
                      (key, key, key, TIME))
        c.commit()
        c.execute("BEGIN")
        yield c


def state(db):
    return guard.exact_state(db, "T", ["A", "B"])


def test_same_pack_no_write_or_commit(db):
    # Keep the two scores distinct. A clock-dependent near-tie in the
    # unmodified selector can change display order between calls.
    db.execute("UPDATE canonical_facts SET confidence=0.72 WHERE fact_id='B'")
    before = db.total_changes
    expected = build_context_pack(db, target_ref="T", pack_type="executor",
                                  token_budget=4000, persist=False)
    assert guard.fresh_pack(db, "T") == expected
    assert set(expected["fact_coverage"]["selected_fact_ids"]) == {"A", "B"}
    assert expected["pack_id"] is None and not expected["persisted"]
    assert db.total_changes == before and db.in_transaction
    assert not db.execute("SELECT 1 FROM context_packs").fetchone()
    digest = state(db)
    assert re.fullmatch(r"[a-f0-9]{64}", digest)
    assert digest == guard.exact_state(db, "T", ["B", "A"])
    assert guard.fresh_pack(db, "T", fact_candidate_limit=1)["fact_coverage"]["has_more"]
    assert state(db) == digest and db.total_changes == before
    assert db.in_transaction


@pytest.mark.parametrize("sql", [
    "UPDATE tasks SET title='Other'",
    "UPDATE canonical_facts SET updated_at='2026-01-04' WHERE fact_id='B'",
    "UPDATE canonical_facts SET object_text='Other' WHERE fact_id='B'",
    "UPDATE provenance_links SET confidence=0.5 WHERE subject_ref='A'",
    "UPDATE context_chunks SET source_ref='Other' WHERE chunk_id='B'",
])
def test_direct_state_changes(db, sql):
    before = state(db)
    db.execute(sql)
    assert state(db) != before
    assert db.in_transaction


def test_task_entity_link(db):
    initial = state(db)
    db.execute("INSERT INTO entities(id,name,entity_type,created_at,updated_at) "
               "VALUES(1,'Needle','thing',?,?)", (TIME, TIME))
    assert state(db) == initial
    db.execute("INSERT INTO task_entity_links(task_id,entity_id,created_at) "
               "VALUES('T',1,?)", (TIME,))
    linked = state(db)
    assert linked != initial
    db.execute("UPDATE entities SET name='Other' WHERE id=1")
    assert state(db) != linked
    db.execute("DELETE FROM entities WHERE id=1")
    with pytest.raises(ValueError):
        state(db)


@pytest.mark.parametrize("sql", [
    "DELETE FROM tasks",
    "UPDATE tasks SET type='note'",
    "DELETE FROM canonical_facts WHERE fact_id='B'",
    "UPDATE canonical_facts SET valid_to='2000-01-01'",
    "UPDATE canonical_facts SET valid_from='2999-01-01'",
    "UPDATE canonical_facts SET valid_to='bad date'",
    "UPDATE canonical_facts SET contradiction_count=1",
    "UPDATE canonical_facts SET superseded_by_fact_id='A' WHERE fact_id='B'",
    "UPDATE canonical_facts SET source_claim_id='absent'",
    "DELETE FROM provenance_links WHERE subject_ref='B'",
    "UPDATE provenance_links SET source_kind='unsupported'",
    "UPDATE provenance_links SET source_ref='absent'",
    "DELETE FROM context_chunks WHERE chunk_id='B'",
    "UPDATE context_chunks SET body='substitution'",
    "UPDATE context_chunks SET state='stale'",
    "UPDATE context_chunks SET state='archived'",
    "DROP TABLE provenance_links",
])
def test_cannot_establish_required_state(db, sql):
    db.execute(sql)
    with pytest.raises(ValueError):
        state(db)
    assert db.in_transaction


@pytest.mark.parametrize("ids", [[], ["A", "A"], ["A", " B"], ["A", None], "AB", ["A\x00"]])
def test_bad_keys(db, ids):
    with pytest.raises(ValueError):
        guard.exact_state(db, "T", ids)


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, None, "1000", 10_001])
def test_bad_scan_limit(db, limit):
    with pytest.raises(ValueError):
        guard.fresh_pack(db, "T", fact_candidate_limit=limit)


def test_requires_caller_transaction_and_task(db):
    with pytest.raises(ValueError):
        guard.fresh_pack(db, "not-found")
    db.commit()
    with pytest.raises(ValueError):
        guard.fresh_pack(db, "T")
    with pytest.raises(ValueError):
        state(db)
    db.row_factory = None
    db.execute("BEGIN")
    with pytest.raises(ValueError):
        state(db)


def test_freshness_barrier_on_same_connection(db):
    path = db.execute("PRAGMA database_list").fetchone()["file"]
    marker = db.execute("PRAGMA main.data_version").fetchone()[0]
    initial = state(db)
    db.commit()
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        other.execute("UPDATE canonical_facts SET valid_to='2000-01-01' WHERE fact_id='B'")
        db.execute("BEGIN IMMEDIATE")
        assert db.execute("PRAGMA main.data_version").fetchone()[0] != marker
        assert guard.fresh_pack(db, "T")["fact_coverage"]["selected_fact_ids"] == ["A"]
        with pytest.raises(ValueError):
            state(db)
        db.rollback()
        other.execute("UPDATE canonical_facts SET valid_to=NULL WHERE fact_id='B'")
    db.execute("BEGIN IMMEDIATE")
    assert state(db) == initial
    assert db.execute("PRAGMA main.data_version").fetchone()[0] != marker


def test_caller_can_roll_back_after_last_check(db):
    db.rollback()
    db.execute("BEGIN IMMEDIATE")
    initial = state(db)
    db.execute("INSERT INTO ledger.queue VALUES('pending')")
    assert state(db) == initial
    db.rollback()
    assert not db.execute("SELECT 1 FROM ledger.queue").fetchone()


@pytest.mark.parametrize("sql", [
    "ALTER TABLE canonical_facts DROP COLUMN valid_to",
    "CREATE TEMP TABLE canonical_facts AS SELECT * FROM main.canonical_facts",
    "INSERT INTO provenance_links(provenance_id,subject_kind,subject_ref,source_kind,source_ref,created_at)"
    " SELECT 'duplicate',subject_kind,subject_ref,source_kind,source_ref,created_at"
    " FROM provenance_links WHERE subject_ref='A'",
])
def test_unsupported_schema_or_ambiguous_evidence(db, sql):
    db.execute(sql)
    with pytest.raises(ValueError):
        state(db)


def test_current_interval_is_rechecked_in_open_transaction(db, monkeypatch):
    from datetime import datetime, timezone

    class Clock(datetime):
        instant = TIME

        @classmethod
        def now(cls, tz):
            assert tz == timezone.utc
            return datetime.fromisoformat(cls.instant)

    monkeypatch.setattr(guard, "datetime", Clock)
    db.execute("UPDATE canonical_facts SET valid_to='2026-01-03T00:00:01Z' WHERE fact_id='B'")
    assert state(db)
    Clock.instant = "2026-01-03T00:00:01Z"
    with pytest.raises(ValueError):
        state(db)
    assert db.in_transaction


def test_tied_facts_bind_the_same_state_regardless_of_render_order(db):
    initial = state(db)
    for pack in (guard.fresh_pack(db, "T"), guard.fresh_pack(db, "T")):
        cov = pack["fact_coverage"]
        ids = cov["selected_fact_ids"]
        assert sorted(ids) == ["A", "B"]
        assert cov["body_sha256"] == hashlib.sha256(pack["body"].encode()).hexdigest()
        assert guard.exact_state(db, "T", ids) == initial
