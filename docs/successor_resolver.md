# Opt-in successor lookup

This independent Python API does not change standard retrieval, context packs,
schema, or write policy. It accepts exact canonical fact ID and an explicit
caller-authorized (fact_scope, subject, predicate) tuple. Use an existing
caller-owned transaction on an explicit read-only SQLite connection with
sqlite3.Row and PRAGMA query_only=ON. Only direct chunk provenance is supported;
unknown or contested evidence HOLD. Either endpoint of an active native
contradiction edge (including cross-scope or missing identity) is a veto, even
if the cached contradiction count is zero. Inactive links are not active vetoes;
other fact content is never selected by this check.

The independent trusted authority issues canonical JSON manifest schema=1,
complete=true, scope=[fact_scope,subject,predicate], policy_revision, epoch,
captured_at (timezone required), rows_digest (digest(capture(conn, scope))),
anchors=[{fact_id,fingerprint}], edges=[{from_id,from_fingerprint,to_id,
to_fingerprint}]. Each fingerprint binds the complete captured record including
its verified direct chunk provenance and reciprocal native links. A trusted
tombstone with signed exact identity and edge can resolve a missing old fact;
never infer a missing pointer or re-use identity based on string similarity.

The caller supplies original canonical manifest bytes, HMAC-SHA256 hex
signature, separate trusted secret (>=32 bytes), expected SHA-256 manifest
digest and epoch, short validity window, and current authorization and snapshot
callbacks. Expected digest/epoch and callbacks must not be derived from the
untrusted data being searched. The authority must establish completeness and
identity before signing; this code cannot prove it is correct or uncompromised.
HMAC is symmetric, not non-repudiation. No signing capability belongs to a
read-only searcher.

PASS returns only identity and fingerprints, never fact text or approval for
external effects. All unknown, incomplete, contested, expired, branch, cycle,
stale revision, scope conflict or unauthorized results HOLD. A read transaction
and rechecks establish an observed snapshot only; they do not prove external
action atomicity or prevent ABA. Recheck under the caller's appropriate
transaction and separately enforce permissions before effects. The API is not
an access-control boundary or a production authority implementation.
