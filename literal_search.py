#!/usr/bin/env python3
"""Literal substring search over the authoritative tables — a dedup gate.

WHY THIS EXISTS
---------------
FTS5 cannot answer "does this exact text already exist?" and the failure is
silent. Three independent reasons, all measured:

1. ``fts_query(raw, join="OR")`` is the default and caps nothing. With many
   OR'd terms, BM25 ranks by the SUM of per-term contributions, so a long row
   matching many terms weakly outranks the short row matching the phrase
   exactly. Under ``LIMIT pool_size`` the exact row falls off the end and the
   caller sees zero.
2. ``memory_fts`` indexes ``observations_text`` — an AGGREGATE of every
   observation on an entity. The index therefore cannot point at WHICH
   observation matched, and an entity with many observations is structurally
   favoured over a precise one.
3. ``find_by_title`` does substring work but gates on confidence and reports
   ``hidden_low_confidence`` — i.e. it may legitimately withhold a row. A
   dedup gate must never withhold.

A false zero here is expensive in one specific way: it licenses writing a
duplicate. The caller asked "is this already recorded?", got "no", and wrote
it again.

WHAT THIS DOES DIFFERENTLY
--------------------------
* LITERAL, not tokenised: parameterised ``instr(col, ?) > 0``. No tokenizer,
  no stemming, no diacritic folding, no ranking, no pool cap, no gating.
* FULL DENOMINATORS: every result carries how many rows were scanned per
  target. "0 matches" is only meaningful next to "out of 12 345 scanned",
  otherwise it is indistinguishable from a broken query — the whole point.
* AUTHORITATIVE TABLES ONLY: never the FTS shadow tables. Not because they
  lag — triggers (memory_fts_ai / memory_fts_obs_ai / ...) keep memory_fts
  in sync on write — but because they store the AGGREGATE and the tokenised
  form, so they cannot answer which row literally contains the text.

NOT A SEARCH RANKER. It answers presence/absence with an auditable
denominator. Use FTS for relevance; use this before writing.

CASE FOLDING — READ THIS
------------------------
SQLite's built-in ``lower()`` is ASCII-only. On Cyrillic it is a no-op, so
``instr(lower(col), lower(?))`` silently degrades to a case-SENSITIVE search
and reports a confident zero. Existing code does exactly that at
debate_retrieval.py:268-269. Therefore:

* the default here is EXACT (case-sensitive) matching, which is correct and
  honest for a dedup gate;
* ``fold_ascii_case=True`` is offered for ASCII needles only, and the result
  carries an explicit warning whenever the needle contains a non-ASCII
  character, because the fold cannot apply to it.
"""

from __future__ import annotations

from typing import Any

# Each target names one authoritative table, the column carrying its identity
# in output, and the text columns worth scanning. FTS shadow tables are
# deliberately absent: they are derived, and a dedup gate must read the source.
#
# (target, table, id_expr, label_expr, join_sql, text_columns)
TARGETS: tuple[tuple[str, str, str, str, str, tuple[str, ...]], ...] = (
    (
        "observations",
        "observations o",
        "o.id",
        "COALESCE(e.name, '?')",
        "LEFT JOIN entities e ON e.id = o.entity_id",
        ("o.content",),
    ),
    ("entities", "entities e", "e.id", "e.name", "", ("e.name",)),
    (
        "tasks",
        "tasks t",
        "t.id",
        "COALESCE(t.title, t.id)",
        "",
        ("t.title", "t.description", "t.notes"),
    ),
    (
        "debate_messages",
        "debate_messages m",
        "m.msg_id",
        "m.topic_id || ' / ' || m.role",
        "",
        ("m.body",),
    ),
    (
        "canonical_facts",
        "canonical_facts f",
        "f.fact_id",
        "f.subject || ' ' || f.predicate",
        "",
        ("f.object_text",),
    ),
    (
        "candidate_claims",
        "candidate_claims c",
        "c.claim_id",
        "c.subject || ' ' || c.predicate",
        "",
        ("c.object_text",),
    ),
)

TARGET_NAMES: tuple[str, ...] = tuple(t[0] for t in TARGETS)

SNIPPET_RADIUS = 60
DEFAULT_LIMIT = 50
MAX_LIMIT = 500


class LiteralSearchError(ValueError):
    """Raised for a caller error — never for an empty result."""


def _snippet(text: str, offset_1based: int, radius: int = SNIPPET_RADIUS) -> str:
    """Return text around the hit. offset is SQLite's 1-based char position."""
    i = max(0, offset_1based - 1)
    start = max(0, i - radius)
    end = min(len(text), i + radius)
    out = text[start:end].replace("\n", " ").replace("\r", " ")
    return ("…" if start > 0 else "") + out.strip() + ("…" if end < len(text) else "")


def _table_exists(conn, table: str) -> bool:
    bare = table.split()[0]
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (bare,)
    ).fetchone()
    return row is not None


