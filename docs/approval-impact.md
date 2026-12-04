# Review impacts on recorded approvals

Call `explain_approval_impact` on `sqlite-memory-intel` or `sqlite-memory-unified`.
The tool compares caller-supplied snapshots. It does not import, store or
authenticate approvals or observations, subscribe to changes, or send messages.
The calling integration owns the active approval queue, source access, and
the mapping of a record's material fields to a stable opaque revision.

Example arguments (synthetic artifacts only):

```json
{
  "scope": "org-fixture",
  "approvals": [
    {"scope": "org-fixture", "action_id": "reminder-A", "action_revision": "draft-1", "approval_id": "receipt-A", "dependencies": [{"source": "invoice-A/due", "approved_revision": "due-1"}]},
    {"scope": "org-fixture", "action_id": "reminder-B", "action_revision": "draft-1", "approval_id": "receipt-B", "dependencies": [{"source": "invoice-B/due", "approved_revision": "due-5"}]}
  ],
  "observations": [
    {"scope": "org-fixture", "source": "invoice-A/due", "state": "current", "revision": "due-2"},
    {"scope": "org-fixture", "source": "invoice-B/due", "state": "current", "revision": "due-5"}
  ]
}
```

Only `reminder-A` is `affected`; `reminder-B` is `no_observed_change`.
Do not bundle unrelated metadata into a revision if changing it would not
change the approved action. Scope must be exact and uniform in one call;
it is an input consistency check, **not** an authentication or tenant ACL.
Absent or `unverified` observations are `unresolved`. Several incompatible
observations claimed as current are also unresolved, not settled by votes.
Use `withdrawn` without a revision only for a reliably confirmed withdrawal.
Do not declare a stale event `current`; the caller must establish the current
version from an authoritative source, with any ordering or expiry it requires.

The response always includes `authorizes_action: false`. In particular,
`no_observed_change` is not proof of permission, freshness at send time,
or lack of intervening updates. This tool is for a review list near an
existing approval workflow. Production admission and its race window require
a separate, version-bound provider contract. Never send or regenerate an
approval based only on this comparison. Process only records the caller is
allowed to see. Send opaque identifiers, not personal data or document bodies.
The tool limits each call to 200 actions, 32 dependencies per action and
1,000 observations; chunks must still carry the relevant current observations.
