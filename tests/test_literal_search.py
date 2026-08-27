"""find_literal — the dedup gate. Proves the four properties it claims.

  (a) LITERAL     — no tokenizer, no wildcards: `%`, `_`, quotes and
                    backslashes are ordinary characters, unlike LIKE.
  (b) DENOMINATED — every result states rows scanned per target, so a zero
                    can never be mistaken for a broken query.
  (c) HONEST      — an unknown target raises; an absent table is REPORTED;
                    truncation is flagged and never shrinks the counts.
  (d) READ-ONLY   — calling it mutates no row.

Plus the reason it exists: a head-to-head against FTS on the same data, where
FTS returns a confident zero and find_literal returns the row.
"""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import literal_search as LS  # noqa: E402
from literal_search import LiteralSearchError, find_literal  # noqa: E402
from schema import init_db  # noqa: E402

# The Cyrillic phrase is the real case that motivated this: a seven-duplicate
# dedup check where FTS reported zero.
NEEDLE_CYR = "операторско нареждане"
NOISE_TERMS = " ".join(f"термин{i}" for i in range(40))


@pytest.fixture
def db(tmp_path):
    """Two entities: one holds the exact phrase, one is long and noisy.

    The noisy one exists to reproduce the BM25 inversion — it matches many
    OR'd terms weakly, so under `join="OR"` it outranks the exact match.
    """
    path = str(tmp_path / "memory.db")
    init_db(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO entities (id, name, entity_type, project, created_at, "
        "updated_at) VALUES (1, 'exact_holder', 'note', 'p', '2026-08-27', "
        "'2026-08-27')"
    )
    conn.execute(
        "INSERT INTO entities (id, name, entity_type, project, created_at, "
        "updated_at) VALUES (2, 'noisy_holder', 'note', 'p', '2026-08-27', "
        "'2026-08-27')"
    )
    conn.execute(
        "INSERT INTO observations (entity_id, content, created_at) VALUES "
        "(1, ?, '2026-08-27')",
        (f"пази записа: {NEEDLE_CYR} 27.08.2026 за границите",),
    )
    conn.execute(
        "INSERT INTO observations (entity_id, content, created_at) VALUES "
        "(2, ?, '2026-08-27')",
        (NOISE_TERMS,),
    )
    # A row carrying LIKE metacharacters, to prove they are literal here.
    conn.execute(
        "INSERT INTO observations (entity_id, content, created_at) VALUES "
        "(1, ?, '2026-08-27')",
        ("progress is 100%_done and c:\\path 'quoted'",),
    )
    conn.commit()
    return path, conn


# -- (a) literal, not pattern ---------------------------------------------


@pytest.mark.parametrize(
    "needle,expect_hit",
    [
        ("100%_done", True),  # both LIKE metachars, literal here
        ("100%x_done", False),  # % must NOT match 'x' — it is not a wildcard
        ("100_done", False),  # _ must NOT match '%' — not a single-char class
        ("c:\\path", True),  # backslash is not an escape
        ("'quoted'", True),  # single quotes survive parameterisation
    ],
)
def test_metacharacters_are_literal_not_patterns(db, needle, expect_hit):
    _path, conn = db
    res = find_literal(conn, needle, targets=["observations"])
    hit = res["total_matched"] > 0
    assert hit is expect_hit, (
        f"{needle!r}: expected {'a hit' if expect_hit else 'no hit'}, "
        f"got total_matched={res['total_matched']}"
    )


def test_cyrillic_exact_match_is_found(db):
    _path, conn = db
    res = find_literal(conn, NEEDLE_CYR, targets=["observations"])
    assert res["total_matched"] == 1, res["matched"]
    hit = res["hits"][0]
    assert hit["label"] == "exact_holder"
    assert hit["column"] == "content"
    assert NEEDLE_CYR in hit["snippet"] or hit["snippet"].startswith("…")
    # The offset must POINT AT the needle, not merely be a plausible number.
    # `offset >= 1` was too weak: the code returns off+1, so a hardcoded off=0
    # would satisfy it while pointing at the wrong character.
    content = conn.execute(
        "SELECT content FROM observations WHERE id = ?", (hit["row_id"],)
    ).fetchone()[0]
    i = hit["offset"] - 1  # 1-based, same basis as instr()
    assert content[i : i + len(NEEDLE_CYR)] == NEEDLE_CYR, (
        f"offset {hit['offset']} points at {content[i : i + 20]!r}, "
        f"not at {NEEDLE_CYR!r}"
    )


def test_case_sensitive_by_default_and_folding_is_flagged(db):
    _path, conn = db
    upper = NEEDLE_CYR.upper()
    exact = find_literal(conn, upper, targets=["observations"])
    assert exact["total_matched"] == 0, "default must be case-SENSITIVE"
    assert exact["case"] == "exact"

    folded = find_literal(conn, upper, targets=["observations"], fold_ascii_case=True)
    assert folded["case"] == "ascii-folded"
    assert folded["warnings"], (
        "folding a Cyrillic needle must warn: SQLite lower() is ASCII-only, so "
        "the fold cannot apply and a silent zero would look authoritative"
    )
    assert "ASCII-only" in folded["warnings"][0]


def test_ascii_folding_actually_folds_ascii(db):
    _path, conn = db
    assert (
        find_literal(conn, "PROGRESS IS", targets=["observations"])["total_matched"]
        == 0
    )
    folded = find_literal(
        conn, "PROGRESS IS", targets=["observations"], fold_ascii_case=True
    )
    assert folded["total_matched"] == 1
    assert not folded["warnings"], "pure-ASCII needle needs no warning"


# -- (b) full denominators ------------------------------------------------


def test_zero_result_still_states_its_denominator(db):
    _path, conn = db
    res = find_literal(conn, "този низ го няма никъде")
    assert res["total_matched"] == 0
    assert res["total_scanned"] > 0, (
        "a zero without a denominator is indistinguishable from a broken query"
    )
    assert res["scanned"]["observations"] == 3
    assert set(res["targets_scanned"]) == set(LS.TARGET_NAMES), (
        "every known target must contribute a denominator by default"
    )


def test_scanned_equals_actual_row_counts(db):
    _path, conn = db
    res = find_literal(conn, "irrelevant needle")
    for name, table, *_rest in LS.TARGETS:
        real = conn.execute(f"SELECT COUNT(*) FROM {table.split()[0]}").fetchone()[0]
        assert res["scanned"][name] == real, f"{name}: denominator misreported"


def test_counts_are_not_capped_by_limit(db):
    """limit bounds what is RETURNED, never what is COUNTED."""
    _path, conn = db
    # "holder" is in BOTH entity names; "о" would not do — the Cyrillic letter
    # appears in only one observation, so the test would prove nothing.
    res = find_literal(conn, "holder", targets=["entities"], limit=1)
    assert res["hits_returned"] == 1
    assert res["matched"]["entities"] == 2, "counts must ignore limit"
    assert res["hits_truncated"] is True, "truncation must be visible"


def test_formatted_output_leads_with_the_denominator(db):
    _path, conn = db
    text = LS.format_literal_result(find_literal(conn, "няма го"))
    assert "rows scanned" in text
    assert "no literal occurrence in the scanned rows above" in text


# -- (c) honest about its own scope --------------------------------------


def test_unknown_target_raises_instead_of_narrowing_silently(db):
    _path, conn = db
    with pytest.raises(LiteralSearchError) as exc:
        find_literal(conn, "x", targets=["observations", "not_a_table"])
    assert "not_a_table" in str(exc.value)


def test_absent_table_is_reported_not_hidden(db, tmp_path):
    """A target whose table is missing must appear in targets_skipped."""
    _path, conn = db
    conn.execute("DROP TABLE candidate_claims")
    conn.commit()
    res = find_literal(conn, "x")
    assert "candidate_claims" in res["targets_skipped"]
    assert "candidate_claims" not in res["scanned"], (
        "a skipped target must not contribute a phantom zero denominator"
    )


@pytest.mark.parametrize("bad", ["", None, 0])
def test_empty_needle_raises(db, bad):
    _path, conn = db
    with pytest.raises(LiteralSearchError):
        find_literal(conn, bad)


@pytest.mark.parametrize("bad", [0, -1, "10", True])
def test_bad_limit_raises(db, bad):
    _path, conn = db
    with pytest.raises(LiteralSearchError):
        find_literal(conn, "x", limit=bad)


def test_duplicate_targets_are_deduped_not_double_counted(db):
    _path, conn = db
    res = find_literal(conn, NEEDLE_CYR, targets=["observations", "observations"])
    assert res["targets_requested"] == ["observations"]
    assert res["matched"]["observations"] == 1, "a repeated target must not double"


# -- (d) read-only --------------------------------------------------------


def test_calling_it_mutates_nothing(db):
    _path, conn = db
    tables = ("entities", "observations", "tasks", "debate_messages")
    before = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables
    }
    find_literal(conn, NEEDLE_CYR)
    find_literal(conn, "x", fold_ascii_case=True)
    after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    assert before == after


