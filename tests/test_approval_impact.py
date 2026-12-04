import asyncio

import pytest
from fastmcp import Client
from pydantic import ValidationError

from approval_impact import ActionApproval, SourceRevision, assess_approval_impact
from intel_server import mcp
from unified_server import mcp as unified_mcp


def approval(action, source="invoice-A/due", revision="v1", *, scope="scope-A"):
    return ActionApproval(scope=scope, action_id=action, action_revision="draft-v1",
                          approval_id=f"approval-{action}",
                          dependencies=[dict(source=source, approved_revision=revision)])


def observed(source="invoice-A/due", revision="v2", state="current", *, scope="scope-A"):
    return SourceRevision(scope=scope, source=source, revision=revision, state=state)


def test_selective_and_version_bound():
    a, b, c = approval("draft-old"), approval("draft-next", revision="v2"), approval("draft-other", source="invoice-B/due")
    result = assess_approval_impact("scope-A", [b, a, c], [observed(), observed("invoice-B/due", "v1")])
    assert result["authorizes_action"] is False
    assert result["provenance"] == "caller_supplied_not_verified"
    assert result["unresolved"] == []
    assert [r["action_id"] for r in result["no_observed_change"]] == ["draft-next", "draft-other"]
    assert result["affected"] == [{
        "action_id": "draft-old", "action_revision": "draft-v1", "approval_id": "approval-draft-old",
        "changes": [{"source": "invoice-A/due", "reason": "revision_changed",
                     "approved_revision": "v1", "observed_revision": "v2"}],
        "unresolved_dependencies": [],
    }]


@pytest.mark.parametrize(("observations", "reason"), [
    ([], "missing_observation"),
    ([observed(revision=None, state="unverified")], "unverified_observation"),
    ([observed(), observed(revision="v1")], "conflicting_current_observations"),
    ([observed(), observed(revision=None, state="withdrawn")], "conflicting_current_observations"),
])
def test_unknown_is_not_unaffected_or_changed(observations, reason):
    result = assess_approval_impact("scope-A", [approval("draft")], observations)
    assert not result["affected"] and not result["no_observed_change"]
    assert result["unresolved"][0]["unresolved_dependencies"][0]["reason"] == reason


def test_withdrawn_and_unresolved_can_coexist_for_one_action():
    a = approval("x")
    a = ActionApproval.model_validate(a.model_dump() | {
        "dependencies": a.model_dump()["dependencies"] +
        [{"source": "terms/amount", "approved_revision": "a1"}],
    })
    result = assess_approval_impact("scope-A", [a], [observed(revision=None, state="withdrawn")])
    assert result["affected"][0]["changes"][0]["reason"] == "source_withdrawn"
    assert result["affected"][0]["unresolved_dependencies"] == [{"source": "terms/amount", "reason": "missing_observation"}]


def test_scope_and_conflicting_replays_rejected():
    with pytest.raises(ValueError, match="mixed scope"):
        assess_approval_impact("scope-A", [approval("x", scope="scope-B")], [])
    with pytest.raises(ValueError, match="mixed scope"):
        assess_approval_impact("scope-A", [approval("x")], [observed(scope="scope-B")])
    a, b = approval("x"), approval("x", revision="v2")
    with pytest.raises(ValueError, match="inconsistent"):
        assess_approval_impact("scope-A", [a, b], [])
    b = b.model_copy(update={"approval_id": "different-receipt"})
    with pytest.raises(ValueError, match="multiple approval snapshots"):
        assess_approval_impact("scope-A", [a, b], [])
    with pytest.raises(ValidationError):
        observed(revision="not-allowed", state="withdrawn")


def test_determinism_duplicates_and_unrelated_source():
    a, b = approval("a"), approval("b", source="invoice-B/due")
    one, two = observed(), observed("invoice-B/due", "v1")
    baseline = assess_approval_impact("scope-A", [a, b], [one, two])
    assert assess_approval_impact("scope-A", [b, a, a],
        [two, one, one, observed("unrelated"), observed(revision=None, state="unverified")]) == baseline
    assert "unrelated" not in repr(baseline)


def test_authorized_input_does_not_infer_freshness_or_order():
    # Opaque revisions are neither timestamps nor ordered integers; the caller
    # supplies the current observation, including rollbacks.
    result = assess_approval_impact("scope-A", [approval("x", revision="v12")],
        [observed(revision="v2")])
    assert result["affected"][0]["changes"][0]["observed_revision"] == "v2"


@pytest.mark.parametrize("server", [mcp, unified_mcp])
def test_mcp_registration_real_call_no_database(server, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("this tool must not open the SQLite database")

    monkeypatch.setattr("intel_server._get_conn", forbidden)
    monkeypatch.setattr("intel_server._get_conn_immediate", forbidden)

    async def exercise():
        async with Client(server) as client:
            tools = {t.name for t in await client.list_tools()}
            assert "explain_approval_impact" in tools
            result = await client.call_tool(
                "explain_approval_impact",
                {"scope": "scope-A", "approvals": [approval("x").model_dump()],
                 "observations": [observed().model_dump()]},
            )
            assert result.data["affected"][0]["action_id"] == "x"
            assert result.data["authorizes_action"] is False

    asyncio.run(exercise())
