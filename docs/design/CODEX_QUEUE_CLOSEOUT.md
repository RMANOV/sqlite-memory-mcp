# Codex queue closeout

## Installed protocol and limit

The installed Codex CLI 0.172.0 experimental schema gives
`thread/queue/list` rows an `id` (`queuedSubmissionId`),
`clientUserMessageId`, `input`, and optional caller-supplied metadata.
The client ID correlates a submission or turn. The queue ID addresses the
pending entry. The debate trace receipt is the local ledger's observation
key. The current SQLite reader aliases the queue database row ID as that
receipt. Treat them as separate roles and verify any equality in the
specific native evidence. The list supplies no authenticated author or
revision suitable as a deletion precondition.

`thread/queue/update` can replace input under the same queue and client IDs.
`thread/queue/delete` accepts only `threadId` and `queuedSubmissionId` and
returns `deleted`. A fresh list followed by a bare delete still has a race.
The retention review refuses every item on this contract, even if the local
triage label is `superseded` or the message claims a finished result. The
current implementation performs no native write and makes no ledger entry.

## Acceptance gate for future native removal

1. Use `thread/queue/list` in the exact current session, including all pages.
   Bind the queue ID and client message ID to trusted sender evidence and
   the unchanged input digest and native revision. Message text, an
   allowlist by itself, and caller-supplied metadata cannot establish origin.
2. Verify a durable result record or an explicit supersession record in the
   local debate store with a verified successor in the same session and
   obligation. Commit the result before attempting native removal. On a
   restart, reopen and verify the same record. An absent queue item needs a
   turn or transcript readback before classifying it as consumed or complete.
3. Use a server operation that compares input identity and pending state
   atomically as part of deletion. On conflict, pickup, or ambiguous response,
   read back by exact IDs before any further action. A readback of absence
   alone cannot distinguish deletion from pickup. Preserve the completion
   record in all cases. Keep native queue writes out of SQLite.

The disposable native probe intentionally exercises the unsupported bare
delete against a synthetic item to expose the race. It is not a procedure
for operating the live queue.
