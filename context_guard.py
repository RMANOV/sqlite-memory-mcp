"""Opt-in, read-only inputs for a caller-owned SQLite transaction.

Use an explicit main database, sqlite3.Row, and a fresh transaction. Compare the
result with independently issued requirements. Recheck under BEGIN IMMEDIATE
at the local effect, including the caller's own rule revision and expiry.
A digest alone cannot detect an intervening change that was later reversed.
"""
from __future__ import annotations

import json
import sqlite3
import unicodedata
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any

from context_packer import MAX_FACT_CANDIDATE_LIMIT, _fact_is_current, build_context_pack

__all__ = ["fresh_pack", "exact_state"]

# Only the explicit main database may supply the state being compared.
_REQUIRED = {
    "tasks": "id title type updated_at",
    "task_entity_links": "task_id entity_id",
    "entities": "id name",
    "canonical_facts": "fact_id subject predicate object_text fact_scope source_claim_id "
                       "valid_from valid_to superseded_by_fact_id contradiction_count updated_at",
    "provenance_links": "provenance_id subject_kind subject_ref source_kind source_ref",
    "context_chunks": "chunk_id source_type source_ref body source_hash state",
}


def _key(value: str) -> bool:
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and not any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value))


def _one(conn, sql, key):
    rows = conn.execute(sql, (key,)).fetchmany(2)
    if len(rows) != 1:
        raise ValueError("Missing or ambiguous source")
    return dict(rows[0])


def _task(conn, target_ref):
    if not conn.in_transaction or conn.row_factory is not sqlite3.Row:
        raise ValueError("Expected an explicit transaction and sqlite3.Row")
    if not _key(target_ref):
        raise ValueError("Invalid task reference")
    # The existing packer uses unqualified names. Do not allow table shadowing.
    if conn.execute("SELECT 1 FROM temp.sqlite_schema WHERE type IN ('table','view')").fetchone():
        raise ValueError("Unexpected temporary relations")
    tables = {r[0] for r in conn.execute("SELECT name FROM main.sqlite_schema WHERE type='table'")}
    for table, names in _REQUIRED.items():
        if table not in tables:
            raise ValueError("Missing source table")
        columns = {r[1] for r in conn.execute(f"PRAGMA main.table_info({table})")}
        if not columns.issuperset(names.split()):
            raise ValueError("Unsupported source schema")
    task = _one(conn, "SELECT * FROM main.tasks WHERE id=?", target_ref)
    if task["type"] != "task" or task["id"] != target_ref or not _key(task["title"]):
        raise ValueError("Expected a task")
    return task


def fresh_pack(conn: sqlite3.Connection, target_ref: str, *,
               fact_candidate_limit: int = 1000) -> dict[str, Any]:
    """Build an unpersisted executor pack. No alternate DB, saved pack or retry."""
    if type(fact_candidate_limit) is not int or not 1 <= fact_candidate_limit <= MAX_FACT_CANDIDATE_LIMIT:
        raise ValueError("Invalid candidate budget")
    try:
        _task(conn, target_ref)
        pack = build_context_pack(conn, pack_type="executor", target_ref=target_ref,
                                  token_budget=4000, persist=False,
                                  fact_candidate_limit=fact_candidate_limit)
        if pack["fact_coverage"]["scope_ok"] is not True:
            raise ValueError("Unresolved task scope")
        return pack
    except (sqlite3.Error, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Unable to read task pack") from exc


def _proof(conn, fact):
    # This profile supports direct chunk evidence only. A pointer to an
    # unknown source or a second unsupported path cannot be ignored.
    if fact["source_claim_id"] is not None or fact["contradiction_count"] != 0:
        raise ValueError("Unsupported or disputed fact")
    links = conn.execute(
        "SELECT * FROM main.provenance_links WHERE subject_kind='fact' "
        "AND subject_ref=? ORDER BY provenance_id", (fact["fact_id"],)
    ).fetchall()
    if not links:
        raise ValueError("Missing fact evidence")
    sources = []
    seen = set()
    for row in links:
        link = dict(row)
        if (link["source_kind"] != "chunk" or not _key(link["source_ref"])
                or not _key(link["provenance_id"])):
            raise ValueError("Unsupported provenance")
        if link["source_ref"] in seen:
            raise ValueError("Ambiguous chunk evidence")
        seen.add(link["source_ref"])
        chunk = _one(conn, "SELECT * FROM main.context_chunks WHERE chunk_id=?", link["source_ref"])
        body = chunk["body"]
        if (chunk["chunk_id"] != link["source_ref"] or not _key(chunk["source_ref"])
                or not _key(chunk["source_type"]) or not isinstance(body, str) or not body.strip()
                or chunk["state"] not in ("no_enrich", "frozen", "enrichable")):
            raise ValueError("Unavailable chunk")
        digest = sha256(body.encode("utf-8")).hexdigest()
        if chunk["source_hash"] not in (digest, "sha256:" + digest):
            raise ValueError("Chunk content mismatch")
        sources.append([link, chunk])
    return sources


def exact_state(conn: sqlite3.Connection, target_ref: str, fact_ids: list[str]) -> str:
    """Bind the current task, direct entity links and 1–6 exact facts to their chunks.

    Only the lowercase digest leaves the module. This is a state comparison,
    never an authorization, a global change counter or a substitute for scope.
    """
    if (not isinstance(fact_ids, list) or not 1 <= len(fact_ids) <= 6
            or not all(map(_key, fact_ids)) or len(set(fact_ids)) != len(fact_ids)):
        raise ValueError("Invalid required fact IDs")
    try:
        task = _task(conn, target_ref)
        entities = []
        for link in conn.execute(
            "SELECT * FROM main.task_entity_links WHERE task_id=? ORDER BY entity_id", (target_ref,)
        ):
            entity = _one(conn, "SELECT * FROM main.entities WHERE id=?", link["entity_id"])
            entities.append([dict(link), entity])
        facts = []
        for key in sorted(fact_ids):
            fact = _one(conn, "SELECT * FROM main.canonical_facts WHERE fact_id=?", key)
            if (fact["fact_id"] != key or fact["superseded_by_fact_id"] is not None
                    or any(fact[k] is not None and not _key(fact[k]) for k in ("valid_from", "valid_to"))):
                raise ValueError("Invalid or replaced fact")
            facts.append((fact, _proof(conn, fact)))
        payload = json.dumps(["direct-chunks-v1", task, entities, facts], sort_keys=True,
                             ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        digest = sha256(payload.encode("utf-8")).hexdigest()
        # Check after reading and hashing all sources. Time advances under a write lock.
        now = datetime.now(timezone.utc)
        if not all(_fact_is_current(fact, now) for fact, _ in facts):
            raise ValueError("Fact is not current")
        return digest
    except (sqlite3.Error, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Unable to establish current state") from exc
