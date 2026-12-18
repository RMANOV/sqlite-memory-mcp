# Release Confidence

## Rationyx MCP Kit 1.1.0

[Verify the distribution](../../releases/rationyx-mcp-v1.1.0/) before using its
evidence. The Kit reconstructs the application tree from revision
`d27a8337ee0d9690706cd8e3d005c0ea3911edad`.
Later documentation changes can affect wheel metadata. Compare the rebuilt
wheel against the Kit's own application lock.

Two fresh installations on one Fedora 45 host ran 130 focused tests each.
The probes restored plain v1 and gzip v2 generations, recovered a committed
WAL write, excluded a later change, rejected a damaged archive and preserved
an existing destination. The rollback rehearsal restored gzip with 3.14.0
and then wrote to that copy with Kit 1.0.0. These headless tests used
synthetic data. They exclude live migration, external attachments and GUI
operation.

## December 2026 headless pilot

The following results apply to **Kit 1.0.0**.

The [pinned pilot](PINNED_INSTALL.md) targets
[`f07ce42186af239741b5aeae2668fb85813479ce`](https://github.com/RMANOV/sqlite-memory-mcp/commit/f07ce42186af239741b5aeae2668fb85813479ce).
[CI run 47534031031](https://github.com/RMANOV/sqlite-memory-mcp/actions/runs/47534031031)
passed the lint-and-test and registry-smoke jobs. CI used Python 3.11.
The separate Linux x86-64 pilot used CPython 3.12.16 and the
[locked wheels](pins/). Two fresh builds on one host produced application
wheel SHA-256 `dbc1185b8ea5b2103c474454b6ab0d6bd0c4f6813bda84dd996a71cd74bf4878`.
Both runs passed 46 focused tests. The second run blocked creation of IPv4
and IPv6 sockets after staging.

The installed console scripts reported 9 Core, 64 Intel and 110 Unified tools
over stdio. Both approval-impact calls classified changed, unchanged and
missing evidence separately, with `authorizes_action` set to `false`.
Doctor, demo, SQLite integrity checks and tool calls used only synthetic data.
The [signed kit](../../releases/rationyx-mcp-v1.0.0/) also exercises a
SQLite backup with a committed WAL write. A second write after the backup
must be absent on restore. The restored database must pass the doctor,
integrity and foreign key checks and preserve all sampled rows.
This evidence covers one headless profile. GUI, bridge, external client
registration, multi-host reproducibility and production readiness remain
outside its scope.

## Historical release record for v3.7.2

Date: 2026-04-25
Release anchor: `v3.7.2` / `1efb17f`

This page documents the checks used to build confidence in the April release.
It is intentionally practical: every release-quality claim below should be
backed by a command, a test, or an explicitly named manual check.

### What Was Verified in April

The release was checked locally with:

- install doctor on a disposable database
- demo quickstart on the same disposable database
- focused tests for install/demo flow, tray dialogs, bridge operations, and
  runtime hook parity
- bridge hook refresh in dry-run mode
- bridge smoke tests for export/import, worker safety, and tray-side sync paths

The final local status was clean against `origin/main` after the documentation
update.

### Historical checks for v3.7.2

For a separate v3.7.2 checkout with the required extras, use an isolated test account. Bridge checks can inspect local configuration. These historical commands do not test the December tool.

```bash
demo_dir=$(mktemp -d) || exit 1
export SQLITE_MEMORY_DB="$demo_dir/synthetic.db"
sqlite-memory-doctor --db "$SQLITE_MEMORY_DB" --check-gui --check-bridge --json
sqlite-memory-demo --db "$SQLITE_MEMORY_DB" --json
pytest -q tests/test_install_demo_flow.py tests/test_tray_dialogs.py tests/test_bridge_ops.py tests/test_runtime_parity.py
python bin/bridge_ops.py refresh-hooks --dry-run
python bin/bridge_ops.py smoke
```

Expected high-level result:

- doctor returns `ok: true`
- demo creates a project, entity, task, and note
- focused tests pass
- hook refresh dry-run reports no drift
- bridge smoke passes

## Release-Quality Signals for v3.7.2

### Install And Demo Path

`sqlite-memory-doctor` and `sqlite-memory-demo` are the first confidence gates.
They check database initialization, dependency discovery, optional GUI
availability when requested, and sample data creation. A protocol probe
provides additional evidence that the installed server can start.

### Tray And Reminder Path

Focused tray dialog tests cover the UI-side reminder and recurring-task flows.
These tests are not a replacement for manual tray usage, but they catch the
highest-risk regressions around task creation and edit surfaces.

### Bridge Runtime Path

`bridge_ops refresh-hooks --dry-run` checks whether tracked bridge hooks match
the live runtime hook directory. `bridge_ops smoke` then exercises the bridge
export/import and worker-safety paths.

This matters because a green repository is not enough if the local runtime is
still using stale hook files.

### Runtime Boundary Path

Premium and private-runtime features are not treated as active by default. The
public host expects signed, machine-bound, policy-aware inputs before protected
runtime paths are allowed.

For release confidence, the important property is not that premium code exists
in this repository. It does not. The important property is that the public host
has explicit allow/deny gates and audit paths when those features are wired by
an operator.

## What Is Not A Release Gate

Static badges, broad scan summaries, and third-party safety labels are not
release-confidence evidence unless they scan the actual repository state and
produce reproducible output.

A badge can be useful as decoration. It should not replace local doctor, demo,
tests, bridge parity, or smoke checks.

## Known Manual Checks

These are still manual confidence gates and should be run before relying on the
system across machines:

- fresh-machine restore from bridge-only state
- cross-machine tray create/edit checks for reminders, recurring tasks, and
  attachments
- long-lived tray observation for hidden writes or sync churn
- generated-file conflict recovery with user-managed bridge files present
- context-pack false-positive checks before using retrieved context in executor
  workflows

## Scope Of The Claim

`v3.7.2` can be presented as a locally verified release with repeatable
install/demo/bridge confidence checks.

It should not be presented as proof of:

- perfect memory
- complete recovery coverage on every machine
- semantic merge correctness under every concurrent edit
- third-party scanner verification
- enterprise-grade deployment hardening

The near-term release-quality focus is install clarity, demo reliability, tray
stability, bridge reliability, and real user or pilot feedback.
