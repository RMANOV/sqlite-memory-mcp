"""Write explicitly selected canonical facts to a fresh, local OKF 0.3 directory.

Input is JSON from db_utils.export_canonical_facts. No connection to a database,
automatic discovery, publication, executable Markdown, or approval transfer.
"""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil


def timestamp(raw):
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def filename(key):
    return "fact-" + sha256(key.encode()).hexdigest() + ".md"


def render(fact, selected, evidence):
    key = fact["fact_id"]
    title = (
        " ".join(fact["subject"].split()) + " / " + " ".join(fact["predicate"].split())
    )
    changed = timestamp(fact["updated_at"])
    replacement = fact.get("superseded_by_fact_id")
    # These are references, never claims of review or permission. No excerpts,
    # raw file names, URLs or document bodies from evidence are copied.
    claim = fact.get("source_claim_id")
    meta = {
        "type": "Canonical fact",
        "title": title,
        "x-memory-id": key,
        "x-memory-scope": fact["fact_scope"],
        "x-memory-object-type": fact["object_type"],
        "x-memory-value": fact["object_text"],
        "x-memory-conflicts": int(fact.get("contradiction_count") or 0),
        "generated": {"at": changed, "by": "process:sqlite-memory-mcp"},
        "status": "deprecated" if replacement else "draft",
    }
    if claim:
        meta["x-memory-claim"] = claim
        refs = sorted(evidence.get(claim, ()))
        if refs:
            meta["sources"] = [{"resource": "SQLite evidence " + ref} for ref in refs]
        else:
            meta["sources"] = [{"resource": "SQLite claim " + claim}]
    if fact.get("valid_from"):
        meta["x-memory-valid-from"] = timestamp(fact["valid_from"])
    if fact.get("valid_to"):
        meta["stale_after"] = timestamp(fact["valid_to"])
    if replacement in selected:
        meta["superseded_by"] = filename(replacement)
    # A flow mapping is valid YAML 1.2. Indent all record text as a Markdown
    # code block so embedded links and HTML are data rather than instructions.
    body = "\n".join(
        "    " + line
        for field in ("subject", "predicate", "object_text")
        for line in fact[field].splitlines()
    )
    # Keep Unicode text literal except for line breaks a YAML reader may fold.
    header = json.dumps(meta, ensure_ascii=False, sort_keys=True)
    for separator in ("\u0085", "\u2028", "\u2029"):
        header = header.replace(separator, f"\\u{ord(separator):04x}")
    return f"---\n{header}\n---\n\n{body}\n"


def export(facts, keys, out, *, evidence=()):
    selected = set(keys)
    if (
        not keys
        or len(keys) != len(selected)
        or not all(isinstance(k, str) and k.strip() for k in keys)
    ):
        raise ValueError("specify each selected fact exactly once")
    by_key = {}
    for fact in facts:
        key = fact["fact_id"]
        if key in selected:
            if key in by_key:
                raise ValueError("duplicate fact")
            by_key[key] = fact
    if selected != by_key.keys():
        raise ValueError("missing selected fact")
    refs = {}
    for item in evidence:
        refs.setdefault(item["claim_id"], set()).add(item["evidence_id"])
    out.mkdir(mode=0o700, exist_ok=False)
    try:
        index = [
            "---",
            'okf_version: "0.3"',
            "---",
            "# Selected canonical facts",
            "",
            "Local evidence for review. No permissions or approvals are conveyed.",
            "",
        ]
        for pos, key in enumerate(sorted(selected), 1):
            name = filename(key)
            (out / name).write_text(
                render(by_key[key], selected, refs), encoding="utf-8"
            )
            index.append(f"- [Fact {pos}]({name})")
        (out / "index.md").write_text("\n".join(index) + "\n", encoding="utf-8")
    except BaseException:
        shutil.rmtree(out)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("facts", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--fact-id", action="append", required=True)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    evidence = (
        json.loads(args.evidence.read_text(encoding="utf-8")) if args.evidence else []
    )
    export(
        json.loads(args.facts.read_text(encoding="utf-8")),
        args.fact_id,
        args.out,
        evidence=evidence,
    )


if __name__ == "__main__":
    main()
