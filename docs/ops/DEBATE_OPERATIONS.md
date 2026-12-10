# Debate Operations

## Goal

Keep autonomous debate wake delivery supervised and diagnosable. The primary
path is a post-commit kernel event into the resident pump; durable
`debate_delivery_queue` rows identify the exact addressed work. Client hooks and
adaptive replay sweeps cover mixed-version clients, missed events, stale claims,
and crash recovery.

This wake/pump path is deliberately **operator-supervised and
resource-governed**: delivery is gated by the local machine's current condition,
`no_action` is a normal zero-touch completion (not a failure), and the controls
here describe existing service behavior — this document changes none of it. The
bounded coordination claim built on top of these controls is mapped in
the [`README` external claim boundary](../../README.md#external-claim-boundary-frozen-claim-set).

## Fast commands

```bash
python bin/debate_ops.py doctor
python bin/debate_ops.py refresh-hooks
python bin/debate_ops.py install-service
python bin/debate_ops.py status
python bin/debate_ops.py start
python bin/debate_ops.py stop
python bin/debate_ops.py uninstall
python bin/debate_ops.py smoke
python bin/debate_ops.py native-inbox
```

### Native inbox checkpoints (roles 4.2)

During focused work, the current Codex session runs `native-inbox` at a work
checkpoint every 1–3 minutes by default. The command uses `CODEX_THREAD_ID` and
the native queue in the active Codex profile. It reports native `pending`
separately from `unread` items awaiting a decision. For one or two unread
items it keeps native order. For three or more it sorts unread items by newest
transport send time, with native queue order and receipt ID as deterministic tie
breakers. Decided items remain visible after them, with their decisions.
`checked_at_ms` and signed `age_ms` let the operator check the send time against
the clock. Equal or future timestamps need explicit authority checks.

Use the native UI to read delivered messages. For items still pending,
`--show-content` displays them in the reported order in the current terminal.
Avoid redirecting that output to the receipt log. The receiver checks the whole
set, preserves a valid earlier obligation, and records the reviewed decision:

```bash
python bin/debate_ops.py native-inbox --decide RECEIPT retain
python bin/debate_ops.py native-inbox --decide RECEIPT superseded --superseded-by NEW_RECEIPT
```

`act` records the decision to proceed under existing authority. `retain` keeps
an obligation open for later handling. `superseded` needs an explicitly
verified replacement receipt in the same thread. Receipt state never runs work,
acks the native queue, or sends a message. The command reports unverified or
conflicting decisions in `trace.decision`; validate it before treating a decision
as recorded.

The optional local `debate_native_inbox_receipts` table stores a native receipt,
thread, send time, first observation time, decision, decision time, and an
explicit replacement reference. Repeated polls retain the first observation.
An empty poll leaves the memory DB unopened. A locked or unavailable memory DB
returns `trace.status=unavailable` with the native result intact and reports an
unknown unread count (`null`) for nonempty pending results. `--no-trace`
provides a direct diagnostic read. The pending queue cannot establish the receipt
of a message already consumed before the checkpoint. The resident debate pump
and native delivery path operate independently of this agent checkpoint.

For an already delivered message, use the same ledger through `native-receipt`.
Choose `--transport claude --evidence RECIPIENT_JSONL --line N` for an exact
verified native peer event. Choose `--transport codex --evidence SNAPSHOT_JSON`
for earlier metadata-only `native-inbox` output. Both require `--receipt ID`
and `--recipient SESSION_UUID`; the command checks them against the source.
Use the authentic local event or snapshot. `--evidence-sha256` checks the
exact bytes against a separately reviewed digest.
Use the receiver's native event to establish the time a Claude message reached
its session. A Codex queue snapshot establishes the dispatch receipt and the
observer's time. Acknowledgment needs its own evidence. The ledger records the
source SHA-256 and keeps the original event and message body in their native
source. `--decision` can record a separately verified triage decision.

`native-inbox --review-closeout` lists retention decisions for the current
Codex thread. It reads both databases in read-only mode and displays no
message content.

#### Close out a handled service message

Send a service coordination message with the helper from the same authorized
Codex profile as the recipient. It queues the exact UTF-8 text once, displays
the native stdout, and saves the matching sender receipt.

```powershell
python bin/send_codex_with_receipt.py --thread RECIPIENT_UUID --message-file MESSAGE.txt
```

If the native outcome is unconfirmed or the receipt write fails after queue
acceptance, check the exact recipient and input in the native queue or
transcript before considering another send.

In the recipient's active Windows Codex 0.172.0, 0.173.0, or 0.175.0 turn, run the
following commands as foreground PowerShell tool calls. Use the first command before
handling the exact pending receipt. Keep the content in the session. Use the
second after verifying the durable result for that input and its file hash.

```powershell
python bin/debate_ops.py native-inbox --read-for-closeout RECEIPT
python bin/debate_ops.py native-inbox --consume RECEIPT --result-evidence RESULT --result-evidence-sha256 SHA256 --disposition completed
```

The receiver finds the matching metadata file in
`CODEX_HOME/native-service-receipts/THREAD/RECEIPT.json`. For an independently
verified historical send, add `--sender-receipt FILE --sender-receipt-sha256 SHA256`.
Use `--disposition handed-off` when the durable evidence records who took
responsibility for the obligation.

If the read reports `result_committed_at_ms`, resume closeout with
`native-inbox --consume RECEIPT`. The same command retries a committed
result after interruption. `deleted` and `already_deleted` confirm removal.
Keep an edited item on `native_item_changed`. On `no_longer_pending`, check
the native turn or transcript against the saved client message ID. Preserve
the durable result and skip repeating the work. See the backend and upgrade
conditions in [Codex queue closeout](../design/CODEX_QUEUE_CLOSEOUT.md).

If the runtime is unsupported, wait for the regular native turn before taking
on pending work. If the regular queue displays an already handled service
input, match it to the saved receipt or input hash and verify the durable
result. Close out the handled input quietly, with no separate acknowledgment
or status reply for its reappearance. Urgent STOP instructions still apply
immediately.

## Windows runtime (REV 2.2 zero-paste delivery)

On Windows the same commands manage a resident user-level pump. `install-service`
first tries a **user-level Scheduled Task** (`SqliteMemoryDebatePump`); on a
managed machine where IT policy denies `schtasks /Create` (observed on this
host: `ERROR: Access is denied.`) it automatically falls back to an **HKCU
`...\CurrentVersion\Run` entry** — user-writable, starts at logon, no admin.
`status`/`doctor` report which mechanism is active (`autostart_mechanism`).
Trade-off: the Run-key path has **no automatic restart-on-failure** (only the
Scheduled Task does); a crashed pump is restarted at next logon or via
`debate_ops.py start`. `MultipleInstances=IgnoreNew` is enforced regardless by
an atomic named-mutex singleton guard inside the pump. `doctor` treats a
running pump + a present autostart mechanism as **mandatory** checks. No admin
required either way:

- runs hidden at user logon via `pythonw.exe`, working directory = repo,
  `MultipleInstances=IgnoreNew`, automatic restart on failure;
- initial machine cap `--max-concurrent-workers 2` (the resource governor may
  lower it; backlog waits and is never lost) and
  `--mcp-prefix mcp__sqlite_unified__` for spawned claude workers;
- **post-commit wake**: `debate_post` / `debate_post_with_recipients` fire the
  named kernel event `Local\SqliteMemoryDebateWakeV1` strictly AFTER the DB
  commit. The pump blocks on that event (`WaitForMultipleObjects`), so ordinary
  delivery does not wait for a timer. An adaptive 30s → 60s → 120s → 240s →
  300s timeout sweep replays a crash between commit and signal; the sweep is a
  recovery watchdog, never the normal delivery mechanism;
- **target isolation**: every new official executor role is a numbered address
  (`EXECUTOR_1`, `EXECUTOR_2`, ...); the DB permits exactly one active owner per
  `(topic, role)` and exactly one active role per `(topic, session_id)`;
- **graceful stop**: `debate_ops.py stop` sets
  `Local\SqliteMemoryDebatePumpStopV1`; the pump exits after the current scan
  without killing in-flight workers (`schtasks /End` only as fallback);
- **worker identity** is `pid + create_time` (recorded in the spawn receipt) —
  a reused PID is never accepted as the old worker, and a pump restart never
  retires a live Windows worker;
- workers spawn hidden (`CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`) with a
  `shutil.which`-resolved executable and a bounded spawn-log directory
  (`DEBATE_WAKE_AGENT_LOG_KEEP`, default 50);
- `status`/`doctor` read `~/.claude/memory/debate_pump_heartbeat.json`
  (pid + create_time + ts) and distinguish running / stale / stopped;
- resource governor: memory comes from psutil (Win32 fallback); zero total
  memory is a loud adapter error, never `mem_available_low_0mib`; unknown
  temperature lands in the guarded-concurrency tier, never a permanent block.

The `debate_wake.disable` and `debate_wake.sleep_until` kill-switch files
below remain authoritative on Windows exactly as on Linux.

`doctor` checks the three operational invariants:

- live debate hooks match tracked repo hooks for `debate_pump.py` and
  `debate_wake.py`
- `/home/rmanov/.npm-global/bin/codex` routes through
  `/home/rmanov/.local/bin/codex-debate-wrapper`, with `codex-real` preserved
- the `systemd --user` debate pump service is enabled and active

`install-service` copies the tracked user unit to
`~/.config/systemd/user/sqlite-memory-debate-pump.service`, reloads systemd,
enables the service, and restarts it.

For boot/log-out resilience, enable user lingering once:

```bash
loginctl enable-linger "$USER"
```

`refresh-hooks` copies tracked hook files to the live Claude hook directory and
updates the runtime parity manifest.

`smoke` runs the focused debate runtime tests for hook dispatch, binding
lifecycle, runtime parity, and operator helpers.

## Service Policy

The service uses `KillMode=process` because wake-spawned agents run as child
processes. Restarting the pump must not kill in-flight Claude or Codex workers.

The unit sets `DEBATE_WAKE_ACTION=agent` with `DEBATE_RESOURCE_BUDGET=auto`.
The pump and PostToolUse hook both evaluate the local machine's current
condition before spawning: temperature, available RAM, swap headroom, load,
memory pressure, and live agent count. Critical heat, memory pressure, or a
large existing worker set pauses real wake delivery without advancing the pump
cursor; healthy machines can run a small bounded worker budget automatically.
`STATUS` is intentionally excluded from the service action kinds.

Temperature throttling is based on sustained heat, not a single sensor point.
Raw core spikes in the hot-but-not-critical range are soft signals; the
governor blocks only after a short exponentially weighted moving average stays
at or above 96C for enough samples. Only an extreme critical temperature
of 105C or above is allowed to block immediately.

Emergency spawn stop is explicit and auditable: creating
`~/.claude/memory/debate_wake.disable` forces PostToolUse wake resolution to
skip real agent delivery. Remove that file only after the resource governor
reports a non-blocked tier and the operator accepts renewed spawning.

Operator rest windows use a separate sleep gate, not the emergency disable
switch. Write an ISO timestamp or `{"until":"..."}` JSON to
`~/.claude/memory/debate_wake.sleep_until`; the resource governor returns
`tier=sleep`, does not advance the pump cursor, and automatically removes the
file after the timestamp passes.

Wake delivery must preserve the protocol's high-signal message economy. A wake
is successful when the worker either posts one material response or completes
the claim through `debate_worker_no_action`; it is not a failure when no debate
message is written. Operators should prefer no-action completion for duplicate
adoptions, repeated ACKs, and STATUS-only triggers that do not change the next
action.

Backlog triage is deterministic. Before restarting the pump after an outage or
resource block, inspect `debate_work_queue` and set/adjust `P0`..`P7` lanes
with `debate_set_topic_priority`. The service budget decides how many workers
may run on the current machine; the work queue decides which topics deserve
that scarce budget first.
