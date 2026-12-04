"""Read-only comparison of caller-supplied approvals and source revisions.

This is not an approval issuer/verifier or an execution gate. It does not read
or mutate an external queue or the memory database.
"""
from collections import defaultdict
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


Identifier = Annotated[str, Field(strict=True, min_length=1, max_length=192, pattern=r"^[!-~]+$")]
MAX_APPROVALS = 200
MAX_OBSERVATIONS = 1000


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ApprovalDependency(_Record):
    source: Identifier
    approved_revision: Identifier


class ActionApproval(_Record):
    scope: Identifier
    action_id: Identifier
    action_revision: Identifier
    approval_id: Identifier
    dependencies: Annotated[list[ApprovalDependency], Field(min_length=1, max_length=32)]


class SourceRevision(_Record):
    scope: Identifier
    source: Identifier
    state: Literal["current", "withdrawn", "unverified"]
    revision: Identifier | None = None

    @model_validator(mode="after")
    def revision_agrees_with_state(self):
        if (self.state == "current") != (self.revision is not None):
            raise ValueError("revision is required for current and forbidden otherwise")
        return self


def assess_approval_impact(
    scope: Identifier,
    approvals: Annotated[list[ActionApproval], Field(max_length=MAX_APPROVALS)],
    observations: Annotated[list[SourceRevision], Field(max_length=MAX_OBSERVATIONS)],
) -> dict:
    """Compare exact versions. Input origins and freshness are not verified here."""
    if len(approvals) > MAX_APPROVALS or len(observations) > MAX_OBSERVATIONS:
        raise ValueError("batch too large")
    refs = defaultdict(set)
    for observation in observations:
        if observation.scope != scope:
            raise ValueError("mixed scope: observations")
        refs[observation.source].add((observation.state, observation.revision))

    queue = {}
    receipts = {}
    for approval in approvals:
        if approval.scope != scope:
            raise ValueError("mixed scope: approvals")
        bound = {}
        for dep in approval.dependencies:
            if dep.source in bound and bound[dep.source] != dep.approved_revision:
                raise ValueError("one approval has conflicting bound revisions")
            bound[dep.source] = dep.approved_revision
        key = (approval.action_id, approval.action_revision)
        signature = tuple(sorted(bound.items()))
        reference = (key, signature)
        if approval.approval_id in receipts and receipts[approval.approval_id] != reference:
            raise ValueError("one approval ID has inconsistent snapshots")
        receipts[approval.approval_id] = reference
        if key in queue and queue[key] != (approval.approval_id, signature):
            raise ValueError("multiple approval snapshots for one action revision")
        queue[key] = (approval.approval_id, signature)

    result = {
        "scope": scope,
        "provenance": "caller_supplied_not_verified",
        "authorizes_action": False,
        "affected": [],
        "unresolved": [],
        "no_observed_change": [],
    }
    for (action_id, action_revision), (approval_id, dependencies) in sorted(queue.items()):
        changed, uncertain = [], []
        for source, approved in dependencies:
            states = refs.get(source, set())
            verified = states - {("unverified", None)}
            if len(verified) > 1:
                uncertain.append({"source": source, "reason": "conflicting_current_observations"})
            elif not verified:
                reason = "unverified_observation" if states else "missing_observation"
                uncertain.append({"source": source, "reason": reason})
            else:
                state, current = next(iter(verified))
                if state == "withdrawn" or current != approved:
                    changed.append({
                        "source": source, "reason": "source_withdrawn" if state == "withdrawn" else "revision_changed",
                        "approved_revision": approved, "observed_revision": current,
                    })

        row = {"action_id": action_id, "action_revision": action_revision, "approval_id": approval_id}
        if changed:
            result["affected"].append({**row, "changes": changed, "unresolved_dependencies": uncertain})
        elif uncertain:
            result["unresolved"].append({**row, "unresolved_dependencies": uncertain})
        else:
            result["no_observed_change"].append(row)
    return result
