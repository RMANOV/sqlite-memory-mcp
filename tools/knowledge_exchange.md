# Local evidence for Markdown or SQL readers

Use a private working directory and small, approved, immutable input snapshots.
The commands below are optional source-tree tools. They start no MCP service,
discover no user database and change no stored permissions. Keep the original
SQLite or JSON records as the authoritative source. Review selected values,
IDs, scope, timestamps and references before sharing anything.

## Selected facts as OKF 0.3 Markdown

From the repository root, supply two JSON arrays in the format returned by
`db_utils.export_canonical_facts` and optionally `db_utils.export_claim_evidence`.
The output directory must be new.

```sh
python tools/export_okf.py facts.json selected --fact-id east --fact-id west --evidence evidence.json
```

The index links to one file per selected fact. Each filename includes the
SHA-256 of the UTF-8 fact ID. Metadata records the ID, value, object type,
scope, conflict count, claim ID if known, and update time. Replaced facts
are deprecated. Other facts are drafts. No verification event is invented.
A replacement link requires both facts to be selected. A start date is an
extension field and the end date is a review deadline. Dates without an
offset are treated as UTC. The Markdown body contains the selected subject,
predicate and value. Source identifiers refer to evidence held separately.
The export omits excerpts, source paths and original evidence payloads.

## Typed projection for a SQL-only recipient

Install PyYAML 6 in the optional analysis environment. Choose either the
preceding local export or a sequence of AI-XF 0.6.2 flat snapshots with the
same manifest namespace and the local `x-lab` fields. Supply an explicit
timestamp with offset. Work only on trusted, prevalidated snapshots. Each
command creates a new, separate database.

```sh
python tools/project_ai_xf.py review.sqlite selected --at 2026-12-08T09:00:00Z
python tools/project_ai_xf.py history.sqlite old new --at 2026-12-08T09:00:00Z
sqlite3 -readonly history.sqlite 'SELECT snap, id, status, days FROM member JOIN concept USING (id, rev) ORDER BY snap, id'
```

Snapshots are numbered in argument order from 1. Each concept revision is the
SHA-256 of the full Markdown file. To count historical review events, query
`review_event`, which groups by ID, actor and timestamp. Use `review` to see
the revision-specific rows. For example, a review carried over into two
versions remains a single event. The advisory trust tier uses only reviews
at or after generation. Without a generation time, reviews remain in the
history and the tier stays unverified. Staleness begins at the exact deadline.
An empty or malformed deadline is marked separately. The evaluation clock
controls freshness.
The source snapshot itself determines which review events were observable.
These are metadata assertions, with no identity check or source fetching.
`local_grant` starts empty. No status, review or link confers permission.

The AI-XF input profile uses `id`, `status`, optional `links` with `rel` and
`to`, and an `x-lab` mapping with `kind`. It supports EUR amounts in exact
integer cents, decimal quantities, instants requiring an offset, terms
with days, references and reminders. Include `raw_value`, `unit`, `source_key`
or `days` as applicable. Invalid amounts and instants retain the original
text with a warning and a null typed value. A restricted target retains its
identifier and status while omitting its content. This allows SQL to distinguish
a missing target from a withheld one.

The local OKF projection preserves IDs, document hashes, object text, source
references, status and advisory metadata. Keep the Markdown for the full fact
and its lifecycle. The two profiles cover flat directories of ordinary local
files only. They are unsuitable for full-format validation, arbitrary archives,
access control or restoration of the original bundle from the projection.
