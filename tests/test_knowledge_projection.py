"""SQL-only consumer checks for the two explicit, offline exchange profiles."""

from contextlib import closing
from hashlib import sha256
import json
import sqlite3

import pytest

pytest.importorskip("yaml")
from tools import export_okf, project_ai_xf as sql


NOW = "2026-12-08T09:00:00Z"


def record(path, **fields):
    path.write_text("---\n" + json.dumps(fields) + "\n---\n\nLibrary\n")


def snapshot(folder, namespace="library"):
    folder.mkdir()
    record(folder / "index.md", okf_version="0.3")
    (folder / "manifest.ai-xf.yaml").write_text(
        f'ai-xf: "0.6.2"\nnamespace: {namespace}\n'
    )


def test_okf_three_outcomes_and_changed_revision(tmp_path):
    facts = [
        dict(
            fact_id=key,
            subject="Books",
            predicate="shelf",
            object_text=key,
            object_type="text",
            fact_scope="books",
            updated_at=NOW,
            source_claim_id="claim",
        )
        for key in ["history", "edited", "expired"]
    ]
    snapshots = [tmp_path / "r1", tmp_path / "r2"]
    for number, folder in enumerate(snapshots):
        export_okf.export(facts, [f["fact_id"] for f in facts], folder)
        for key in ("history", "edited", "expired"):
            path = folder / export_okf.filename(key)
            meta = sql.frontmatter(path.read_bytes())
            when = "2026-12-08T08:59:59Z" if key == "edited" and not number else NOW
            meta["verified"] = {"by": "human:alice", "at": when}
            if key == "expired":
                meta["verified"] = [{"by": "process:desk", "at": when}]
                meta["stale_after"] = "2026-12-08T11:00:00+02:00"
            record(path, **meta)
    out = tmp_path / "reader.db"
    sql.build(out, snapshots, sql.instant(NOW))
    with closing(sqlite3.connect(out.as_uri() + "?mode=ro", uri=True)) as db:
        query = """SELECT id, tier, freshness FROM member JOIN advisory USING(rev)
                   WHERE snap=? ORDER BY id"""
        assert db.execute(query, (1,)).fetchall() == [
            ("edited", "unverified", "fresh"),
            ("expired", "machine-confirmed", "stale"),
            ("history", "human-reviewed", "fresh"),
        ]
        assert db.execute(query, (2,)).fetchone() == (
            "edited",
            "human-reviewed",
            "fresh",
        )
        assert db.execute("SELECT COUNT(*) FROM review").fetchone() == (4,)
        assert db.execute("SELECT COUNT(*) FROM local_grant").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM source").fetchone() == (4,)
        assert db.execute(
            "SELECT COUNT(*) FROM concept WHERE lexical=id"
        ).fetchone() == (4,)
        assert db.execute("SELECT COUNT(*) FROM member").fetchone() == (6,)
        assert db.execute("SELECT COUNT(*) FROM concept").fetchone() == (4,)
    with pytest.raises(FileExistsError):
        sql.build(out, snapshots, sql.instant(NOW))


def test_typed_history_and_deduplication(tmp_path):
    snapshots = [tmp_path / "old", tmp_path / "new"]
    for index, folder in enumerate(snapshots):
        snapshot(folder)
        record(
            folder / "days.md",
            id="terms",
            status="deprecated" if index else "stable",
            verified={"by": "human:reader", "at": NOW},
            **{"x-lab": {"kind": "terms", "days": "30"}},
        )
        record(
            folder / "money.md",
            id="10",
            stale_after="unknown",
            links=[{"rel": "points", "to": "absent"}],
            **{
                "x-lab": {
                    "kind": "amount",
                    "unit": "EUR",
                    "raw_value": "10.00",
                    "source_key": "002",
                }
            },
        )
        record(
            folder / "hidden.md",
            id="hidden",
            verified={"by": "human:private", "at": NOW},
            **{
                "x-lab": {
                    "kind": "terms",
                    "visibility": "restricted",
                    "days": 30,
                    "raw_value": "private",
                }
            },
        )
    out = tmp_path / "local.db"
    sql.build(out, snapshots, sql.instant(NOW))
    with closing(sqlite3.connect(out)) as db:
        rows = db.execute("""SELECT status, days FROM concept JOIN member USING(id,rev)
                          WHERE id='terms' ORDER BY snap""").fetchall()
        assert rows == [("stable", 30), ("deprecated", 30)]
        assert db.execute("SELECT COUNT(*) FROM review").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM review_event").fetchone() == (1,)
        assert db.execute(
            "SELECT lexical,days FROM concept WHERE id='hidden'"
        ).fetchone() == (None, None)
        assert db.execute("""SELECT lexical,cents,external_key,freshness,target FROM concept
              JOIN advisory USING(rev) JOIN edge USING(rev)""").fetchone() == (
            "10.00",
            1000,
            "002",
            "malformed",
            "absent",
        )
        _, files = sql.read_folder(snapshots[0])
        digest = sha256(files["days.md"]).hexdigest()
        assert db.execute(
            "SELECT rev FROM member WHERE snap=1 AND id='terms'"
        ).fetchone() == (digest,)
        sql.project(db, 1, dict(reversed(files.items())), sql.instant(NOW), lab=True)
        assert db.total_changes == 0
        files["days.md"] += b"\n"
        with pytest.raises(ValueError, match="immutable"):
            sql.project(db, 1, files, sql.instant(NOW), lab=True)


