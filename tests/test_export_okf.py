"""Portable output from explicitly selected synthetic memory facts."""

from contextlib import closing
import json
import sqlite3

import pytest

import db_utils
from schema import init_db
from tools import export_okf


def test_select_from_real_canonical_export(tmp_path):
    source = str(tmp_path / "source.db")
    init_db(source)
    with closing(sqlite3.connect(source)) as conn:
        conn.row_factory = sqlite3.Row
        rows = [
            dict(fact_id=key, subject="Books", predicate="shelf", object_text=text)
            for key, text in [("../X", "A\n<script>"), ("B", "not selected")]
        ]
        assert db_utils.import_canonical_facts(conn, rows) == 2
        facts = db_utils.export_canonical_facts(conn)

    out = tmp_path / "bundle"
    export_okf.export(facts, ["../X"], out)
    assert len(list(out.iterdir())) == 2
    name = export_okf.filename("../X")
    assert name in (out / "index.md").read_text()
    text = (out / name).read_text()
    meta = json.loads(text.split("---\n")[1])
    assert meta["x-memory-id"] == "../X"
    assert meta["x-memory-value"] == "A\n<script>"
    assert "verified" not in meta and "sources" not in meta
    assert "not selected" not in text and "\n    <script>" in text
    with pytest.raises(FileExistsError):
        export_okf.export(facts, ["B"], out)
    assert (out / name).read_text() == text


def test_evidence_and_selected_replacement(tmp_path):
    shared = dict(
        subject="Books",
        predicate="shelf",
        object_type="text",
        fact_scope="catalogue",
        updated_at="2026-12-01",
    )
    facts = [
        dict(
            **shared,
            fact_id="A",
            object_text="East",
            source_claim_id="claim",
            valid_to="2026-12-02",
            superseded_by_fact_id="B",
        ),
        dict(**shared, fact_id="B", object_text="West", valid_from="2026-12-02"),
    ]
    refs = [dict(claim_id="claim", evidence_id="e1", excerpt="not shared")]
    out = tmp_path / "bundle"
    export_okf.export(facts, ["A", "B"], out, evidence=refs)
    text = (out / export_okf.filename("A")).read_text()
    meta = json.loads(text.split("---\n")[1])
    assert meta["sources"] == [{"resource": "SQLite evidence e1"}]
    assert meta["superseded_by"] == export_okf.filename("B")
    assert meta["status"] == "deprecated"
    assert meta["stale_after"] == "2026-12-02T00:00:00Z"
    assert "not shared" not in text
    for keys in ([], ["missing"], ["A", "A"]):
        with pytest.raises(ValueError):
            export_okf.export(facts, keys, tmp_path / "invalid")
    with pytest.raises(ValueError, match="duplicate"):
        export_okf.export(facts * 2, ["A"], tmp_path / "invalid")
    with pytest.raises(ValueError):
        export_okf.export(
            [facts[0], dict(facts[1], updated_at="bad")],
            ["A", "B"],
            tmp_path / "invalid",
        )
    assert not (tmp_path / "invalid").exists()
