"""Project approved flat AI-XF 0.6.2 x-lab or local OKF 0.3 snapshots for SQL.

This optional reader requires PyYAML. It never opens a memory database, follows
a link, executes bundle content, or imports a grant.
"""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3

import yaml


SCHEMA = """
CREATE TABLE snapshot(snap INTEGER PRIMARY KEY, digest TEXT, evaluated_at TEXT);
CREATE TABLE concept(
    rev TEXT PRIMARY KEY, id TEXT NOT NULL, status TEXT, kind TEXT, visibility TEXT,
    lexical TEXT, quantity TEXT, cents INTEGER, instant TEXT,
    external_key TEXT COLLATE BINARY, days INTEGER, warning TEXT
);
CREATE TABLE member(snap INTEGER, id TEXT, rev TEXT, PRIMARY KEY(snap,id));
CREATE TABLE edge(rev TEXT, rel TEXT, target TEXT, PRIMARY KEY(rev,rel,target));
CREATE TABLE review(rev TEXT, actor TEXT, at TEXT, PRIMARY KEY(rev,actor,at));
CREATE VIEW review_event AS
    SELECT DISTINCT id, actor, at FROM concept JOIN review USING(rev);
CREATE TABLE advisory(
    rev TEXT PRIMARY KEY, generated_at TEXT, tier TEXT, freshness TEXT
);
CREATE TABLE source(rev TEXT, resource TEXT, PRIMARY KEY(rev,resource));
CREATE TABLE local_grant(id TEXT PRIMARY KEY);
"""