def find_literal(
    conn,
    needle: str,
    *,
    targets: list[str] | tuple[str, ...] | None = None,
    limit: int = DEFAULT_LIMIT,
    fold_ascii_case: bool = False,
) -> dict[str, Any]:
    """Find rows whose text literally contains ``needle``.

    Args:
        conn: an open sqlite3 connection. Only SELECT/COUNT is issued.
        needle: the literal substring. Not tokenised, not escaped-as-pattern —
            ``%`` and ``_`` are ordinary characters here, unlike LIKE.
        targets: which authoritative targets to scan. None = all of
            ``TARGET_NAMES``. An unknown name is an error, not a silent skip:
            a dedup gate that quietly narrows its own scope is the defect it
            is supposed to prevent.
        limit: max hits RETURNED (1..500). Counts are never limited — the
            denominators and per-target match counts always cover everything
            scanned, so truncation can never be mistaken for absence.
        fold_ascii_case: also match case-insensitively via SQLite ``lower()``.
            ASCII-only by construction; see the module docstring.

    Returns:
        A dict carrying, alongside the hits, ``scanned`` and ``matched`` per
        target plus their totals — so a zero result states its own denominator.

    Raises:
        LiteralSearchError: empty needle, bad limit, or unknown target name.
    """
    if not isinstance(needle, str) or not needle:
        raise LiteralSearchError("needle must be a non-empty string")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise LiteralSearchError(f"limit must be an int >= 1, got {limit!r}")
    limit = min(limit, MAX_LIMIT)

    if targets is None:
        chosen = TARGET_NAMES
    else:
        unknown = [t for t in targets if t not in TARGET_NAMES]
        if unknown:
            raise LiteralSearchError(
                f"unknown target(s): {unknown}; known: {list(TARGET_NAMES)}"
            )
        chosen = tuple(dict.fromkeys(targets))  # de-dupe, keep caller's order

    warnings: list[str] = []
    non_ascii = any(ord(ch) > 127 for ch in needle)
    if fold_ascii_case and non_ascii:
        warnings.append(
            "fold_ascii_case=True but the needle contains non-ASCII characters; "
            "SQLite lower() is ASCII-only, so folding cannot apply to them and "
            "matching stays case-sensitive for those characters"
        )

    scanned: dict[str, int] = {}
    matched: dict[str, int] = {}
    skipped: dict[str, str] = {}
    hits: list[dict[str, Any]] = []

    for name, table, id_expr, label_expr, join_sql, cols in TARGETS:
        if name not in chosen:
            continue
        if not _table_exists(conn, table):
            # Recorded, never silent: an absent table means this target
            # contributed no denominator, which a reader must be able to see.
            skipped[name] = "table absent in this database"
            continue

        scanned[name] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

        preds, args = [], []
        for col in cols:
            preds.append(f"instr({col}, ?) > 0")
            args.append(needle)
            if fold_ascii_case:
                preds.append(f"instr(lower({col}), lower(?)) > 0")
                args.append(needle)
        where = " OR ".join(preds)

        matched[name] = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {where}", args
        ).fetchone()[0]

        if matched[name] == 0 or len(hits) >= limit:
            continue

        select_cols = ", ".join(cols)
        rows = conn.execute(
            f"SELECT {id_expr} AS _id, {label_expr} AS _label, {select_cols} "
            f"FROM {table} {join_sql} WHERE {where} LIMIT ?",
            (*args, limit - len(hits)),
        ).fetchall()
        for row in rows:
            row_id, label = row[0], row[1]
            for col, value in zip(cols, row[2:]):
                if not isinstance(value, str):
                    continue
                off = value.find(needle)
                if off < 0 and fold_ascii_case:
                    off = value.lower().find(needle.lower())
                if off < 0:
                    continue  # a sibling column carried the match
                hits.append(
                    {
                        "target": name,
                        "row_id": row_id,
                        "label": label,
                        "column": col.split(".")[-1],
                        "offset": off + 1,  # 1-based, same basis as instr()
                        "snippet": _snippet(value, off + 1),
                    }
                )

    total_scanned = sum(scanned.values())
    total_matched = sum(matched.values())
    return {
        "needle": needle,
        "case": "ascii-folded" if fold_ascii_case else "exact",
        "targets_requested": list(chosen),
        "targets_scanned": sorted(scanned),
        "targets_skipped": skipped,
        "scanned": scanned,
        "matched": matched,
        "total_scanned": total_scanned,
        "total_matched": total_matched,
        "hits": hits[:limit],
        "hits_returned": len(hits[:limit]),
        "hits_truncated": total_matched > len(hits[:limit]),
        "warnings": warnings,
    }


def format_literal_result(result: dict[str, Any]) -> str:
    """Render find_literal output as text that states its own denominators.

    Deliberately leads with scanned/matched: a reader must not be able to take
    "no hits" at face value without seeing what was searched.
    """
    lines = [
        f"find_literal({result['needle']!r}) · {result['case']}",
        f"  matched {result['total_matched']} of {result['total_scanned']} rows scanned",
    ]
    for name in result["targets_scanned"]:
        lines.append(
            f"    {name:18} {result['matched'].get(name, 0):>6} / "
            f"{result['scanned'].get(name, 0):<8}"
        )
    for name, why in (result.get("targets_skipped") or {}).items():
        lines.append(f"    {name:18} SKIPPED — {why}")
    for warn in result.get("warnings") or []:
        lines.append(f"  ! {warn}")
    if result["total_matched"] == 0:
        lines.append("  no literal occurrence in the scanned rows above")
        return "\n".join(lines)
    lines.append(
        f"  showing {result['hits_returned']}"
        + (" (truncated)" if result["hits_truncated"] else "")
    )
    for h in result["hits"]:
        lines.append(
            f"    [{h['target']}] {h['label']} · {h['column']}@{h['offset']}\n"
            f"      {h['snippet']}"
        )
    return "\n".join(lines)
