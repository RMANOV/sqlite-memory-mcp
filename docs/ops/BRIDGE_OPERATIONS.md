# Bridge Operations

## Goal

Keep bridge health, tray-side sync behavior, and recovery confidence visible without relying only on ad-hoc memory.

Bridge sync is the **governance / resilience spine** of the cross-machine path. The claim it backs is bounded: **health / conflict / recovery discipline against no-resurrect / no-data-loss failures**, plus operator recovery drills — *not* an absolute, impossible-to-lose-data guarantee. See the [`README` external claim boundary](../../README.md#external-claim-boundary-frozen-claim-set) for how this fits the public claim map.

## Fast commands

```bash
python bin/bridge_ops.py doctor
python bin/bridge_ops.py refresh-hooks
python bin/bridge_ops.py smoke
```

`doctor` prints the current `bridge_doctor` JSON snapshot from the local repo/runtime.

`refresh-hooks` copies the tracked repo bridge hooks into the live Claude runtime
hook directory and rewrites the runtime parity manifest.

`smoke` runs the highest-signal automated checks for:
- bridge export/import
- bridge worker safety and recovery
- tray-side sync ownership and initiators

## Recommended cadence

- After any change in `task_tray.py`, `tray_sync.py`, `bridge_sync_worker.py`, `bridge_server.py`, or `db_utils.py`:
  - run `python bin/bridge_ops.py smoke`
- Before or after a machine-to-machine rollout:
  - run `python bin/bridge_ops.py doctor`
- When `doctor` reports runtime hook drift:
  - run `python bin/bridge_ops.py refresh-hooks`
- Weekly or before high-risk travel / machine changes:
  - run one manual fresh-machine recovery drill from bridge only

## Export and attachment contract

A [local SQLite backup](LOCAL_BACKUP.md) preserves attachment records.
Keep a separate copy of the external attachment files and test both during
recovery. Bridge synchronization can propagate removals to other devices.

Task export eligibility and attachment retention are separate contracts:

- `task_attachments.status = 'active'` with a valid `stored_relpath` keeps the
  blob eligible for retention even when its parent task is outside the current
  tombstone/export window.
- A full export builds the active-attachment keep-set before the empty-task
  return. Therefore a full export with zero task JSON files still retains an
  active attachment blob.
- Full-export cleanup may remove generated task JSON that is no longer
  export-eligible and attachment blobs with no valid active metadata.
- Incremental export is task-scoped and must not run global stale-file cleanup;
  otherwise an unchanged task or attachment can be deleted by a partial
  keep-set.
- For a fresh-machine import with incomplete attachment metadata, set
  `BRIDGE_PRESERVE_ORPHAN_ATTACHMENTS=1` in every sync/MCP process to retain all
  existing bridge attachment blobs during full export. This opt-in also retains
  blobs whose metadata says removed; it does not restore them as active
  attachments or change task-file cleanup. Unset or `0` keeps normal cleanup.
- Marking an attachment inactive/removed permits cleanup on a later full
  export; it must not make unrelated active attachments removable.

The regression gate is:

```bash
python -m pytest -q tests/test_bridge_export.py tests/test_memory_bridge_import.py tests/test_tray_purge_bridge_visible.py
```

The focused cases cover an aged-out parent with an active attachment, zero
exportable tasks with an active attachment, and removed-versus-active cleanup.
The operational smoke wrapper remains:

```bash
python bin/bridge_ops.py smoke
```

The GitHub workflow (`.github/workflows/ci.yml`) runs `ruff check .` and the
full `pytest -q` suite, so the focused bridge regression tests are included in
CI. The registry smoke job is a separate core-only MCP check. CI runs on Linux;
Windows-specific byte-preservation and operator recovery checks remain manual.

## Windows recovery note

The bridge preflight may rebuild generated paths, including `tasks/` and
`attachments/`. An untracked recovered copy under the bridge directory is not
durable by itself: restore the canonical local attachment source before export,
or use an already verified bridge commit, then read back the result.

When exact attachment bytes matter on Windows, do not rely on an ordinary Git
checkout/restore without checking attributes and line-ending behavior. Use a
byte-preserving restore from a verified object/source and compare SHA-256
against a manifest before and after the canonical worker run.

## Partial-import preservation

A partial peer can hold a task's parent field clock while its SQLite foreign key
is temporarily NULL because that parent has not arrived. That projection must
not clear the original parent on the next export. Before writing generated files,
the worker resolves parent authority once in its read transaction and reuses the
result in task files, index, shared payload and Kanban. Matching transport clocks
retain unresolved parents; contradictory or malformed authority blocks export.
Imports carrying the parent event also retain the wire value and clock while
materializing only parents present in the local task table.

An explicit `update_task(parent_id="CLEAR")` creates a new field event even if
the local projection is already NULL. A matching equal-clock clear requires the
event's explicit-clear intent; a legacy synthetic NULL event is not enough.
Older peers' opaque creation/update clocks and named links to entities absent
locally remain transport history. Existing local link removals and tombstones
still win. Shared entity import/export preserves explicit visibility, and stale
snapshots cannot override a local private setting. The `public_knowledge`
projection alone is not an authoritative import source: non-shared public
entities have no revocation transport, so importing them as publishable local
entities could leave a peer republishing after the source revokes visibility.
Only the shared entity transport and its manifest provide that import authority.
This prevents new public-only imports; it does not migrate, demote or delete
entities imported by older code. Auditing those existing rows is a separate
operation. Full replication of the public projection is not provided here.

These rules address a partial-import incident where an export could remove
unresolved parent edges and field clocks, while bootstrap attachment cleanup
could drop bytes whose metadata had not arrived. Synthetic regressions also
cover repeat imports with a causal ledger, parent arrival and explicit clears.

The `trusted_device` transport always skips pending-public promotion, peer
delivery, public releases and Cloudflare deployment. An unset or false
`BRIDGE_PRIVATE_ONLY` cannot enable those channels. Set `MACHINE_ID` to the
intended provenance identity; otherwise the worker uses the hostname.
Attachment preservation is a separate opt-in described above.

## Trusted-device policy

This bridge is a complete private-device transport for tasks, attachments and
extended memory, including event old/new values and payloads. The entity prefix
only selects graph entities and their relations. `visibility=private` means
nonpublic; it does not exclude a record from this trusted transport. Every
approved reader must be trusted with the complete payload.

Create an owner-controlled global JSON file at
`$XDG_CONFIG_HOME/sqlite-memory-mcp/bridge-policy.json`, or
`~/.config/sqlite-memory-mcp/bridge-policy.json` when `XDG_CONFIG_HOME` is unset.
`SQLITE_MEMORY_BRIDGE_POLICY` may select another global file outside the bridge
repository. On POSIX it must be owned by the running account and must not be
group/world writable; mode `0600` is appropriate.

Example shape — replace the path, repository and numeric IDs with the values
verified for your destination:

```json
{
  "version": 1,
  "mode": "trusted_device",
  "bridge_path": "/home/user/.claude/memory/bridge",
  "remote_url": "git@github.com:YOUR_USER/memory-bridge.git",
  "repository": "YOUR_USER/memory-bridge",
  "repository_id": 123456789,
  "owner_id": 12345678,
  "allowed_collaborators": ["YOUR_USER"],
  "allowed_deploy_key_ids": []
}
```

`bridge_path` must be the resolved absolute path. The approved remote is one
canonical `github.com` SSH or HTTPS URL and must match both actual fetch and push
routing. URL rewriting, alternate push routing, multiple destinations and
different `pushurl` targets are refused. Git operations use explicit destination
and refspec arguments. The default behavior without valid policy is refusal,
including force sync, pull-only and the legacy hook entrypoint.

The supported topology is a normal, non-bare checkout with its Git directory,
common directory and index inside `bridge_path/.git`. Linked worktrees and
separate Git directories are refused. Inherited Git repository/index/object or
configuration-routing overrides are refused as well. Validation checks Git's
effective worktree and index, so changing `cwd` alone cannot authorize a
different checkout or an external index.

Authenticate the GitHub CLI with repository administration access. Checks pin the
GitHub API host and verify the stable repository ID, owner ID, name and private
visibility. All collaborator, deploy-key and invitation pages are inspected.
The current collaborator and key sets must be subsets of the configured
allowlists; the owner must be included, and pending invitations block sync.
This does not enumerate account-level SSH keys, OAuth tokens or all GitHub App
access. Do not interpret an empty deploy-key list as proof that no credentials
can access the account.

Policy verification precedes request-driven database opening, persistent locks
and export. Every actual fetch/push attempt, including retry and recovery,
rechecks authorization. API failure, timeout, malformed results or insufficient
permissions block the operation; there is no cached-success fallback. Tray and
MCP surfaces report the refusal rather than successful delivery.

Verification and remote publication cannot be one atomic GitHub operation:
permissions can change after a check. A refusal after an earlier authorized
import/export prevents subsequent publication and delivery stamps; it does not
retroactively roll back that local work. Making a repository public immediately
exposes its existing history. This guard does not rewrite history, redact old
commits or protect against arbitrary code running with the same OS/account
privileges. Configure and review every participating device separately.

Run the preservation regression gate with the normal bridge smoke checks:

```bash
python -m pytest -q tests/test_bridge_parent_preservation.py tests/test_bridge_bootstrap_preservation.py tests/test_bridge_unresolved_links.py tests/test_entity_public_bridge.py
python bin/bridge_ops.py smoke
```

A running MCP process must be reconnected after updating its code to load the
new `CLEAR` callable. A fresh bridge worker loads the updated code on launch.
Unit tests and a private Git push do not prove that another machine has imported
the data; that still needs a separate endpoint receipt.

## Hidden status conflicts

An older status field/event must not make an unversioned `archived` or
`cancelled` row visible again. Import and audit preserve that row and its
scheduling fields. Export reports `blocked_by_task_export_conflict` before
authoring generated files or copying attachments, including for aged-out public
tasks. This gate applies to the export phase; Git pull and legacy migrations can
already have changed downloaded transport files.

Confirm the intended hidden status explicitly with
`update_task(task_id=..., status="archived")` or `status="cancelled"`, then retry
the normal bridge sync. That command records one genuine caller-authored status
event even when the row already has the requested hidden value. Further
consistent confirmations are no-ops. Do not edit field clocks or synthesize an
archive event from `tasks.updated_at`.

A deliberate local API reopen still works. A peer reopen also works when a
genuine later status event follows a matching versioned hidden closure; both
events must match the UUID, status field, value and field/event clock. A newer
value-only clock or a bookkeeping event is insufficient. Legacy hidden rows
without that causal closure token require explicit local confirmation.
This uses existing event authorship and clock ordering, rather than a new
causal-token protocol; an unversioned repeat archive that preserves an old hidden
token remains ambiguous. Use the versioned API for every status write.

The synthetic incident and adversarial regressions are:

```bash
python -m pytest -q tests/test_hidden_status_preservation.py tests/test_merge.py tests/test_memory_audit.py tests/test_task_status_cas.py tests/test_auto_archive.py
```

The OODA plan and release evidence are in
[`HIDDEN_STATUS_OODA_20261002.md`](HIDDEN_STATUS_OODA_20261002.md).

## Still manual

These remain operator checks and are not closed by unit tests:
- fresh-machine recovery from bridge only
- attachment byte/open/remove parity on a second machine
- long-lived tray session observation for hidden churn
- safe merge conflict recovery with user-managed bridge files present