class Fields(yaml.BaseLoader):
    """Preserve scalar spellings, require unambiguous fields."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError("aliases outside the flat profile")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(node.value) != len(mapping):
            raise ValueError("duplicate YAML field")
        return mapping


def frontmatter(payload):
    lines = payload.decode("utf-8").splitlines()
    if not lines or lines[0] != "---":
        raise ValueError("frontmatter required")
    return yaml.load("\n".join(lines[1 : lines.index("---", 1)]), Loader=Fields)


def instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("expected an offset")
    return parsed.astimezone(timezone.utc)


def utc(value):
    return value.isoformat().replace("+00:00", "Z")


def values(data):
    kind = data["kind"]
    text = data.get("raw_value")
    if kind == "instant":
        try:
            return None, None, utc(instant(text)), None
        except (ValueError, TypeError):
            return None, None, None, "invalid-instant"
    if kind in {"amount", "quantity"}:
        # Keep lexical precision. No scientific notation, rounding, coercion,
        # context-dependent Decimal multiplication or SQLite REAL values.
        if isinstance(text, str) and re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", text):
            number = Decimal(text)
            if kind == "quantity":
                exact = format(number, "f")
                if "." in exact:
                    exact = exact.rstrip("0").rstrip(".")
                return exact if number else "0", None, None, None
            if data.get("unit") == "EUR":
                numerator, denominator = number.as_integer_ratio()
                cents, remainder = divmod(numerator * 100, denominator)
                if remainder == 0 and -(2**63) <= cents < 2**63:
                    return None, cents, None, None
        return None, None, None, "invalid-decimal"
    if kind not in {"terms", "reminder", "reference", "fact"}:
        raise ValueError("unknown projection kind")
    return None, None, None, None


def items(data, key):
    value = data.get(key) or []
    return value if isinstance(value, list) else [value]


def provenance(db, rev, data, at):
    generated = (data.get("generated") or {}).get("at")
    changed = instant(generated) if generated else None
    tier = "unverified"
    for event in items(data, "verified"):
        actor = event.get("by")
        if not actor or not event.get("at"):
            continue
        when = instant(event["at"])
        db.execute(
            "INSERT OR IGNORE INTO review VALUES (?,?,?)", (rev, actor, utc(when))
        )
        if changed is None or when < changed:
            continue
        if actor.startswith("human:") and actor[6:].strip():
            tier = "human-reviewed"
        elif tier == "unverified":
            tier = "machine-confirmed"
    freshness = "fresh"
    if "stale_after" in data:
        try:
            if at >= instant(data["stale_after"]):
                freshness = "stale"
        except (ValueError, TypeError):
            freshness = "malformed"
    db.execute(
        "INSERT INTO advisory VALUES (?,?,?,?)",
        (rev, utc(changed) if changed else None, tier, freshness),
    )
    for src in items(data, "sources"):
        if src.get("resource"):
            db.execute(
                "INSERT OR IGNORE INTO source VALUES (?,?)", (rev, src["resource"])
            )


def add(db, snap, data, payload, at, lab):
    key = data["id"] if lab else data["x-memory-id"]
    if not isinstance(key, str) or not key.strip():
        raise ValueError("missing concept identifier")
    rev = sha256(payload).hexdigest()
    db.execute("INSERT INTO member VALUES(?,?,?)", (snap, key, rev))
    if db.execute("SELECT 1 FROM concept WHERE rev=?", (rev,)).fetchone():
        return
    x = (
        data["x-lab"]
        if lab
        else {"kind": "fact", "raw_value": data.get("x-memory-value")}
    )
    visibility = x.get("visibility", "public")
    if visibility == "restricted":
        # A pointer to a withheld record is distinct from a missing target.
        x = {"kind": "reference"}
    elif visibility != "public":
        raise ValueError("unrecognized visibility")
    quantity, cents, stamp, warning = values(x)
    db.execute(
        "INSERT INTO concept VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            rev,
            key,
            data.get("status", "draft"),
            x["kind"],
            visibility,
            x.get("raw_value"),
            quantity,
            cents,
            stamp,
            x.get("source_key"),
            int(x["days"]) if "days" in x else None,
            warning,
        ),
    )
    if visibility == "restricted":
        return
    db.executemany(
        "INSERT INTO edge VALUES(?,?,?)",
        [(rev, item["rel"], item["to"]) for item in data.get("links", [])],
    )
    provenance(db, rev, data, at)


def read_folder(folder):
    files = {}
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("expected a local snapshot directory")
    for path in sorted(folder.iterdir()):
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("only regular, unlinked files in a flat snapshot")
        if path.name != "manifest.ai-xf.yaml" and path.suffix != ".md":
            raise ValueError("unexpected file in snapshot")
        files[path.name] = path.read_bytes()
    if frontmatter(files["index.md"]).get("okf_version") != "0.3":
        raise ValueError("expected OKF 0.3")
    if "manifest.ai-xf.yaml" in files:
        manifest = yaml.load(files["manifest.ai-xf.yaml"], Loader=Fields)
        if manifest.get("ai-xf") != "0.6.2" or not manifest.get("namespace"):
            raise ValueError("expected AI-XF 0.6.2 and a namespace")
        return manifest["namespace"], files
    return None, files


def project(db, snap, files, at, *, lab):
    fingerprint = sha256()
    for name, payload in sorted(files.items()):
        fingerprint.update(name.encode() + b"\0" + sha256(payload).digest())
    identity = (fingerprint.hexdigest(), utc(at))
    before = db.execute(
        "SELECT digest, evaluated_at FROM snapshot WHERE snap=?", (snap,)
    ).fetchone()
    if before:
        if before != identity:
            raise ValueError("an immutable snapshot changed")
        return
    db.execute("INSERT INTO snapshot VALUES (?,?,?)", (snap, *identity))
    for name, payload in files.items():
        if name not in ("index.md", "log.md", "manifest.ai-xf.yaml"):
            add(db, snap, frontmatter(payload), payload, at, lab)


def build(out, folders, at):
    os.close(os.open(out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with closing(sqlite3.connect(out)) as db:
            db.executescript(SCHEMA)
            with db:
                for snap, folder in enumerate(folders, 1):
                    namespace, files = read_folder(folder)
                    if snap == 1:
                        origin = namespace
                    elif origin != namespace:
                        raise ValueError(
                            "snapshots require a common profile and namespace"
                        )
                    project(db, snap, files, at, lab=namespace is not None)
    except BaseException:
        out.unlink()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("snapshots", type=Path, nargs="+")
    parser.add_argument("--at", type=instant, required=True)
    args = parser.parse_args()
    build(args.out, args.snapshots, args.at)


if __name__ == "__main__":
    main()
