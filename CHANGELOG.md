# Changelog

All notable changes to `sqlite-memory-mcp` are recorded here. This file
follows the spirit of [Keep a Changelog](https://keepachangelog.com/) and the
project uses semantic-ish versioning on the `3.x` line.

## Rationyx MCP Kit 1.1.0

- [Download the Kit](https://github.com/RMANOV/sqlite-memory-mcp/releases/tag/rationyx-mcp-v1.1.0) and
  [verify the RTP distribution](releases/rationyx-mcp-v1.1.0/) before installation.
  This Kit pins SQLite Memory MCP 3.14.0 and adds checks for plain and
  gzip restores, a damaged archive and an occupied destination.
- The Kit has its own release tag. The application version identifies the
  build used by the installer.

## Unreleased

### Upgrade and recovery

- Give the gzip-capable application its own version. Earlier source builds
  and Rationyx MCP Kit 1.0.0 both reported 3.13.5, so pip could retain an
  older installation even when given an updated application lock.
- Keep the original kit in a separate environment. Version 3.14.0 can
  restore both plain v1 and gzip v2 generations. For v1-only readers,
  create a plain generation with `--no-gzip` or restore a v2 generation
  with the new CLI to a fresh SQLite file before switching back.

### MCP tools

- Add `explain_approval_impact` to the intel and unified MCP surfaces. Compare
  exact source revisions against separately managed approval snapshots,
  reporting changed and unresolved actions without executing or authorizing them.

### Added

- **[Local backup CLI](docs/ops/LOCAL_BACKUP.md).** Use `python -m tools.memory_backup`
  to create, list, verify and restore SQLite snapshots. Restore checks the
  contents and writes to a new file outside managed generations.
- **Bridge policy outage alert.** The hook worker sends one alert once two
  refused cycles lie at least 25 minutes apart with no successful sync between
  them, stays silent while refusals repeat, and sends one confirmation after the
  first successful sync. An outage that syncs again sooner (a single refused
  cycle, such as a network failure during the GitHub access check) is only
  logged; every refusal still stops its sync at once. Each alert stays in
  its state file (`~/.claude/memory/.bridge_policy_refused`, then
  `.bridge_policy_recovered-*.json`) until the channel accepts it, so a lost
  response or an unavailable channel is retried on the next cycle. One worker
  at a time changes that state and delivers, after the sync lock is released,
  so parallel workers take turns instead of opening a second task, and a slow
  channel does not hold the sync lock. Every state file is written whole to a
  temporary file and published in one step (the first refusal only while no
  marker exists), so a worker stopped mid-write leaves the previous state. `hooks/bridge_alert_clickup.py` is a ready channel: one task per outage,
  looked up by name before it is created, closed after recovery. Delivery pipes
  a JSON payload to the `argv` command in `bridge-alert.json` beside the bridge
  policy (`SQLITE_MEMORY_BRIDGE_ALERT` overrides the path); without that file the alert
  is only logged.
- **C3 phase A — F1 minimal authority chain.** `debate_governance_inventory`,
  `debate_governance_bootstrap_human` (operator-private `governance-bootstrap/v1`
  manifest), `debate_governance_approve_pin` and `debate_governance_pin` (one
  `governance-approve/v1` manifest per pin cycle, presented twice, single-use
  per action), `debate_governance_receipt`; `authorize` DECISION grants are
  server-stamped and consumed by `debate_bind_role(author_session_id=…,
  authorization_msg_id=…)` in one immediate transaction with exactly one
  finalized spend (`debate_authorization_spends`). Governance rows carry the
  server-only `debate_messages.governance_schema` column and are immutable by
  trigger; grants and manifests are bounded to 24 h of validity.

### Changed

- **Backup format.** `db_utils.create_backup()` now writes `memory.db.gz`
  and a v2 manifest with separate archive and snapshot hashes by default.
  Pass `compress=False` or CLI `--no-gzip` for the plain v1 format. Existing
  generations stay readable. Rotation counts both formats together.
- **`bind_role_session` / `debate_bind_role`:** retiring or demoting an ACTIVE
  owner without a replacement now requires a consumed authorization grant
  (`authorization_required`); in `bind_role_session` the CONDUCTOR override
  DECISION path is replaced by that grant (the diagnostic-recipient override
  in `debate_post_with_recipients` is unchanged in this phase). A grant is
  consumed only when the call uncovers the ACTIVE owner; otherwise it stays
  unspent and the result reports no authorization. `conductor_override_msg_id`
  is accepted as a deprecated alias of `authorization_msg_id` for one release
  (`deprecated_argument` marker; `override_argument_conflict` when both
  differ). `ownership_gap_override` is a compatibility alias (True ⇔ an
  authorization grant was consumed; `authorization_msg_id` is the
  authoritative field) scheduled for removal together with the alias.

### Removed

- **`shared.js` is no longer generated, staged, or published.** The file was a
  `window.__BRIDGE_DATA__ = <shared.json>` wrapper — a byte-identical ~24 MB
  duplicate force-added past `.gitignore` on every push. It was derived, never
  public API, and had no consumer: the Kanban `index.html` is fully
  self-contained (no fetch, no script src, no `__BRIDGE_DATA__` reference).
  The writer, the `git add -f` staging special-case, the surface-contract
  entry, and the managed `.gitattributes` line are all gone. A stale tracked
  copy is untracked automatically (`git rm --cached --ignore-unmatch`) on the
  next sync; on-disk leftovers stay classified as generated artifacts so
  cleanup discards them instead of blocking. Transport artifacts
  (`shared.json`, `index.json`, `tasks/*.json`) are unaffected.

### Fixed

- **The legacy shared.json task fallback now fails closed on the transport
  path.** When `index.json` is missing or unreadable while `shared.json` still
  carries tasks, the sync previously merged active-only rows — remote
  tombstones were invisible in that mode, and the push that followed could
  resurrect deletions made on other peers. The merge is now refused
  (`legacy_fallback_blocked`), a full sync aborts before push, and a fresh
  empty bridge repo (no tasks anywhere) still initializes normally. The same
  gate covers a manifest that parses but carries no `"tasks"` list (e.g. `{}`):
  every real export writes the key as a list, so its absence marks a broken
  manifest, not an empty one. Blocked results now carry `message`, so
  downstream reporters show the actual cause instead of a generic
  "push was blocked".
- **A failed shared.js untrack blocks the sync instead of being ignored.**
  `git rm --cached --ignore-unmatch` exits non-zero only on a real git
  failure (index.lock contention, permissions). That result is now propagated
  from the staging step, so the sync stops before staging/commit/push rather
  than committing the stale tracked 24 MB copy the prune exists to remove.

## v3.13.5

### Fixed

- **Incremental bridge watermark now matches the exported snapshot.** A full
  export can stream the large event ledger for long enough that a local write
  lands after its read snapshot but before `shared.json` receives `pushed_at`.
  The next run previously used that later transport timestamp and silently
  skipped the missed write. `last_push_at` is now captured before the first
  export read; transport `pushed_at` remains the actual payload time and keeps
  its merge-driver tie-break meaning.
- **The incremental watermark is rewound behind the export snapshot.** A writer
  can stamp `updated_at` a moment before the export pins its read snapshot and
  commit a moment after it: that row is invisible to the running export and
  would also sort below an un-rewound watermark, so no later run would ever
  export it either. `last_push_at` is now `export_snapshot_at` minus
  `INCREMENTAL_WATERMARK_MARGIN_SECONDS` (10s). Re-examining the window can cost
  a redundant push; the merge is idempotent last-writer-wins, so that costs
  bytes, while not re-examining it costs data.
- **`memory_audit_state` no longer votes on whether to push.** The sync writes
  that row itself and imports it straight back from its own payload, always
  stamped inside the margin window — as a trigger it queued a redundant full
  push, streamed event ledger included, after every real one. It is excluded
  from the push *decision* only: the counter stays in `bridge_change_summary`
  for diagnostics, and the row still travels in the export payload whenever a
  genuine change causes a push.
- **Expanded the time-based bridge change summary for all nine previously
  uncounted export inputs:** observations, task field versions, task/entity
  links, task attachments, collaborators, claim evidence, memory artifacts,
  memory conflicts, and memory-audit state. These signals prevent incremental
  skip for timestamped creates and updates that alter generated bridge files.
- **Task/entity unlinks are now transportable.** A row-presence timestamp
  cannot represent a row that is gone, so `changed_task_entity_links` could
  never see a removal and a peer never learned the link had been cut. Unlinking
  now writes a `task_entity_link_tombstones` row — keyed by the exported entity
  *name*, which is stable across peers unlike `entity_id`, and FK-bound to
  `tasks` only so it survives an entity merge or delete. Exactly one canonical
  record exists per task/entity name; it travels in a **new `_link_tombstones`
  wire key** rather than as a `deleted_at` entry inside `_links`, so a peer on
  an older build ignores an unknown key instead of importing the deletion as a
  live link. The DB import and the git merge driver read both keys, treat a
  missing `_link_tombstones` as "no deletions", and resolve records with the
  same last-writer-wins rule, where an **equal timestamp resolves to the
  deletion** so a stale active record can never resurrect a cut link. A re-link
  must be strictly newer than the tombstone to clear it.
- **Collaborator removal wakes the incremental gate.** `team_manifest` is
  generated from row presence, so a hard `DELETE` from `collaborators` left the
  fast path with nothing to compare and the stale manifest stayed published.
  `manage_collaborators(remove)` now writes a `bridge_payload_dirty_at` marker
  in the same transaction as the delete; the marker is never cleared explicitly
  and falls out of the comparison once a later push snapshot overtakes it.
- **Entity merge is visible to the bridge.** Merging entities now records a
  link tombstone for the absorbed source name before the FK cascade erases the
  live rows, and stamps the re-link to the target with the merge time so the
  change out-ranks any peer's older record of it.

### Known limitation

- **Link deletions converge only between peers on v3.13.5 or newer.** A peer on
  an older build does not read `deleted_at`; it imports the tombstone record
  through `INSERT OR IGNORE` and recreates the link locally, which then returns
  on the next round trip. Upgrade every machine in a bridge before relying on
  unlink replication. This mirrors the v3.13.4 sequencing note and is a
  transport-compatibility limit, not a bridge block.

## v3.13.4

### Fixed

- **Bookkeeping events are no longer export authority.** `merge` and `repair`
  events record *that* a reconciliation happened; they do not author a value.
  The status-authority resolver nevertheless ranked them alongside real writes,
  so a bookkeeping event carrying a fresh local clock outranked the write it was
  describing and the export claimed authorship this machine never had — silently
  reverting a peer's edit on the next sync. They are now excluded while the
  event head is chosen (both the local and the remote builder) and again in the
  resolver, which also covers lookups by `source_event_id`. Excluding them only
  in the resolver would let a bookkeeping event win head selection and take the
  authoring event ranked below it down with it.
- **Withdrawn: stamping merge events with absorbed authority (v3.13.3).** That
  approach wrote a foreign `(machine_id, logical_clock)` pair, which collides
  with the peer's own event under the unique index on
  `memory_events(machine_id, logical_clock)` — reachable in production because a
  pull imports peer events before merging tasks. Reproduced for `notes`, `title`
  and `priority`; `status` was immune only because a peer status event in the
  ledger makes the field a materialization repair, so no merge event is written.
  Bookkeeping events go back to fresh local clocks, which is now harmless.

## v3.13.3

### Fixed

- **Merge events no longer claim local authorship.** Absorbing a peer's field
  write recorded an audit event stamped with a fresh local logical clock. That
  synthetic event then outranked the field version it came from, so the export
  advertised the local machine as the author of a value it never wrote and the
  peer's next genuine edit was silently reverted on the next sync. The event is
  now stamped with the authority it absorbed, and carries
  `payload.synthetic_authority` so a peer receiving an event that claims its own
  authorship can tell it apart from the original. Peers that send no packed
  clock keep the previous behaviour unchanged. The effect was status-only,
  because only `status` is canonicalised on export.
- **Future field-version clocks are clamped at startup.** A future-dated packed
  logical clock in `task_field_versions.updated_order` outranks every later
  write permanently; the existing clamp applied only in memory for the duration
  of a single merge, so the row stayed poisoned on disk, warned on every sync,
  and was re-exported to every peer. Startup now pulls such rows back while
  preserving their counter, using the same tolerance as the runtime clamp.

## v3.13.2

### Fixed

- **Orphan task field-version cleanup.** Startup now removes
  `task_field_versions` rows whose parent task no longer exists. The cleanup is
  idempotent and preserves every version row with a live parent; configured
  production connections continue to enforce the existing `ON DELETE CASCADE`
  foreign key so new hard deletes cannot recreate the orphan set.

## v3.13.1

### Fixed

- **Legacy debate role/session migration.** Databases created before the
  one-active-role-per-session invariant can contain multiple active roles for
  the same `(topic_id, session_id)`. Startup now keeps the most recently
  updated binding, retires older duplicates with an audit reason, and only then
  creates the unique index. This prevents `sqlite_bridge` and `sqlite_intel`
  startup paths from failing while preserving the complete binding history.
- **Foreign-key baseline during debate schema rebuilds.** The v1 envelope
  migration now rejects only foreign-key violations introduced by its own
  rebuild, instead of aborting on unrelated legacy violations that already
  existed elsewhere in the database.

## v3.12.5

### Fixed

- **Bridge sync no longer blocks on the `kanban_payload.json` artifact.** v3.12.4
  wired `kanban_payload.json` into `surface_contract` and the merge driver but
  missed `db_utils.is_generated_bridge_path()` / the `generated_paths` restore
  list. Because the export regenerates the file each run and leaves it
  uncommitted, the pre-sync readiness check (`_path_allowed_dirty`) treated it as
  a user-managed edit and failed closed with *"commit or stash bridge repo edits
  before sync: kanban_payload.json"* — silently freezing the mirror (and any
  downstream restore that relies on it). The file is now recognized as a
  regenerable generated artifact: allowed-dirty through the readiness gate and
  restorable from DB state alongside `shared.json`/`index.json`. This restores
  the v3.12.4 "sync stays ON" guarantee. Regression test added
  (`test_kanban_payload_is_recognized_as_generated_bridge_path`).

## v3.12.4

### Added

- **Render-only `kanban_payload.json` bridge artifact.** The Kanban PWA was
  loading the full `shared.json` (~18 MB, with single notes up to ~540 KB),
  which hung the browser render. Exports now also emit a separate
  `kanban_payload.json` that mirrors the payload but truncates task
  descriptions: non-active notes (done/archived/someday) collapse broadly,
  active notes over 20 KB truncate, small active notes pass through full. Each
  truncated copy carries `_mirror_preview` / `_full_len` / `_full_hash`
  (sha256). Generated on both export paths (`bridge_sync_worker` and
  `bridge_server.bridge_push`) before git staging.

### Guarantees

- **Transport is never truncated.** `shared.json`, `index.json`, and
  `tasks/*.json` keep full bodies, so a fresh pull / restore recovers the
  complete description. The new artifact is `pull=False` in the surface contract
  (never an import source) and `merge=union` + self-heal, so a corrupt
  union-merged copy is rebuilt from the DB on the next export. Write failures are
  non-fatal to push.

### Notes

- This closes the export/artifact-generation side only. The Kanban PWA consumer
  repoint (reading `kanban_payload.json`) is deferred to a separate change
  because `pwa/app.js` is read-write and a naive preview-read could write
  truncated bodies back to `shared.json`.

## v3.12.3

### Fixed

- **Task Tray full-window launch when Dashboard is empty.** The large Task
  Manager window now starts on Today instead of forcing an empty curated
  Dashboard tab, hides Dashboard when no curated rows exist, and restores the
  window through an explicit Win32-visible path when another tray instance sends
  `SHOW`.
- **Task Tray enrich-cache worker pileup.** Periodic and manual refresh paths now
  use a single-flight guard so long-running enrich-cache refreshes cannot spawn
  overlapping background workers every 60 seconds.

## v3.12.2

### Fixed

- **Bridge sync duplicate-redirect marker precision.** Archived duplicate
  redirects now require the explicit `ARCHIVED DUPLICATE` marker plus `DO NOT
  USE` or `SUPERSEDED`, preventing ordinary archived notes about
  deduplication/canonicalization from bypassing bridge shrink guards.

## v3.12.1

### Fixed

- **Bridge sync archived-duplicate redirect preservation.** The bridge safety
  and export paths now recognize archived duplicate redirect tasks as
  intentional canonical pointers, so content-aware shrink guards do not restore
  stale full task bodies over a short `DO NOT USE` redirect stub.

## v3.12.0

> Release notes for the `v3.11.x` line — summarizing the work landed on `main`
> after the `v3.11.19` tag.

### Added

- **`debate_add_role` — flexible debate roster.** Roles can now be added to a
  debate topic *after* `debate_init`, instead of being fixed at topic creation.
  This lets a running multi-agent debate grow its participant set (for example,
  binding a new EXECUTOR or ADVOCATE mid-flight) without recreating the topic.
  Role addition goes through the same validation and mutation ledger as the rest
  of the debate lifecycle.

### Fixed

- **Push-aware tombstone retention in tray purge sync.** When the Task Tray
  purges a task and that deletion is synced across machines, the tombstone is
  now retained in a push-aware way so a peer that has not yet seen the deletion
  cannot resurrect the task on the next pull. This closes a class of
  "deleted task comes back" regressions in the cross-machine bridge sync path.

### Builds on (established `3.x` capabilities, unchanged this release)

These are not new in this delta; they are part of the shipped `3.x` foundation
that the above work extends, and are listed for launch-context clarity:

- **Debate Protocol v2** — the schema, validators, and lifecycle state machine
  behind multi-agent debate (addressed messages, role bindings, watermarks,
  topic state transitions). See `docs/DEBATE_PROTOCOL.md`.
- **Hybrid BM25 + semantic search (RRF).** FTS5 BM25 ranking fused with
  optional sqlite-vec vector results via Reciprocal Rank Fusion
  (`vec_search.py::rrf_merge`). The vector path is opt-in via the `vector`
  extra; without it, search falls back to pure FTS5 BM25.

### Notes

- Existing databases migrate forward automatically on first `init_db()`; no
  manual migration step is required for this delta.
- No grand tool-count total is asserted here. Tool counts per server are
  documented in the README/Tool Reference, which is the canonical surface;
  this changelog tracks behavioral deltas, not a headline number.

---

For releases up to and including `v3.11.x`, see the historical GitHub release
descriptions.
