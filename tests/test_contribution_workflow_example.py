"""Behavioral and recovery tests for the restartable contribution workflow (#56)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from docs.examples.contribution_workflow import (
    ContributionHost,
    EventEnvelope,
    FakeGitHubAdapter,
    IncompatibleCheckpointError,
    StaleRevisionError,
    TransportTimeoutError,
    build_machine,
    run_demo,
)

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


def _advance_to_ready(
    host: ContributionHost,
    adapter: FakeGitHubAdapter,
    *,
    pr_number: int = 42,
    sha: str = SHA_A,
    prefix: str = "e",
) -> None:
    if pr_number not in adapter.prs:
        adapter.create_pr(pr_number, sha, author="alice")
    else:
        adapter.push_revision(pr_number, sha)
    host.handle_event(
        EventEnvelope(
            event_id=f"{prefix}-push",
            source="author",
            event={"type": "REVISION_PUSHED", "pr_number": pr_number, "sha": sha},
        )
    )
    host.handle_event(
        EventEnvelope(
            event_id=f"{prefix}-ci",
            source="ci",
            event={"type": "CI_RESULT", "sha": sha, "result": "success"},
        )
    )
    host.handle_event(
        EventEnvelope(
            event_id=f"{prefix}-review",
            source="reviewer",
            event={
                "type": "REVIEW_RESULT",
                "sha": sha,
                "result": "approved",
                "reviewer": "bob",
            },
        )
    )


def test_shared_json_chart_pure_lifecycle_and_evidence_invalidation() -> None:
    machine, _ = build_machine()
    s = machine.initial_state
    assert s.value == "implementation"

    s = machine.transition(s, {"type": "REVISION_PUSHED", "pr_number": 7, "sha": SHA_A})
    assert s.value == "validation"

    # Review can arrive before CI; chart stays in validation until CI passes.
    s = machine.transition(
        s,
        {
            "type": "REVIEW_RESULT",
            "sha": SHA_A,
            "result": "approved",
            "reviewer": "bob",
        },
    )
    assert s.value == "validation"

    # Passing CI enters review and immediately advances via `always` to ready_to_merge.
    s = machine.transition(s, {"type": "CI_RESULT", "sha": SHA_A, "result": "success"})
    assert s.value == "ready_to_merge"

    # New revision invalidates prior CI and review evidence.
    s = machine.transition(s, {"type": "REVISION_PUSHED", "pr_number": 7, "sha": SHA_B})
    assert s.value == "validation"
    assert s.context["ci_sha"] is None
    assert s.context["review_sha"] is None

    # Stale SHA_A results are ignored.
    stale_ci = machine.transition(
        s, {"type": "CI_RESULT", "sha": SHA_A, "result": "success"}
    )
    stale_rev = machine.transition(
        stale_ci,
        {
            "type": "REVIEW_RESULT",
            "sha": SHA_A,
            "result": "approved",
            "reviewer": "bob",
        },
    )
    assert stale_rev.value == "validation"
    assert stale_rev.context["ci_result"] is None
    assert stale_rev.context["review_result"] is None


def test_host_enforces_event_authority_and_forbids_self_approval(
    tmp_path: Path,
) -> None:
    db = tmp_path / "wf.sqlite3"
    host = ContributionHost(db, workflow_id="pr-1", pr_author="alice")
    host.handle_event(
        EventEnvelope(
            event_id="e1",
            source="author",
            event={"type": "REVISION_PUSHED", "pr_number": 1, "sha": SHA_A},
        )
    )

    untrusted_ci = host.handle_event(
        EventEnvelope(
            event_id="e2",
            source="untrusted_model",
            event={"type": "CI_RESULT", "sha": SHA_A, "result": "success"},
        )
    )
    assert not untrusted_ci.accepted
    assert untrusted_ci.reason == "unauthorized_source:untrusted_model"

    host.handle_event(
        EventEnvelope(
            event_id="e3",
            source="ci",
            event={"type": "CI_RESULT", "sha": SHA_A, "result": "success"},
        )
    )
    self_approval = host.handle_event(
        EventEnvelope(
            event_id="e4",
            source="reviewer",
            event={
                "type": "REVIEW_RESULT",
                "sha": SHA_A,
                "result": "approved",
                "reviewer": "alice",
            },
        )
    )
    assert not self_approval.accepted
    assert self_approval.reason == "self_approval_forbidden"

    records = host.inspect_records()
    assert records["state"] == "review"
    assert [e["accepted"] for e in records["inbox_events"]] == [1, 0, 1, 0]


def test_atomic_transaction_crash_before_commit_leaves_no_partial_state(
    tmp_path: Path,
) -> None:
    db = tmp_path / "wf.sqlite3"
    adapter = FakeGitHubAdapter()
    host = ContributionHost(db, workflow_id="pr-42")
    _advance_to_ready(host, adapter)
    rev_before, _ = host.load_snapshot()

    def crash() -> None:
        raise RuntimeError("simulated power loss before COMMIT")

    with pytest.raises(RuntimeError, match="power loss"):
        host.handle_event(
            EventEnvelope(
                event_id="merge-1",
                source="maintainer",
                event={"type": "MERGE_REQUESTED", "expected_head_sha": SHA_A},
            ),
            before_commit_hook=crash,
        )

    rev_after, snap_after = host.load_snapshot()
    records = host.inspect_records()
    assert rev_after == rev_before
    assert snap_after.value == "ready_to_merge"
    assert records["effects"] == []
    assert all(e["event_id"] != "merge-1" for e in records["inbox_events"])


def test_duplicate_delivery_and_stale_cas_writer_are_rejected(tmp_path: Path) -> None:
    db = tmp_path / "wf.sqlite3"
    adapter = FakeGitHubAdapter()
    host = ContributionHost(db, workflow_id="pr-42")
    _advance_to_ready(host, adapter)
    ready_rev, _ = host.load_snapshot()

    first = host.handle_event(
        EventEnvelope(
            event_id="merge-req-1",
            source="maintainer",
            event={"type": "MERGE_REQUESTED", "expected_head_sha": SHA_A},
        ),
        expected_revision=ready_rev,
    )
    assert first.accepted and not first.duplicate
    assert first.created_effect_id is not None

    # Duplicate delivery returns prior acceptance without creating a second intent.
    dup = host.handle_event(
        EventEnvelope(
            event_id="merge-req-1",
            source="maintainer",
            event={"type": "MERGE_REQUESTED", "expected_head_sha": SHA_A},
        )
    )
    assert dup.duplicate
    assert len(host.inspect_records()["effects"]) == 1

    # Stale worker referencing the pre-merge revision is rejected by CAS check.
    with pytest.raises(StaleRevisionError):
        host.handle_event(
            EventEnvelope(
                event_id="late-ci-check",
                source="ci",
                event={"type": "CI_RESULT", "sha": SHA_A, "result": "failure"},
            ),
            expected_revision=ready_rev,
        )


def test_crash_after_commit_before_dispatch_recovers_on_restart(
    tmp_path: Path,
) -> None:
    db = tmp_path / "wf.sqlite3"
    adapter = FakeGitHubAdapter()
    host1 = ContributionHost(db, workflow_id="pr-42")
    _advance_to_ready(host1, adapter)

    outcome = host1.handle_event(
        EventEnvelope(
            event_id="merge-1",
            source="maintainer",
            event={"type": "MERGE_REQUESTED", "expected_head_sha": SHA_A},
        )
    )
    assert outcome.created_effect_id is not None
    assert adapter.merge_calls == []

    # Process restarts before dispatch_pending_effects ever ran.
    host2 = ContributionHost(db, workflow_id="pr-42")
    host2.reconcile_ambiguous_effects(adapter)
    host2.dispatch_pending_effects(adapter)

    records = host2.inspect_records()
    assert records["state"] == "merged"
    assert records["status"] == "done"
    assert len(adapter.merge_calls) == 1
    assert adapter.merge_calls[0]["idempotency_key"] == outcome.created_effect_id
    assert records["output"] == {
        "pr_number": 42,
        "head_sha": SHA_A,
        "merge_commit_sha": "merge-42-0001",
        "reviewer": "bob",
    }

    # Re-opening a third host confirms computed final output survives restore.
    host3 = ContributionHost(db, workflow_id="pr-42")
    _, restored_done = host3.load_snapshot()
    assert restored_done.status == "done"
    assert restored_done.output == records["output"]


def test_lost_merge_response_reconciles_without_duplicate_merge_call(
    tmp_path: Path,
) -> None:
    db = tmp_path / "wf.sqlite3"
    adapter = FakeGitHubAdapter()
    host1 = ContributionHost(db, workflow_id="pr-42")
    _advance_to_ready(host1, adapter)
    host1.handle_event(
        EventEnvelope(
            event_id="merge-1",
            source="maintainer",
            event={"type": "MERGE_REQUESTED", "expected_head_sha": SHA_A},
        )
    )

    adapter.drop_next_merge_response = True
    with pytest.raises(TransportTimeoutError):
        host1.dispatch_pending_effects(adapter)
    assert len(adapter.merge_calls) == 1
    assert host1.inspect_records()["effects"][0]["status"] == "ambiguous"

    # Restarted host queries provider state instead of blindly retrying merge_pr.
    host2 = ContributionHost(db, workflow_id="pr-42")
    host2.reconcile_ambiguous_effects(adapter)
    host2.dispatch_pending_effects(adapter)

    records = host2.inspect_records()
    assert records["state"] == "merged"
    assert records["status"] == "done"
    assert len(adapter.merge_calls) == 1
    assert adapter.status_queries == [42]
    assert records["effects"][0]["status"] == "succeeded"


def test_superseded_undispatched_intent_is_suppressed_and_late_result_does_not_advance(
    tmp_path: Path,
) -> None:
    db = tmp_path / "wf.sqlite3"
    adapter = FakeGitHubAdapter()
    host = ContributionHost(db, workflow_id="pr-42")
    _advance_to_ready(host, adapter, sha=SHA_A, prefix="a")

    merge_a = host.handle_event(
        EventEnvelope(
            event_id="merge-a",
            source="maintainer",
            event={"type": "MERGE_REQUESTED", "expected_head_sha": SHA_A},
        )
    )
    assert merge_a.created_effect_id is not None

    # Before dispatch, revision B arrives and supersedes revision A's merge intent.
    adapter.push_revision(42, SHA_B)
    host.handle_event(
        EventEnvelope(
            event_id="push-b",
            source="author",
            event={"type": "REVISION_PUSHED", "pr_number": 42, "sha": SHA_B},
        )
    )
    host.dispatch_pending_effects(adapter)
    assert adapter.merge_calls == []
    assert host.inspect_records()["effects"][0]["status"] == "superseded"

    # Even if a late external MERGE_CONFIRMED for SHA_A arrives later, it is recorded
    # as an effect fact without advancing SHA_B.
    late = host.handle_event(
        EventEnvelope(
            event_id="late-confirm-a",
            source="github_adapter",
            event={
                "type": "MERGE_CONFIRMED",
                "head_sha": SHA_A,
                "merge_commit_sha": "merge-42-stale",
                "effect_id": merge_a.created_effect_id,
            },
        )
    )
    assert late.accepted
    assert late.reason == "late_external_result_recorded"
    records = host.inspect_records()
    assert records["state"] == "validation"
    assert records["context"]["head_sha"] == SHA_B
    assert records["effects"][0]["status"] == "succeeded"


def test_provider_head_mismatch_returns_workflow_to_implementation(
    tmp_path: Path,
) -> None:
    db = tmp_path / "wf.sqlite3"
    adapter = FakeGitHubAdapter()
    host = ContributionHost(db, workflow_id="pr-42")
    _advance_to_ready(host, adapter, sha=SHA_A, prefix="a")

    # External push on GitHub before the host saw REVISION_PUSHED.
    adapter.push_revision(42, SHA_C)
    host.handle_event(
        EventEnvelope(
            event_id="merge-a",
            source="maintainer",
            event={"type": "MERGE_REQUESTED", "expected_head_sha": SHA_A},
        )
    )
    host.dispatch_pending_effects(adapter)

    records = host.inspect_records()
    assert records["state"] == "implementation"
    assert records["effects"][0]["status"] == "failed"
    assert str(records["blocked_reason"]).startswith("merge_failed:")


@pytest.mark.parametrize(
    "column, bad_value, match",
    [
        ("schema_version", 99, "Unsupported checkpoint schema_version"),
        ("machine_id", "wrong-machine", "machine_id"),
        ("chart_sha256", "0" * 64, "chart digest"),
    ],
)
def test_incompatible_checkpoint_envelope_is_rejected_on_restore(
    tmp_path: Path, column: str, bad_value: object, match: str
) -> None:
    db = tmp_path / "wf.sqlite3"
    host = ContributionHost(db, workflow_id="pr-42")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            f"UPDATE workflow_state SET {column} = ? WHERE workflow_id = ?",
            (bad_value, "pr-42"),
        )
        conn.commit()

    with pytest.raises(IncompatibleCheckpointError, match=match):
        host.load_snapshot()


def test_run_demo_end_to_end(tmp_path: Path) -> None:
    records = run_demo(tmp_path / "demo.sqlite3")
    assert records["state"] == "merged"
    assert records["status"] == "done"
    assert records["output"]["pr_number"] == 42
    assert records["output"]["head_sha"] == SHA_B
    assert records["output"]["merge_commit_sha"] == "merge-42-0001"


def test_ambiguous_intent_confirmed_unmerged_requeues_and_succeeds(
    tmp_path: Path,
) -> None:
    db = tmp_path / "wf.sqlite3"
    adapter = FakeGitHubAdapter()
    host1 = ContributionHost(db, workflow_id="pr-42")
    _advance_to_ready(host1, adapter)
    outcome = host1.handle_event(
        EventEnvelope(
            event_id="merge-1",
            source="maintainer",
            event={"type": "MERGE_REQUESTED", "expected_head_sha": SHA_A},
        )
    )
    assert outcome.created_effect_id is not None

    # Simulate a crash right after claiming/dispatching before request hit provider.
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE effect_intents SET status = 'dispatched' WHERE effect_id = ?",
            (outcome.created_effect_id,),
        )
        conn.commit()

    host2 = ContributionHost(db, workflow_id="pr-42")
    host2.reconcile_ambiguous_effects(adapter)
    assert host2.inspect_records()["effects"][0]["status"] == "pending"

    host2.dispatch_pending_effects(adapter)
    records = host2.inspect_records()
    assert records["state"] == "merged"
    assert len(adapter.merge_calls) == 1


@pytest.mark.parametrize(
    "event_type, source, payload",
    [
        ("CI_RESULT", "ci", {"type": "CI_RESULT", "sha": SHA_A, "result": "failure"}),
        (
            "REVIEW_RESULT",
            "reviewer",
            {
                "type": "REVIEW_RESULT",
                "sha": SHA_A,
                "result": "changes_requested",
                "reviewer": "bob",
            },
        ),
    ],
)
def test_negative_current_evidence_revokes_ready_to_merge(
    tmp_path: Path, event_type: str, source: str, payload: dict[str, str]
) -> None:
    _ = event_type
    db = tmp_path / "wf.sqlite3"
    adapter = FakeGitHubAdapter()
    host = ContributionHost(db, workflow_id="pr-42")
    _advance_to_ready(host, adapter)
    assert host.inspect_records()["state"] == "ready_to_merge"

    host.handle_event(
        EventEnvelope(
            event_id="revoke-1",
            source=source,
            event=payload,  # type: ignore[arg-type]
        )
    )
    assert host.inspect_records()["state"] == "implementation"
