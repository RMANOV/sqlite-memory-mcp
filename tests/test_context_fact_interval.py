"""Current canonical facts after file import, including scheduled starts and ends."""

from hashlib import sha256

import pytest

import bridge_sync_worker
import context_packer
import db_utils
from memory_audit import govern_fact
from schema import init_db


EARLY = "2026-01-20T00:00:00+00:00"
BOUNDARY = "2026-01-24T00:00:00+00:00"


@pytest.fixture
def imported(tmp_path):
    seed = tmp_path / "input"
    bridge = tmp_path / "bridge"
    source = str(tmp_path / "source.db")
    target = str(tmp_path / "reader.db")
    init_db(source)
    init_db(target)
    seed.mkdir()
    bridge.mkdir()
    data = {"context_chunks": [], "candidate_claims": [], "canonical_facts": []}
    for side, start, end in (
        ("East", "2026-01-03", "2026-01-24"),
        ("West", "2026-01-24", None),
    ):
        stamp = "2026-01-16"
        text = f"Linden aisle {side}"
        fields = dict(
            subject="Linden",
            predicate="aisle",
            object_text=side,
            confidence=1.0,
            created_at=stamp,
            updated_at=stamp,
        )
        data["context_chunks"].append(
            dict(
                chunk_id="ch" + side,
                source_type="text",
                source_ref="sample-" + side,
                body=text,
                source_hash=sha256(text.encode()).hexdigest(),
                created_at=stamp,
                updated_at=stamp,
                state="enrichable",
            )
        )
        data["candidate_claims"].append(
            dict(
                **fields,
                claim_id="cl" + side,
                chunk_id="ch" + side,
                claim_scope="books",
                status="promoted",
                promoted_to_fact_id=side,
            )
        )
        data["canonical_facts"].append(
            dict(
                **fields,
                fact_id=side,
                fact_scope="books",
                source_claim_id="cl" + side,
                valid_from=start,
                valid_to=end,
                contradiction_count=0,
            )
        )
    db_utils.write_extended_memory_files(str(seed), data)
    with db_utils.get_conn(source) as c:
        db_utils.import_remote_bridge_data(c, str(seed), {})
        db_utils.write_extended_memory_files(
            str(bridge), bridge_sync_worker._export_extended_memory(c)
        )
    with db_utils.get_conn(target) as c:
        db_utils.import_remote_bridge_data(c, str(bridge), {})
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        assert dict(
            c.execute(
                "SELECT fact_id, valid_from FROM canonical_facts WHERE subject='Linden'"
            )
        ) == {"East": "2026-01-03", "West": "2026-01-24"}
        db_utils.create_task_with_ledger(c, "T", "Linden aisle", EARLY)
    with db_utils.get_conn(target) as c:
        yield c


def visible(conn, monkeypatch, at, task=None):
    monkeypatch.setattr(context_packer, "now_iso", lambda: at)
    pack = context_packer.build_context_pack(conn, target_ref=task)
    assert pack["persisted"]
    body = conn.execute(
        "SELECT body FROM context_packs WHERE pack_id=?", (pack["pack_id"],)
    ).fetchone()[0]
    assert body == pack["body"]
    # Raw [CHUNK] text is not a trusted [FACT].
    return [
        line.split("[FACT] Linden aisle ")[1].split()[0]
        for line in body.splitlines()
        if "[FACT] Linden aisle " in line
    ]


@pytest.mark.parametrize("task", [None, "T"])
def test_scheduled_change_on_import(imported, monkeypatch, task):
    assert visible(imported, monkeypatch, EARLY, task) == ["East"]
    assert visible(imported, monkeypatch, "2026-01-23T23:59:59.999999Z", task) == [
        "East"
    ]
    assert visible(imported, monkeypatch, BOUNDARY, task) == ["West"]


@pytest.mark.parametrize(
    "start, end",
    [
        ("20260120", "2026-01-24"),
        ("2026-01-20t02:00:00+02:00", "20260124"),
        ("2026-01-20T00:00:00+0000", "2026-01-24T02:00:00+0200"),
        ("2026-01-20", "2026-01-24t00:00:00Z"),
    ],
)
def test_imported_iso_bounds_before_candidate_limit(imported, monkeypatch, start, end):
    # A single slot makes either a premature LIMIT or an invalid date visible.
    monkeypatch.setattr(context_packer, "_MAX_FACT_CANDIDATES", 1)
    rows = [
        dict(
            fact_id=key, subject="Linden", predicate="aisle", object_text=key,
            confidence=1.0, source_claim_id="clEast", updated_at=EARLY,
            valid_from=lower, valid_to=upper,
        )
        for key, lower, upper in [
            ("A", "not-a-date", None),
            ("B", None, "not-a-date"),
            ("C", None, "20260119"),
            ("D", "20260125", None),
            ("East", start, end),
        ]
    ]
    assert db_utils.import_canonical_facts(imported, rows) == len(rows)
    assert visible(imported, monkeypatch, "2026-01-19T23:59:59.999999Z") == []
    assert visible(imported, monkeypatch, EARLY) == ["East"]
    assert visible(imported, monkeypatch, "2026-01-23T23:59:59.999999Z") == ["East"]
    assert visible(imported, monkeypatch, BOUNDARY) == ["West"]