@pytest.mark.parametrize(
    "text",
    [
        "many",
        "1.001",
        "1e+4000",
        "92233720368547758.08",
        "NaN",
        "0.000000000000000000000000001",
    ],
)
def test_no_decimal_rounding_or_overflow(text):
    assert sql.values({"kind": "amount", "unit": "EUR", "raw_value": text}) == (
        None,
        None,
        None,
        "invalid-decimal",
    )


def test_quantity_and_instant():
    assert sql.values({"kind": "quantity", "raw_value": "300.00"})[0] == "300"
    assert (
        sql.values({"kind": "instant", "raw_value": "2026-12-08T11:00:00+02:00"})[2]
        == NOW
    )
    assert (
        sql.values({"kind": "instant", "raw_value": "2026-12-08T09:00:00"})[3]
        == "invalid-instant"
    )


@pytest.mark.parametrize(
    "case", ["namespace", "alias", "duplicate-key", "link", "duplicate-id"]
)
def test_ambiguous_snapshot_is_not_delivered(tmp_path, case):
    a, b = tmp_path / "a", tmp_path / "b"
    snapshot(a)
    snapshot(b, "other" if case == "namespace" else "library")
    record(a / "one.md", id="item", **{"x-lab": {"kind": "reference"}})
    target = b / "two.md"
    if case == "alias":
        target.write_text("---\nid: &item v\nx-lab: *item\n---\n")
    if case == "duplicate-key":
        target.write_text("---\nid: a\nid: b\nx-lab: {kind: reference}\n---\n")
    if case == "link":
        target.symlink_to(a / "one.md")
    if case == "duplicate-id":
        for path in (target, b / "three.md"):
            path.write_bytes((a / "one.md").read_bytes())
    out = tmp_path / "incomplete.db"
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        sql.build(out, [a, b], sql.instant(NOW))
    assert not out.exists()


def test_review_without_generation_is_only_a_historical_event(tmp_path):
    folder = tmp_path / "reviews"
    snapshot(folder)
    for key, actor in (("reader", "human:reader"), ("desk", "process:desk")):
        record(
            folder / f"{key}.md",
            id=key,
            verified={"by": actor, "at": NOW},
            **{"x-lab": {"kind": "reference"}},
        )
    out = tmp_path / "review.db"
    sql.build(out, [folder], sql.instant(NOW))
    with closing(sqlite3.connect(out)) as db:
        assert db.execute("SELECT COUNT(*) FROM review_event").fetchone() == (2,)
        assert db.execute("SELECT DISTINCT tier FROM advisory").fetchall() == [
            ("unverified",)
        ]


def test_empty_deadline_is_not_an_absent_deadline(tmp_path):
    folder = tmp_path / "deadlines"
    snapshot(folder)
    for key, extra in (("none", {}), ("empty", {"stale_after": ""})):
        record(
            folder / f"{key}.md",
            id=key,
            **{"x-lab": {"kind": "reference"}},
            **extra,
        )
    out = tmp_path / "review.db"
    sql.build(out, [folder], sql.instant(NOW))
    with closing(sqlite3.connect(out)) as db:
        assert dict(db.execute(
            "SELECT id, freshness FROM concept JOIN advisory USING(rev)"
        )) == {"none": "fresh", "empty": "malformed"}


def test_okf_preserves_unicode_line_breaks(tmp_path):
    text = "A\u0085B\u2028C\u2029D\U0001f4d6"
    fact = dict(
        fact_id="entry",
        subject="Books",
        predicate="label",
        object_text=text,
        object_type="text",
        fact_scope="catalogue",
        updated_at=NOW,
    )
    folder, out = tmp_path / "selected", tmp_path / "reader.db"
    export_okf.export([fact], ["entry"], folder)
    sql.build(out, [folder], sql.instant(NOW))
    with closing(sqlite3.connect(out)) as db:
        assert db.execute("SELECT lexical FROM concept").fetchone() == (text,)
