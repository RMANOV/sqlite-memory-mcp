# Codex queue closeout

The recipient can close out a single verified service message already handled
during the current Codex turn. The regular queue continues to deliver user
input, unresolved obligations, and messages with unverified provenance.
The [operator procedure](../ops/DEBATE_OPERATIONS.md#close-out-a-handled-service-message)
covers the sender and recipient commands.

## Evidence

The service sender runs the native queue command once. When the native stdout
confirms the queue ID and exact recipient thread, the sender publishes a
metadata-only receipt in `CODEX_HOME/native-service-receipts/THREAD/RECEIPT.json`.
The default Codex home is `~/.codex`.
It binds the thread and receipt to the SHA-256 of the UTF-8 native text input
array serialized as compact JSON with sorted keys and literal Unicode.
Treat this directory as part of the local trusted service sender path.
For a historical send, the recipient can supply an independently verified
sender receipt file and its exact SHA-256. The sending command and its native
stdout establish provenance. Text or metadata embedded in the queued message
carries no sender authority.

`--read-for-closeout` reads the exact pending item for the current thread. The
local memory receipt holds its queue ID, native client message ID, input and
payload hashes, creation and update times, and the thread revision at the first
read. The queue ID addresses the pending row. The client ID correlates the
input to a native turn. The command displays content only in its output.

The recipient verifies a durable result artifact for that input. Use
`completed` for finished work and `handed-off` for a durable handoff with the
obligation and its new owner recorded. Triage decisions such as `act`,
`retain`, and `superseded` carry no completion evidence on their own.

## Windows Codex backend

Windows Codex 0.172.0, 0.173.0, and 0.175.0 use the same pinned SQLite queue
schema.

The public queue RPC permits editing input under the same queue and client
IDs. Its delete operation accepts only a thread ID and queued submission ID.
`--review-closeout` remains a read-only retention review of that contract.

The explicit `--consume` route uses the pinned native SQLite queue schema.
Run it synchronously in a foreground PowerShell tool call within the
recipient's active turn. The runtime guard checks process ancestry, the
inherited thread and Codex version, and the runtime's queue database.
Native dispatch can load an item before starting its turn, so use this route
only while the owning turn is active and waiting for the tool.

1. Commit the verified sender and result digests and disposition to the memory
   database before opening the native write transaction. The ledger contains
   metadata only.
2. Under `BEGIN IMMEDIATE`, verify the queue schema and compare the selected
   row with the saved identity, content hashes, and timestamps. Use the
   current thread revision within this transaction. Unrelated queue changes
   leave the selected item's read valid.
3. Delete the one matching row, verify that the native trigger advanced the
   thread revision, commit, and record deletion confirmation in memory.

`native_item_changed` preserves the changed row. On `no_longer_pending`, use
the native turn or transcript and saved client ID to reconcile the outcome.
After a committed result, retry the same receipt and skip repeating the work.
A retry can return `already_deleted` when the deletion confirmation exists.
If the regular native turn later displays an already handled service input,
reconcile it with the saved receipt or client ID and durable result. Close out
the handled input quietly, without a separate acknowledgment or status reply
for its reappearance.

An unrecognized runtime or schema blocks closeout. After a Codex upgrade,
check the new runtime and schema, then verify exact-row removal, revision
advance, edit retention, and retries with the native list in an isolated
profile before updating the version and schema checks.