def test_scheduled_expiry_with_offset(imported, monkeypatch):
    end = "2026-01-20T02:00:00.001000+02:00"
    result = govern_fact(imported, "East", "invalidate", effective_at=end)
    assert result["changed"]
    assert visible(imported, monkeypatch, EARLY) == ["East"]
    assert visible(imported, monkeypatch, "2026-01-20T00:00:00.001000Z") == []


@pytest.mark.parametrize(
    "changes",
    [
        {"valid_from": "unknown"},
        {"valid_to": "unknown"},
        {"source_claim_id": None},
        {"superseded_by_fact_id": "West"},
        {"contradiction_count": 1},
    ],
)
def test_bad_dates_and_existing_filters(imported, monkeypatch, changes):
    field, value = next(iter(changes.items()))
    imported.execute(
        f"UPDATE canonical_facts SET {field}=? WHERE fact_id='East'", (value,)
    )
    assert visible(imported, monkeypatch, EARLY) == []


def test_missing_provenance_cannot_displace_supported_fact(imported, monkeypatch):
    imported.executemany(
        """INSERT INTO canonical_facts
           (fact_id, subject, predicate, object_text, object_type, fact_scope,
            provenance_summary, confidence, validation_mode, created_at, updated_at)
           VALUES (?, 'Linden', 'aisle', 'unsupported', 'text', 'books',
                   'no evidence', 1, 'manual', ?, ?)""",
        (
            (f"orphan{i}", EARLY, EARLY)
            for i in range(context_packer._MAX_FACT_CANDIDATES)
        ),
    )
    assert visible(imported, monkeypatch, EARLY) == ["East"]
    imported.execute("UPDATE canonical_facts SET source_claim_id=NULL WHERE fact_id='East'")
    assert visible(imported, monkeypatch, EARLY) == []
    imported.execute(
        """INSERT INTO provenance_links
           (provenance_id, subject_kind, subject_ref, source_kind, source_ref, confidence, created_at)
           VALUES ('proof', 'fact', 'East', 'chunk', 'chEast', 1, ?)""",
        (EARLY,),
    )
    assert visible(imported, monkeypatch, EARLY) == ["East"]


def test_scheduled_rows_do_not_starve_current_fact(imported, monkeypatch):
    imported.executemany(
        """INSERT INTO canonical_facts
           (fact_id, subject, predicate, object_text, object_type, fact_scope,
            provenance_summary, confidence, validation_mode, created_at, updated_at, valid_from, source_claim_id)
           VALUES (?, 'Linden', 'aisle', ?, 'text', 'books', 'scheduled', 1,
                   'manual', ?, ?, ?, 'clWest')""",
        (
            (f"future{i}", str(i), EARLY, EARLY, BOUNDARY)
            for i in range(context_packer._MAX_FACT_CANDIDATES + 1)
        ),
    )
    assert visible(imported, monkeypatch, EARLY) == ["East"]


def test_expiring_rows_at_the_boundary_do_not_hide_next_fact(imported, monkeypatch):
    imported.executemany(
        """INSERT INTO canonical_facts
           (fact_id, subject, predicate, object_text, object_type, fact_scope,
            provenance_summary, confidence, validation_mode, created_at, updated_at, valid_to, source_claim_id)
           VALUES (?, 'Other', 'table', ?, 'text', 'books', 'ending', 1,
                   'manual', ?, ?, ?, 'clEast')""",
        (
            (f"expiring{i}", str(i), EARLY, EARLY, BOUNDARY)
            for i in range(context_packer._MAX_FACT_CANDIDATES)
        ),
    )
    # A neighboring active fact outranks these rows until the exact handoff.
    imported.execute(
        "UPDATE canonical_facts SET updated_at=? WHERE fact_id='East'", (BOUNDARY,)
    )
    assert visible(imported, monkeypatch, "2026-01-23T23:59:59.999999Z", "T") == [
        "East"
    ]
    assert visible(imported, monkeypatch, BOUNDARY) == ["West"]
