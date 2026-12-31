"""Opt-in exact canonical-fact successor lookup. No mutation or action authority.

Scope, expected manifest revision, signing key and current-state callbacks must
be supplied by independent trusted callers. See docs/successor_resolver.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import sqlite3

from context_guard import _key, _proof
from context_packer import _fact_is_current

__all__ = ["Scope", "Authorization", "Decision", "capture", "digest", "resolve"]


def _canonical(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def digest(value):
    return sha256(_canonical(value)).hexdigest()


def _time(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timezone required")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class Scope:
    fact_scope: str
    subject: str
    predicate: str


@dataclass(frozen=True)
class Authorization:
    scope: Scope
    revision: str
    expires_at: str


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str
    successor_id: str | None = None
    successor_digest: str | None = None
    manifest_digest: str | None = None


def _has_active_contradiction(conn, fact_id):
    """Treat either endpoint of an active contradiction as contested.

    The cached canonical_facts.contradiction_count may be stale. Do not select
    other fact contents, even if the linked identity is outside the scope.
    """
    return bool(
        conn.execute(
            "SELECT 1 FROM main.knowledge_links WHERE active=1 "
            "AND relation_type='contradicts' AND "
            "((subject_kind='fact' AND subject_ref=?) OR "
            "(object_kind='fact' AND object_ref=?)) LIMIT 1",
            (fact_id, fact_id),
        ).fetchone()
    )


def capture(conn: sqlite3.Connection, scope: Scope, limit: int = 1024):
    """Read an explicit scoped SQLite snapshot; no hidden connection or writes.

    A caller-owned transaction and query_only=ON are mandatory. Direct chunk
    evidence is checked using the same profile as context_guard. Unsupported or
    incomplete evidence fails closed. Rows must never be treated as an ACL.
    """
    if (
        not conn.in_transaction
        or conn.row_factory is not sqlite3.Row
        or conn.execute("PRAGMA query_only").fetchone()[0] != 1
        or type(limit) is not int
        or not 1 <= limit <= 4096
        or not all(_key(k) for k in (scope.fact_scope, scope.subject, scope.predicate))
    ):
        raise ValueError("invalid read-only snapshot")
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM main.sqlite_schema WHERE type='table'")
    }
    if (
        not {"canonical_facts", "knowledge_links", "provenance_links", "context_chunks"}
        <= tables
    ):
        raise ValueError("unsupported schema")
    rows = conn.execute(
        "SELECT * FROM main.canonical_facts WHERE fact_scope=? AND subject=? "
        "AND predicate=? ORDER BY fact_id LIMIT ?",
        (scope.fact_scope, scope.subject, scope.predicate, limit + 1),
    ).fetchall()
    if len(rows) > limit:
        raise ValueError("incomplete scope")
    result = []
    for raw in rows:
        fact = dict(raw)
        key = fact["fact_id"]
        if not _key(key):
            raise ValueError("bad identity")
        if _has_active_contradiction(conn, key):
            raise ValueError("active contradiction")
        # A conflicting active native edge cannot be ignored even if a signed
        # pointer names just one of the alternatives.
        forward = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM main.knowledge_links WHERE subject_kind='fact' "
                "AND subject_ref=? AND relation_type='superseded_by' AND active=1 "
                "ORDER BY link_id",
                (key,),
            )
        ]
        reverse = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM main.knowledge_links WHERE object_kind='fact' "
                "AND object_ref=? AND relation_type='supersedes' AND active=1 "
                "ORDER BY link_id",
                (key,),
            )
        ]
        pointer = fact["superseded_by_fact_id"]
        if pointer is None:
            if forward or reverse:
                raise ValueError("native pointer conflict")
        elif (
            not _key(pointer)
            or len(forward) != 1
            or len(reverse) != 1
            or forward[0]["object_kind"] != "fact"
            or reverse[0]["subject_kind"] != "fact"
            or forward[0]["object_ref"] != pointer
            or reverse[0]["subject_ref"] != pointer
        ):
            raise ValueError("native edge missing or ambiguous")
        result.append(
            {
                "fact": fact,
                "proof": _proof(conn, fact),
                "outgoing": forward,
                "reciprocal": reverse,
            }
        )
    return result


def resolve(
    conn: sqlite3.Connection,
    *,
    authorization: Authorization,
    current_authorization,
    current_snapshot,
    manifest_bytes: bytes,
    signature: str,
    trust_key: bytes,
    expected_manifest_sha256: str,
    expected_epoch: str,
    old_id: str,
    now: datetime,
    max_age_seconds: int = 300,
    max_depth: int = 64,
) -> Decision:
    """Resolve an exact old fact to a unique current fact, or return HOLD.

    Manifest HMAC is symmetric; no claim of non-repudiation. Signed evidence
    must originate outside this search operation. PASS returns no fact text
    and cannot be used as approval of an action.
    """

    def hold(reason):
        return Decision("HOLD", reason)

    try:
        if (
            now.tzinfo is None
            or len(trust_key) < 32
            or not _key(old_id)
            or type(max_age_seconds) is not int
            or max_age_seconds < 1
            or type(max_depth) is not int
            or not 1 <= max_depth <= 256
        ):
            return hold("invalid-arguments")
        if not hmac.compare_digest(
            sha256(manifest_bytes).hexdigest(), expected_manifest_sha256
        ):
            return hold("manifest-revision")
        if not hmac.compare_digest(
            hmac.new(trust_key, manifest_bytes, sha256).hexdigest(), signature
        ):
            return hold("manifest-signature")
        expected = (expected_epoch, expected_manifest_sha256)
        if current_snapshot() != expected:
            return hold("snapshot-revision")
        m = json.loads(manifest_bytes)
        scope = authorization.scope
        if (
            _canonical(m) != manifest_bytes
            or m.get("schema") != 1
            or m.get("complete") is not True
            or m["epoch"] != expected_epoch
            or m["scope"] != [scope.fact_scope, scope.subject, scope.predicate]
        ):
            return hold("manifest-scope")
        age = now - _time(m["captured_at"])
        if age < timedelta(0) or age > timedelta(seconds=max_age_seconds):
            return hold("snapshot-stale")
        if (
            current_authorization() != authorization
            or m["policy_revision"] != authorization.revision
            or now >= _time(authorization.expires_at)
        ):
            return hold("authorization")
        rows = capture(conn, scope)
        if digest(rows) != m["rows_digest"]:
            return hold("snapshot-content")
        by_id = {r["fact"]["fact_id"]: r for r in rows}
        if len(by_id) != len(rows):
            return hold("duplicate")
        anchors = [a for a in m["anchors"] if a["fact_id"] == old_id]
        if len(anchors) != 1:
            return hold("anchor")
        node, fingerprint = old_id, anchors[0]["fingerprint"]
        seen = set()
        for _ in range(max_depth + 1):
            if node in seen:
                return hold("cycle")
            seen.add(node)
            row = by_id.get(node)
            if row is None:
                if _has_active_contradiction(conn, node):
                    return hold("active-contradiction")
                # A missing authorized row is not the same as a deleted identity.
                # Detect reuse outside scope and unresolved native outgoing links
                # without reading or returning their contents.
                if conn.execute(
                    "SELECT 1 FROM main.canonical_facts WHERE fact_id=?", (node,)
                ).fetchone():
                    return hold("identity-outside-scope")
                if conn.execute(
                    "SELECT 1 FROM main.knowledge_links WHERE active=1 AND "
                    "((subject_kind='fact' AND subject_ref=? AND relation_type='superseded_by') OR "
                    "(object_kind='fact' AND object_ref=? AND relation_type='supersedes')) LIMIT 1",
                    (node, node),
                ).fetchone():
                    return hold("unresolved-native-link")
            if row is not None and digest(row) != fingerprint:
                return hold("identity-mismatch")
            edges = [
                e
                for e in m["edges"]
                if e["from_id"] == node and e["from_fingerprint"] == fingerprint
            ]
            if len(edges) > 1:
                return hold("branch")
            if edges:
                e = edges[0]
                if row is not None:
                    fact = row["fact"]
                    if (
                        fact["superseded_by_fact_id"] != e["to_id"]
                        or fact["valid_to"] is None
                        or _time(fact["valid_to"]) > now
                    ):
                        return hold("pointer-conflict")
                node, fingerprint = e["to_id"], e["to_fingerprint"]
                continue
            if row is None:
                return hold("dangling")
            fact = row["fact"]
            if fact["superseded_by_fact_id"] is not None:
                return hold("missing-edge")
            if not _fact_is_current(fact, now) or _time(fact["updated_at"]) > now:
                return hold("not-current")
            if current_authorization() != authorization:
                return hold("authorization-changed")
            if current_snapshot() != expected:
                return hold("snapshot-changed")
            return Decision(
                "PASS",
                "exact-current-successor",
                node,
                fingerprint,
                expected_manifest_sha256,
            )
        return hold("depth")
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        sqlite3.Error,
        OverflowError,
    ):
        return hold("invalid-or-unavailable-evidence")
    except Exception:
        return hold("authority-unavailable")