# -- the reason it exists: head-to-head against FTS ----------------------


def test_fts_returns_a_false_zero_where_find_literal_returns_the_row(db):
    """The measured failure, reproduced on the same data.

    fts_query(..., join="OR") is the shipped default. With many OR'd terms
    BM25 sums per-term contributions, so the noisy row outranks the exact one
    and a small LIMIT drops the exact row entirely — a confident zero.
    """
    _path, conn = db
    import db_utils

    # The realistic caller shape: the whole remembered sentence, OR-joined.
    words = f"{NEEDLE_CYR} 27.08.2026 {NOISE_TERMS}".split()
    match = db_utils.fts_query(" ".join(words), join="OR")

    # No manual index population: memory_fts is maintained by triggers
    # (memory_fts_ai, memory_fts_obs_ai, ...), so the fixture already filled it.
    # Inserting by hand raises "constraint failed" on the duplicate rowid.
    indexed = conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0]
    assert indexed >= 2, f"fixture should have indexed both entities, got {indexed}"

    ranked = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM memory_fts WHERE memory_fts MATCH ? "
            "ORDER BY bm25(memory_fts) LIMIT 1",
            (match,),
        )
    ]
    literal = find_literal(conn, NEEDLE_CYR, targets=["observations"])

    assert literal["total_matched"] == 1, "find_literal must find the exact row"
    assert literal["hits"][0]["label"] == "exact_holder"
    # The point of the test: under LIMIT 1 the ranker does not surface the row
    # that literally contains the phrase.
    assert ranked != ["exact_holder"], (
        "expected the OR-joined ranker to rank the noisy row first; if this "
        f"starts passing, re-derive the false-zero claim. ranked={ranked}"
    )
