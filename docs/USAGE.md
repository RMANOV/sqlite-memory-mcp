# Usage: Install, Configure, and Core Tools

A concise, self-contained guide to getting `sqlite-memory-mcp` running and
wiring it into Claude Code or Codex. For background and design rationale, see
the project `README.md`.

`sqlite-memory-mcp` is a local-first, SQLite-backed memory layer for coding
agents. The servers share a SQLite database with WAL-mode concurrency
and FTS5 full-text search. There is no server to host and no external service
to sign up for.

---

## 1. Install and verify

Use the [Kit 1.1.0 verification guide](../releases/rationyx-mcp-v1.1.0/) with the
[official RTP archive](https://github.com/RMANOV/sqlite-memory-mcp/releases/tag/rationyx-mcp-v1.1.0).
Verify the complete distribution, prepare a new cache and install SQLite
Memory MCP 3.14.0 in a fresh target. Save the absolute path of `TARGET`
for client setup. Never install the application by name from public PyPI.

For [Kit 1.0.0](../releases/rationyx-mcp-v1.0.0/) only, the
[legacy procedure](ops/PINNED_INSTALL.md) uses [its own locks](ops/pins/)
and application 3.13.5. Keep its environment separate.

Use the guide's new, private SQLite database. The demo writes sample data.
The `--reset` option deletes the selected database and its sidecar files.
Keep it away from existing databases. Require a successful doctor before and
after the demo, valid sample rows and a real call on both Intel and Unified.
For the headless profile, omit GUI and client-registration checks.

Close the verification shell before changing client configuration. In a new
shell set `PILOT` to the verified target directory containing `venv`,
confirm the executable and choose a database path in your client. Register only
the servers you need. Skip this section for a synthetic evaluation.

```bash
: "${PILOT:?Set the verified pilot directory first}"
test -x "$PILOT/venv/bin/sqlite-memory-core"
```

---

## 2. Configure (wire into your agent)

The project ships as a set of focused MCP micro-servers that share one database.
The split exists because some agent clients expose only a limited number of
tools per MCP server, so the surface is divided into themed servers you can
enable independently.

### Claude Code

Add the core server (drop-in compatible with `@modelcontextprotocol/server-memory`):

```bash
claude mcp add --scope user sqlite_memory -- "$PILOT/venv/bin/sqlite-memory-core"
```

Add the companion servers you want:

```bash
claude mcp add --scope user sqlite_tasks   -- "$PILOT/venv/bin/sqlite-memory-tasks"
claude mcp add --scope user sqlite_session -- "$PILOT/venv/bin/sqlite-memory-session"
claude mcp add --scope user sqlite_bridge  -- "$PILOT/venv/bin/sqlite-memory-bridge"
claude mcp add --scope user sqlite_collab  -- "$PILOT/venv/bin/sqlite-memory-collab"
claude mcp add --scope user sqlite_entity  -- "$PILOT/venv/bin/sqlite-memory-entity"
claude mcp add --scope user sqlite_intel   -- "$PILOT/venv/bin/sqlite-memory-intel"
```

Verify with `claude mcp list`.

Check that the client resolves the executable inside the approved environment.
A global script with the same name may point at a different build.

### Codex

```bash
codex mcp add sqlite_memory  -- "$PILOT/venv/bin/sqlite-memory-core"
codex mcp add sqlite_tasks   -- "$PILOT/venv/bin/sqlite-memory-tasks"
codex mcp add sqlite_session -- "$PILOT/venv/bin/sqlite-memory-session"
codex mcp add sqlite_bridge  -- "$PILOT/venv/bin/sqlite-memory-bridge"
codex mcp add sqlite_collab  -- "$PILOT/venv/bin/sqlite-memory-collab"
codex mcp add sqlite_entity  -- "$PILOT/venv/bin/sqlite-memory-entity"
codex mcp add sqlite_intel   -- "$PILOT/venv/bin/sqlite-memory-intel"
```

Verify with `codex mcp list`. Codex stores its config in
`~/.codex/config.toml`; Claude Code uses its own config, so configuring one
client does not configure the other.

### Shared environment

Set the approved database path for each server. For the pinned profile, also carry over the FastMCP settings from the pilot.

```json
{
  "env": {
    "SQLITE_MEMORY_DB": "/home/user/.claude/memory/memory.db",
    "FASTMCP_CHECK_FOR_UPDATES": "off",
    "FASTMCP_SHOW_SERVER_BANNER": "false",
    "FASTMCP_TELEMETRY_MODE": "off"
  }
}
```

- `SQLITE_MEMORY_DB` — where the database lives. Defaults to
  `~/.claude/memory/memory.db` if unset.
- `BRIDGE_REPO` — only needed for cross-machine bridge / collaboration flows.

### One-server option

If your client tolerates a larger tool surface, you can run everything as a
single all-in-one server instead of the split above:

```bash
claude mcp add --scope user sqlite_unified -- "$PILOT/venv/bin/sqlite-memory-unified"
# or
codex mcp add sqlite_unified -- "$PILOT/venv/bin/sqlite-memory-unified"
```

---

## 3. Core tool groups

Tools are grouped by MCP server. See the README Tool Reference for the
per-server tool list. This section describes what each group is *for* and how
mature it is. For the public core-path vs advanced-path posture and external
claim boundary, see the
[`README` advanced/operator section](../README.md#advanced--operator-topics).
The labels below describe posture and emphasis only; nothing here is removed,
deprecated, or disabled.

### Stable / core path (start here)

| Server | What it does |
|---|---|
| `sqlite_memory` (`server.py`) | The 9 core knowledge-graph tools: create/read/delete entities, observations, and relations; `read_graph`, `search_nodes`, `open_nodes`. Drop-in compatible with the official MCP memory server. |
| `sqlite_tasks` (`task_server.py`) | Task and note CRUD, querying with sort, digests, archiving done tasks, overdue priority bumping, idempotent note upsert. |
| `sqlite_session` (`session_server.py`) | Session save/recall, project search, resume context, knowledge health. |

These three cover the everyday memory loop — remember entities and facts,
track tasks and notes, and recall context across sessions. They are the most
exercised and the safest place to begin.

The `sqlite_bridge` server is a special case: while it lives in the advanced
table below, it is a **core operational-resilience path** whenever you sync
across more than one machine — health / conflict / recovery discipline rather
than an optional extra.

### Advanced / optional (opt in as needed)

| Server | What it does | Notes |
|---|---|---|
| `sqlite_bridge` (`bridge_server.py`) | Trusted-device sync over a verified private GitHub repo: selected graph entities plus complete tasks, attachments and extended memory. | **Core resilience spine when multi-machine** — conflict / recovery discipline (not an absolute no-data-loss guarantee). Requires `BRIDGE_REPO`, authenticated GitHub access and the global [trusted-device policy](ops/BRIDGE_OPERATIONS.md#trusted-device-policy) on each machine. |
| `sqlite_collab` (`collab_server.py`) | P2P knowledge sharing, public-knowledge search, ratings, verification, publish requests. | **Advanced / optional** shared-knowledge surface, for multi-user / shared-knowledge scenarios. |
| `sqlite_entity` (`entity_server.py`) | Task-entity linking, overlap detection, entity merging. | Entity hygiene; useful once your graph is large enough to need de-duplication. |
| `sqlite_intel` (`intel_server.py`) | Intelligence layer: context assessment/enrichment, claim extraction and promotion, fact governance, memory audit, reflect/consolidation, and the multi-agent **Debate Protocol**. | **Governance / audit plus power-user** surface, not required for baseline memory. The largest and most advanced surface; the debate tools coordinate multiple agents — treat them as power-user features. See `docs/DEBATE_PROTOCOL.md` and `docs/ops/DEBATE_OPERATIONS.md`. |

### Trace context packs affected by a source

In `sqlite_intel` or `sqlite_unified`, call `explain_impact` with
`{"view":"context_packs","source_kind":"seed","source_ref":"predicate_vocabulary"}`.
This follows recorded provenance from a source through its facts to distinct
packs. Use `source_kind="fact"` and a fact ID to start at one fact.
`packs` lists current pack IDs, types, targets, supporting fact IDs and scoped
summary IDs. `missing_packs` lists referenced pack IDs without a current pack
row, including IDs recoverable from retained summaries. An unmatched source
returns empty lists. The default view continues to use ranked impact edges.

### Search

Search defaults to SQLite FTS5 BM25 ranking over entity names, types, and
observations — available with the core install, no extra setup.

If you install the `vector` extra, search additionally fuses sqlite-vec vector
results with the BM25 ranking via Reciprocal Rank Fusion (RRF). The vector
backend is **optional, with FTS5 fallback**: without the extra, search
transparently falls back to pure FTS5; nothing breaks. Vector search is not the
product center or a required baseline.

```bash
# FTS5 term / phrase / boolean queries work out of the box via search_nodes.
# Hybrid BM25 + vector ranking activates automatically when the vector extra
# is installed and the embedding model is available.
```

---

## 4. Where to go next

### Back up a local database

Use the verified Kit 1.1.0 interpreter outside the source checkout.
Kit 1.0.0 lacks this command.

```bash
"${PILOT:?Set the Kit 1.1.0 target first}/venv/bin/python" -I -m tools.memory_backup create ./test.db ./new-generations
```

Use an existing test database and a dedicated private backup directory. The CLI
keeps all generations unless you request rotation with `--keep N`. Gzip is
the default. Choose `--no-gzip` for readers that need a plain SQLite file.
Follow the [restore drill](ops/LOCAL_BACKUP.md#verify-and-restore-a-test-copy)
before relying on the backup. Back up external attachment files separately.

### More resources

- `README.md` — full feature overview, architecture, schema, and the canonical
  Tool Reference.
- `README.md` § Advanced & operator topics — public core-path vs advanced-path
  posture and external claim boundary.
- `docs/DEBATE_PROTOCOL.md` — multi-agent debate protocol design.
- `docs/ops/BRIDGE_OPERATIONS.md` — running cross-machine bridge sync.
- `examples/basic_usage.md` — a worked end-to-end example.
- `bin/task` — a dead-simple CLI for task management against the same DB.
