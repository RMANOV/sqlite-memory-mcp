"""Fresh fact coverage describes retrieval limits, never semantic completeness."""

import hashlib
import json
import sqlite3
from contextlib import closing, nullcontext

import pytest

import context_packer
import intel_server
import session_server
from context_packer import build_context_pack
from memory_audit import govern_fact
from schema import init_db


STAMP = "2026-01-03T00:00:00+00:00"


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "coverage.db")
    init_db(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        # Give these small fixtures a known candidate count.
        conn.execute("DELETE FROM canonical_facts WHERE fact_scope='predicate_vocabulary'")
        conn.execute("INSERT INTO tasks(id,title,created_at,updated_at) VALUES('T','QZ',?,?)",
                     (STAMP, STAMP))
        conn.execute("INSERT INTO entities(id,name,entity_type,created_at,updated_at) "
                     "VALUES(1,'Linden','concept',?,?)", (STAMP, STAMP))
        conn.execute("INSERT INTO task_entity_links(task_id,entity_id,created_at) "
                     "VALUES('T',1,?)", (STAMP,))
        yield conn


def fact(db, key, value, *, subject="Linden", confidence=1.0, start=None, end=None):
    db.execute(
        "INSERT INTO canonical_facts(fact_id,subject,predicate,object_text,fact_scope,"
        "confidence,provenance_summary,validation_mode,valid_from,valid_to,created_at,updated_at) "
        "VALUES(?,?,'at',?,'task',?,'fixture','manual',?,?,?,?)",
        (key, subject, value, confidence, start, end, STAMP, STAMP),
    )
    db.execute(
        "INSERT INTO provenance_links(provenance_id,subject_kind,subject_ref,"
        "source_kind,source_ref,created_at) VALUES(?,'fact',?,'chunk',?,?)",
        ("proof-" + key, key, "source-" + key, STAMP),
    )


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("advanced", [False, True])
def test_one_missing_at_perfect_relevance_and_explicit_recovery(db, monkeypatch, advanced):
    config = dict(context_packer.load_config(), advanced_context_enabled=advanced,
                  advanced_context_submodular_enabled=advanced)
    monkeypatch.setattr(context_packer, "load_config", lambda: config)
    fact(db, "A", "Изток")
    for number in range(999):
        fact(db, f"B{number:03d}", "other", subject="Unrelated")
    fact(db, "Z-omitted", "HiddenWest")
    pack = build_context_pack(db, target_ref="T")
    assert pack["relevance_score"] == 1.0
    assert pack["sections"]["facts"] == 1
    assert "HiddenWest" not in json.dumps(pack) and "Z-omitted" not in json.dumps(pack)
    assert pack["fact_coverage"] == {
        "version": 1, "target_ref": "T", "limit": 1000, "scanned": 1000,
        "matched": 1, "selected": 1, "has_more": True, "scope_ok": True,
        "selected_fact_ids": ["A"], "body_sha256": digest(pack["body"]),
        "evidence_complete": None, "reasons": ["CANDIDATE_LIMIT"],
    }
    retry = build_context_pack(db, target_ref="T", fact_candidate_limit=1001)
    coverage = retry["fact_coverage"]
    assert coverage["scanned"] == coverage["limit"] == 1001
    assert coverage["matched"] == coverage["selected"] == retry["sections"]["facts"] == 2
    assert coverage["has_more"] is False and coverage["reasons"] == []
    assert coverage["evidence_complete"] is None
    ids = coverage["selected_fact_ids"]
    assert set(ids) == {"A", "Z-omitted"}
    assert ids == ["A" if "Изток" in line else "Z-omitted"
                   for line in retry["body"].splitlines() if "[FACT]" in line]
    assert set(ids) == {row[0] for row in db.execute(
        "SELECT source_ref FROM provenance_links WHERE subject_kind='context_pack' "
        "AND subject_ref=? AND source_kind='fact'", (retry["pack_id"],))}


def test_exact_limit_ignores_ineligible_tail_but_finds_next_eligible(db):
    for number in range(1000):
        fact(db, f"A{number:03d}", "other", subject="Unrelated")
    fact(db, "B", "expired", end="2000-01-01")
    fact(db, "C", "future", start="2999-01-01")
    fact(db, "D", "invalid", end="malformed")
    fact(db, "E", "unsupported")
    db.execute("DELETE FROM provenance_links WHERE subject_ref='E'")
    for more in (False, True):
        if more:
            fact(db, "F", "later")
        pack = build_context_pack(db, target_ref="T", persist=False)
        cov = pack["fact_coverage"]
        assert cov["has_more"] is more
        assert cov["scanned"] == 1000 and cov["matched"] == cov["selected"] == 0
        assert cov["reasons"] == (["CANDIDATE_LIMIT", "NO_FACTS"] if more else ["NO_FACTS"])
    assert db.execute("SELECT COUNT(*) FROM context_packs").fetchone()[0] == 0


@pytest.mark.parametrize("value", [False, True, 0, -1, 10001, 2.0, "2", []])
def test_invalid_limit_rejected_without_persistence(db, value):
    assert "error" in build_context_pack(db, target_ref="T", fact_candidate_limit=value)
    assert not db.execute("SELECT 1 FROM context_packs").fetchone()


@pytest.mark.parametrize("target", [None, "", "  ", "missing", "note"])
def test_explicit_limit_requires_a_task(db, target):
    db.execute("INSERT INTO tasks(id,type,title,created_at,updated_at) "
               "VALUES('note','note','Linden',?,?)", (STAMP, STAMP))
    assert "error" in build_context_pack(db, target_ref=target, fact_candidate_limit=10000)
    assert not db.execute("SELECT 1 FROM context_packs").fetchone()


def test_selection_losses_and_reason_order(db):
    for n in range(8):
        fact(db, str(n), f"code{n}")
    pack = build_context_pack(db, target_ref="T", fact_candidate_limit=10000)
    cov = pack["fact_coverage"]
    assert cov["matched"] == 8 and cov["selected"] == len(set(cov["selected_fact_ids"])) == 6
    assert cov["reasons"] == ["SELECTION_LOSS"]
    tiny = build_context_pack(db, target_ref="T", token_budget=1, fact_candidate_limit=1)
    cov = tiny["fact_coverage"]
    assert cov["scanned"] == cov["matched"] == 1 and cov["selected"] == 0
    assert cov["reasons"] == ["CANDIDATE_LIMIT", "SELECTION_LOSS", "NO_FACTS"]


def test_identical_visible_body_does_not_determine_coverage(db):
    fact(db, "A", "duplicate")
    fact(db, "B", "duplicate")
    first = build_context_pack(db, target_ref="T", fact_candidate_limit=1)
    second = build_context_pack(db, target_ref="T")
    assert first["body"] == second["body"]
    assert first["fact_coverage"]["reasons"] == ["CANDIDATE_LIMIT"]
    assert second["fact_coverage"]["reasons"] == ["SELECTION_LOSS"]
    assert second["fact_coverage"]["matched"] == 2
    assert second["fact_coverage"]["selected"] == 1


@pytest.mark.parametrize("target", [None, "", "missing", "note", "empty", "QZ"])
def test_unknown_scope_even_with_nonempty_pack(db, target):
    fact(db, "A", "East")
    for key, title, kind in [("note", "Linden", "note"), ("empty", " ", "task"), ("QZ", "QZ", "task")]:
        db.execute("INSERT INTO tasks(id,title,type,created_at,updated_at) VALUES(?,?,?,?,?)",
                   (key, title, kind, STAMP, STAMP))
    pack = build_context_pack(db, target_ref=target)
    cov = pack["fact_coverage"]
    assert cov["target_ref"] == target
    assert cov["scope_ok"] is False and cov["reasons"][0] == "SCOPE_UNKNOWN"
    assert cov["evidence_complete"] is None
    if target in (None, "", "note"):
        assert cov["selected_fact_ids"] == ["A"]


def test_failed_search_still_matches_keywords_without_claiming_resolved_scope(db):
    db.execute("UPDATE tasks SET title='Juniper'")
    db.execute("DELETE FROM task_entity_links")
    fact(db, "A", "East", subject="Juniper")
    good = build_context_pack(db, target_ref="T")
    assert good["fact_coverage"]["scope_ok"] is True
    db.execute("DROP TABLE memory_fts")
    fallback = build_context_pack(db, target_ref="T")
    assert fallback["body"] == good["body"] and "East" in good["body"]
    assert fallback["fact_coverage"]["reasons"] == ["SCOPE_UNKNOWN"]


def test_future_replacement_is_not_reported_as_evidence(db):
    fact(db, "East", "East")
    fact(db, "West", "West", start="2999-01-01")
    govern_fact(db, "East", "supersede", target_fact_id="West", effective_at="2999-01-01")
    cov = build_context_pack(db, target_ref="T")["fact_coverage"]
    assert cov["scanned"] == cov["selected"] == 0 and not cov["has_more"]
    assert cov["reasons"] == ["NO_FACTS"] and cov["evidence_complete"] is None


def test_mcp_and_summary_wrappers_keep_fresh_coverage(db, monkeypatch):
    for module in (intel_server, session_server):
        monkeypatch.setattr(module, "_get_conn", lambda: nullcontext(db))
    fact(db, "A", "East")
    fact(db, "B", "West")
    pack = json.loads(intel_server.build_context_pack(target_ref="T", fact_candidate_limit=1))
    assert pack["fact_coverage"]["reasons"] == ["CANDIDATE_LIMIT"]
    assert pack["persisted"] is True
    handoff = json.loads(session_server.resume_context())["pack"]
    enriched = json.loads(intel_server.enrich_context())
    step = next(s for s in enriched["steps"] if "relevance" in s)
    assert step["fact_coverage"] == enriched["fact_coverage"]
    for result, key in [(handoff, "body"), (enriched, "pack_body")]:
        cov = result["fact_coverage"]
        assert cov["scope_ok"] is False and cov["reasons"] == ["SCOPE_UNKNOWN"]
        assert cov["body_sha256"] == digest(result[key]) and cov["target_ref"] is None


def test_unresolved_link_and_failed_strategy_cannot_validate_scope(db, monkeypatch):
    db.execute("UPDATE tasks SET title='Linden'")
    fact(db, "A", "East")
    db.commit()
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("UPDATE task_entity_links SET entity_id=999")
    broken = build_context_pack(db, target_ref="T")
    assert broken["fact_coverage"]["reasons"] == ["SCOPE_UNKNOWN"]
    db.execute("UPDATE task_entity_links SET entity_id=1")

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(context_packer, "_build_advanced_strategy", fail)
    fallback = build_context_pack(db, target_ref="T")
    assert "East" in fallback["body"]
    assert fallback["fact_coverage"]["scope_ok"] is False


@pytest.mark.parametrize("value", [0, False, True, -1, 1.0, "4000", 2**63])
def test_invalid_token_budget_cannot_become_default_or_persist(db, monkeypatch, value):
    monkeypatch.setattr(intel_server, "_get_conn", lambda: nullcontext(db))
    for result in (
        build_context_pack(db, target_ref="T", token_budget=value),
        json.loads(intel_server.build_context_pack(target_ref="T", token_budget=value)),
    ):
        assert "error" in result and "fact_coverage" not in result
    assert not db.execute("SELECT 1 FROM context_packs").fetchone()


def test_only_none_uses_the_configured_token_budget(db, monkeypatch):
    config = dict(context_packer.load_config(), context_pack_token_budget_default=750)
    monkeypatch.setattr(context_packer, "load_config", lambda: config)
    assert build_context_pack(db)["token_budget"] == 750
    assert build_context_pack(db, token_budget=1)["token_budget"] == 1
    config["context_pack_token_budget_default"] = False
    assert "error" in build_context_pack(db)
    assert build_context_pack(db, token_budget=4000)["token_budget"] == 4000
