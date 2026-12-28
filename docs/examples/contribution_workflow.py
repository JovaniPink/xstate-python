#!/usr/bin/env python3
"""Restartable contribution workflow with a SQLite host and fake GitHub adapter.

Run: python docs/examples/contribution_workflow.py
This offline example uses scripted synthetic inputs and an in-memory fake GitHub
adapter. It makes no network calls and performs no real repository writes.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypedDict, cast

from xstate import (
    HandlerArgs,
    Machine,
    MachineSnapshot,
    assign,
    deserialize_snapshot,
    serialize_snapshot,
)

CHART = Path(__file__).with_name("contribution_workflow.json")
ENVELOPE_SCHEMA_VERSION = 1

type CIOutcome = Literal["success", "failure"]
type ReviewOutcome = Literal["approved", "changes_requested"]


class WorkflowContext(TypedDict):
    pr_number: int
    head_sha: str | None
    ci_sha: str | None
    ci_result: CIOutcome | None
    review_sha: str | None
    review_result: ReviewOutcome | None
    reviewer: str | None
    merge_head_sha: str | None
    merge_commit_sha: str | None
    blocked_reason: str | None


class RevisionPushedEvent(TypedDict):
    type: Literal["REVISION_PUSHED"]
    pr_number: int
    sha: str


class CIResultEvent(TypedDict):
    type: Literal["CI_RESULT"]
    sha: str
    result: CIOutcome


class ReviewResultEvent(TypedDict):
    type: Literal["REVIEW_RESULT"]
    sha: str
    result: ReviewOutcome
    reviewer: str


class MergeRequestedEvent(TypedDict):
    type: Literal["MERGE_REQUESTED"]
    expected_head_sha: str


class MergeConfirmedEvent(TypedDict):
    type: Literal["MERGE_CONFIRMED"]
    head_sha: str
    merge_commit_sha: str
    effect_id: str


class MergeFailedEvent(TypedDict):
    type: Literal["MERGE_FAILED"]
    head_sha: str
    reason: str
    effect_id: str


type WorkflowEvent = (
    RevisionPushedEvent
    | CIResultEvent
    | ReviewResultEvent
    | MergeRequestedEvent
    | MergeConfirmedEvent
    | MergeFailedEvent
)


class MergedOutput(TypedDict):
    pr_number: int
    head_sha: str | None
    merge_commit_sha: str | None
    reviewer: str | None


type WorkflowArgs = HandlerArgs[WorkflowContext, WorkflowEvent, MergedOutput]
type WorkflowSnapshot = MachineSnapshot[WorkflowContext, WorkflowEvent, MergedOutput]


class StaleRevisionError(RuntimeError):
    """Raised when a writer attempts to commit against a stale workflow revision."""


class IncompatibleCheckpointError(ValueError):
    """Raised when a stored checkpoint envelope does not match this chart."""


class TransportTimeoutError(TimeoutError):
    """Raised when a provider response is lost after a tool request was sent."""


class HeadShaMismatchError(ValueError):
    """Raised by the fake provider when expected_head_sha does not match HEAD."""


# ---------------------------------------------------------------------------
# Pure statechart bindings for contribution_workflow.json
# ---------------------------------------------------------------------------


def _event_payload(args: WorkflowArgs) -> Mapping[str, Any]:
    data = args.event.data if args.event is not None else None
    return cast(Mapping[str, Any], data) if isinstance(data, dict) else {}


def is_new_revision(args: WorkflowArgs) -> bool:
    data = _event_payload(args)
    sha = data.get("sha")
    return isinstance(sha, str) and bool(sha) and sha != args.context["head_sha"]


def _matches_current_head(args: WorkflowArgs, key: str = "sha") -> bool:
    head = args.context["head_sha"]
    return bool(head) and _event_payload(args).get(key) == head


def is_current_ci_pass(args: WorkflowArgs) -> bool:
    return (
        _matches_current_head(args) and _event_payload(args).get("result") == "success"
    )


def is_current_ci_fail(args: WorkflowArgs) -> bool:
    return (
        _matches_current_head(args) and _event_payload(args).get("result") == "failure"
    )


def is_current_review(args: WorkflowArgs) -> bool:
    return _matches_current_head(args) and _event_payload(args).get("result") in (
        "approved",
        "changes_requested",
    )


def is_current_review_approved(args: WorkflowArgs) -> bool:
    return (
        _matches_current_head(args) and _event_payload(args).get("result") == "approved"
    )


def is_current_review_changes_requested(args: WorkflowArgs) -> bool:
    return (
        _matches_current_head(args)
        and _event_payload(args).get("result") == "changes_requested"
    )


def has_current_evidence(args: WorkflowArgs) -> bool:
    ctx = args.context
    head = ctx["head_sha"]
    return bool(
        head
        and ctx["ci_sha"] == head
        and ctx["ci_result"] == "success"
        and ctx["review_sha"] == head
        and ctx["review_result"] == "approved"
    )


def can_request_merge(args: WorkflowArgs) -> bool:
    return has_current_evidence(args) and _matches_current_head(
        args, key="expected_head_sha"
    )


def is_current_merge_confirmed(args: WorkflowArgs) -> bool:
    data = _event_payload(args)
    head = args.context["head_sha"]
    merge_commit = data.get("merge_commit_sha")
    return (
        bool(head)
        and data.get("head_sha") == head
        and args.context["merge_head_sha"] == head
        and isinstance(merge_commit, str)
        and bool(merge_commit)
    )


def is_current_merge_failure(args: WorkflowArgs) -> bool:
    return _matches_current_head(args, key="head_sha")


def record_revision(args: WorkflowArgs) -> dict[str, Any]:
    data = _event_payload(args)
    pr_number = data.get("pr_number", args.context["pr_number"])
    return {
        "pr_number": pr_number,
        "head_sha": data["sha"],
        "ci_sha": None,
        "ci_result": None,
        "review_sha": None,
        "review_result": None,
        "reviewer": None,
        "merge_head_sha": None,
        "merge_commit_sha": None,
        "blocked_reason": "awaiting_ci",
    }


def record_ci(args: WorkflowArgs) -> dict[str, Any]:
    data = _event_payload(args)
    result = data["result"]
    if result == "failure":
        blocked = "ci_failed"
    elif (
        args.context["review_sha"] == data["sha"]
        and args.context["review_result"] == "approved"
    ):
        blocked = None
    else:
        blocked = "awaiting_review"
    return {
        "ci_sha": data["sha"],
        "ci_result": result,
        "merge_head_sha": None
        if result == "failure"
        else args.context["merge_head_sha"],
        "blocked_reason": blocked,
    }


def record_review(args: WorkflowArgs) -> dict[str, Any]:
    data = _event_payload(args)
    result = data["result"]
    if result == "changes_requested":
        blocked: str | None = "changes_requested"
    elif (
        args.context["ci_sha"] == data["sha"] and args.context["ci_result"] == "success"
    ):
        blocked = None
    else:
        blocked = "awaiting_ci"
    return {
        "review_sha": data["sha"],
        "review_result": result,
        "reviewer": data.get("reviewer"),
        "merge_head_sha": (
            None if result == "changes_requested" else args.context["merge_head_sha"]
        ),
        "blocked_reason": blocked,
    }


def mark_ready_to_merge(args: WorkflowArgs) -> dict[str, Any]:
    _ = args
    return {"blocked_reason": None}


def begin_merge(args: WorkflowArgs) -> dict[str, Any]:
    return {
        "merge_head_sha": args.context["head_sha"],
        "blocked_reason": "merge_in_flight",
    }


def record_merge_confirmed(args: WorkflowArgs) -> dict[str, Any]:
    data = _event_payload(args)
    return {
        "merge_commit_sha": data["merge_commit_sha"],
        "blocked_reason": None,
    }


def record_merge_failure(args: WorkflowArgs) -> dict[str, Any]:
    data = _event_payload(args)
    reason = data.get("reason")
    return {
        "merge_head_sha": None,
        "blocked_reason": f"merge_failed:{reason or 'unknown'}",
    }


def build_merged_output(args: WorkflowArgs) -> MergedOutput:
    return {
        "pr_number": args.context["pr_number"],
        "head_sha": args.context["head_sha"],
        "merge_commit_sha": args.context["merge_commit_sha"],
        "reviewer": args.context["reviewer"],
    }


def load_chart_definition() -> tuple[dict[str, Any], str]:
    raw = CHART.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    return cast(dict[str, Any], json.loads(raw.decode("utf-8"))), digest


def build_machine() -> tuple[
    Machine[WorkflowContext, WorkflowEvent, MergedOutput], str
]:
    """Load the shared JSON chart and bind named Python guards, actions, and output."""
    config, chart_sha256 = load_chart_definition()
    config["states"]["merged"]["output"] = build_merged_output
    machine: Machine[WorkflowContext, WorkflowEvent, MergedOutput] = Machine(
        config,
        actions={
            "recordRevision": assign(record_revision),
            "recordCI": assign(record_ci),
            "recordReview": assign(record_review),
            "markReadyToMerge": assign(mark_ready_to_merge),
            "beginMerge": assign(begin_merge),
            "recordMergeConfirmed": assign(record_merge_confirmed),
            "recordMergeFailure": assign(record_merge_failure),
        },
        guards={
            "isNewRevision": is_new_revision,
            "isCurrentCIPass": is_current_ci_pass,
            "isCurrentCIFail": is_current_ci_fail,
            "isCurrentReview": is_current_review,
            "isCurrentReviewApproved": is_current_review_approved,
            "isCurrentReviewChangesRequested": is_current_review_changes_requested,
            "hasCurrentEvidence": has_current_evidence,
            "canRequestMerge": can_request_merge,
            "isCurrentMergeConfirmed": is_current_merge_confirmed,
            "isCurrentMergeFailure": is_current_merge_failure,
        },
        strict=True,
    )
    return machine, chart_sha256


# ---------------------------------------------------------------------------
# Fake GitHub adapter (offline synthetic provider with fault injection)
# ---------------------------------------------------------------------------


@dataclass
class SyntheticPRState:
    pr_number: int
    head_sha: str
    author: str
    merged: bool = False
    merged_head_sha: str | None = None
    merge_commit_sha: str | None = None


@dataclass(frozen=True)
class MergeReceipt:
    pr_number: int
    head_sha: str
    merge_commit_sha: str


@dataclass
class FakeGitHubAdapter:
    """Offline synthetic GitHub provider with expected-head checks and faults."""

    prs: dict[int, SyntheticPRState] = field(default_factory=dict)
    merge_calls: list[dict[str, Any]] = field(default_factory=list)
    status_queries: list[int] = field(default_factory=list)
    drop_next_merge_response: bool = False
    _merge_counter: int = 0

    def create_pr(
        self, pr_number: int, head_sha: str, *, author: str = "alice"
    ) -> None:
        self.prs[pr_number] = SyntheticPRState(
            pr_number=pr_number, head_sha=head_sha, author=author
        )

    def push_revision(self, pr_number: int, new_head_sha: str) -> None:
        pr = self.prs[pr_number]
        if pr.merged:
            raise ValueError(f"PR #{pr_number} is already merged.")
        pr.head_sha = new_head_sha

    def get_pr_state(self, pr_number: int) -> SyntheticPRState:
        self.status_queries.append(pr_number)
        pr = self.prs[pr_number]
        return SyntheticPRState(
            pr_number=pr.pr_number,
            head_sha=pr.head_sha,
            author=pr.author,
            merged=pr.merged,
            merged_head_sha=pr.merged_head_sha,
            merge_commit_sha=pr.merge_commit_sha,
        )

    def merge_pr(
        self,
        *,
        pr_number: int,
        expected_head_sha: str,
        idempotency_key: str,
    ) -> MergeReceipt:
        self.merge_calls.append(
            {
                "pr_number": pr_number,
                "expected_head_sha": expected_head_sha,
                "idempotency_key": idempotency_key,
            }
        )
        pr = self.prs[pr_number]
        if pr.merged:
            if pr.merged_head_sha == expected_head_sha and pr.merge_commit_sha:
                return MergeReceipt(
                    pr_number=pr_number,
                    head_sha=expected_head_sha,
                    merge_commit_sha=pr.merge_commit_sha,
                )
            raise HeadShaMismatchError(
                f"PR #{pr_number} already merged at {pr.merged_head_sha!r}, "
                f"not {expected_head_sha!r}."
            )
        if pr.head_sha != expected_head_sha:
            raise HeadShaMismatchError(
                f"PR #{pr_number} head is {pr.head_sha!r}, "
                f"expected {expected_head_sha!r}."
            )
        self._merge_counter += 1
        pr.merged = True
        pr.merged_head_sha = expected_head_sha
        pr.merge_commit_sha = f"merge-{pr_number}-{self._merge_counter:04d}"
        if self.drop_next_merge_response:
            self.drop_next_merge_response = False
            raise TransportTimeoutError(
                f"Simulated lost response after merging PR #{pr_number} "
                f"at {expected_head_sha[:7]}."
            )
        return MergeReceipt(
            pr_number=pr_number,
            head_sha=expected_head_sha,
            merge_commit_sha=pr.merge_commit_sha,
        )


# ---------------------------------------------------------------------------
# Durable SQLite host: authority, atomic inbox/snapshot/outbox, reconciliation
# ---------------------------------------------------------------------------

ALLOWED_SOURCES: Mapping[str, frozenset[str]] = {
    "REVISION_PUSHED": frozenset({"author", "github_adapter"}),
    "CI_RESULT": frozenset({"ci", "github_adapter"}),
    "REVIEW_RESULT": frozenset({"reviewer", "github_adapter"}),
    "MERGE_REQUESTED": frozenset({"maintainer"}),
    "MERGE_CONFIRMED": frozenset({"github_adapter"}),
    "MERGE_FAILED": frozenset({"github_adapter"}),
}


@dataclass(frozen=True)
class EventEnvelope:
    event_id: str
    source: str
    event: WorkflowEvent


@dataclass(frozen=True)
class DeliveryOutcome:
    event_id: str
    accepted: bool
    duplicate: bool
    revision: int
    state_value: Any
    reason: str
    created_effect_id: str | None = None


def make_effect_id(
    workflow_id: str, kind: str, head_sha: str, workflow_revision: int
) -> str:
    material = f"{workflow_id}:{kind}:{head_sha}:{workflow_revision}".encode()
    return f"eff-{hashlib.sha256(material).hexdigest()[:16]}"


class ContributionHost:
    """Durable host owning event provenance, SQLite checkpoints, and effect intents."""

    def __init__(
        self,
        db_path: Path | str,
        workflow_id: str,
        *,
        pr_author: str = "alice",
    ) -> None:
        self.db_path = Path(db_path)
        self.workflow_id = workflow_id
        self.pr_author = pr_author
        self.machine, self.chart_sha256 = build_machine()
        self._init_schema()
        self._ensure_initialized()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS workflow_state (
                    workflow_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    schema_version INTEGER NOT NULL,
                    machine_id TEXT NOT NULL,
                    chart_sha256 TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbox_events (
                    workflow_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    accepted INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    recorded_revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (workflow_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS effect_intents (
                    effect_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    head_sha TEXT NOT NULL,
                    workflow_revision INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    result_json TEXT
                );
                CREATE TABLE IF NOT EXISTS transition_log (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    event_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    from_value TEXT NOT NULL,
                    to_value TEXT NOT NULL,
                    note TEXT NOT NULL
                );
                """
            )

    def _ensure_initialized(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT revision FROM workflow_state WHERE workflow_id = ?",
                    (self.workflow_id,),
                ).fetchone()
                if row is None:
                    initial_payload = json.dumps(
                        serialize_snapshot(self.machine.initial_state), sort_keys=True
                    )
                    conn.execute(
                        """
                        INSERT INTO workflow_state (
                            workflow_id, revision, schema_version,
                            machine_id, chart_sha256, snapshot_json
                        ) VALUES (?, 0, ?, ?, ?, ?)
                        """,
                        (
                            self.workflow_id,
                            ENVELOPE_SCHEMA_VERSION,
                            self.machine.id,
                            self.chart_sha256,
                            initial_payload,
                        ),
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _load_locked(self, conn: sqlite3.Connection) -> tuple[int, WorkflowSnapshot]:
        row = conn.execute(
            """
            SELECT revision, schema_version, machine_id, chart_sha256, snapshot_json
            FROM workflow_state
            WHERE workflow_id = ?
            """,
            (self.workflow_id,),
        ).fetchone()
        if row is None:
            raise IncompatibleCheckpointError(
                f"No checkpoint found for workflow {self.workflow_id!r}."
            )
        if row["schema_version"] != ENVELOPE_SCHEMA_VERSION:
            raise IncompatibleCheckpointError(
                f"Unsupported checkpoint schema_version {row['schema_version']!r}; "
                f"expected {ENVELOPE_SCHEMA_VERSION}."
            )
        if row["machine_id"] != self.machine.id:
            raise IncompatibleCheckpointError(
                f"Checkpoint machine_id {row['machine_id']!r} does not match "
                f"{self.machine.id!r}."
            )
        if row["chart_sha256"] != self.chart_sha256:
            raise IncompatibleCheckpointError(
                "Checkpoint chart digest does not match contribution_workflow.json."
            )
        snapshot = deserialize_snapshot(self.machine, json.loads(row["snapshot_json"]))
        return int(row["revision"]), snapshot

    def load_snapshot(self) -> tuple[int, WorkflowSnapshot]:
        with self._connect() as conn:
            return self._load_locked(conn)

    def _check_authority(self, envelope: EventEnvelope) -> str | None:
        event_type = envelope.event["type"]
        allowed = ALLOWED_SOURCES.get(event_type)
        if allowed is None or envelope.source not in allowed:
            return f"unauthorized_source:{envelope.source}"
        if event_type == "REVIEW_RESULT":
            review_event = cast(ReviewResultEvent, envelope.event)
            if (
                review_event["result"] == "approved"
                and review_event["reviewer"] == self.pr_author
            ):
                return "self_approval_forbidden"
        return None

    def handle_event(
        self,
        envelope: EventEnvelope,
        *,
        expected_revision: int | None = None,
        before_commit_hook: Callable[[], None] | None = None,
    ) -> DeliveryOutcome:
        """Validate provenance and atomically commit inbox, snapshot, and outbox."""
        event_type = envelope.event["type"]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """
                    SELECT accepted, reason, recorded_revision
                    FROM inbox_events
                    WHERE workflow_id = ? AND event_id = ?
                    """,
                    (self.workflow_id, envelope.event_id),
                ).fetchone()
                current_revision, current_snapshot = self._load_locked(conn)
                if existing is not None:
                    conn.execute("COMMIT")
                    return DeliveryOutcome(
                        event_id=envelope.event_id,
                        accepted=bool(existing["accepted"]),
                        duplicate=True,
                        revision=int(existing["recorded_revision"]),
                        state_value=current_snapshot.value,
                        reason=f"duplicate:{existing['reason']}",
                    )

                if (
                    expected_revision is not None
                    and current_revision != expected_revision
                ):
                    raise StaleRevisionError(
                        f"Expected revision {expected_revision}, "
                        f"but store is at {current_revision}."
                    )

                rejection = self._check_authority(envelope)
                if rejection is not None:
                    conn.execute(
                        """
                        INSERT INTO inbox_events (
                            workflow_id, event_id, event_type, source,
                            accepted, reason, recorded_revision, payload_json
                        ) VALUES (?, ?, ?, ?, 0, ?, ?, ?)
                        """,
                        (
                            self.workflow_id,
                            envelope.event_id,
                            event_type,
                            envelope.source,
                            rejection,
                            current_revision,
                            json.dumps(envelope.event, sort_keys=True),
                        ),
                    )
                    if before_commit_hook is not None:
                        before_commit_hook()
                    conn.execute("COMMIT")
                    return DeliveryOutcome(
                        event_id=envelope.event_id,
                        accepted=False,
                        duplicate=False,
                        revision=current_revision,
                        state_value=current_snapshot.value,
                        reason=rejection,
                    )

                next_snapshot = self.machine.transition(
                    current_snapshot, envelope.event
                )
                prev_serialized = serialize_snapshot(current_snapshot)
                next_serialized = serialize_snapshot(next_snapshot)
                changed = next_serialized != prev_serialized
                next_revision = current_revision + 1 if changed else current_revision
                created_effect_id: str | None = None
                note = "transitioned" if changed else "ignored_by_chart"

                # Record late or current external merge results as durable facts.
                if event_type in ("MERGE_CONFIRMED", "MERGE_FAILED"):
                    merge_event = cast(
                        MergeConfirmedEvent | MergeFailedEvent, envelope.event
                    )
                    effect_id = merge_event["effect_id"]
                    effect_status = (
                        "succeeded" if event_type == "MERGE_CONFIRMED" else "failed"
                    )
                    if not changed:
                        note = "late_external_result_recorded"
                    conn.execute(
                        """
                        UPDATE effect_intents
                        SET status = ?, result_json = ?
                        WHERE effect_id = ? AND workflow_id = ?
                        """,
                        (
                            effect_status,
                            json.dumps(envelope.event, sort_keys=True),
                            effect_id,
                            self.workflow_id,
                        ),
                    )

                # Suppress pending undispatched merge intents when revision or
                # merge eligibility is invalidated.
                head_changed = (
                    next_snapshot.context["head_sha"]
                    != current_snapshot.context["head_sha"]
                )
                left_merging_unmerged = (
                    current_snapshot.value == "merging"
                    and next_snapshot.value not in ("merging", "merged")
                )
                if head_changed or left_merging_unmerged:
                    conn.execute(
                        """
                        UPDATE effect_intents
                        SET status = 'superseded',
                            result_json = ?
                        WHERE workflow_id = ? AND status = 'pending'
                        """,
                        (
                            json.dumps(
                                {
                                    "superseded_by_event": envelope.event_id,
                                    "new_head_sha": next_snapshot.context["head_sha"],
                                },
                                sort_keys=True,
                            ),
                            self.workflow_id,
                        ),
                    )

                # Persist typed merge effect intent atomically with the transition.
                if (
                    current_snapshot.value != "merging"
                    and next_snapshot.value == "merging"
                ):
                    head_sha = next_snapshot.context["head_sha"]
                    assert head_sha is not None
                    created_effect_id = make_effect_id(
                        self.workflow_id, "merge_pr", head_sha, next_revision
                    )
                    conn.execute(
                        """
                        INSERT INTO effect_intents (
                            effect_id, workflow_id, kind, head_sha,
                            workflow_revision, status, payload_json, result_json
                        ) VALUES (?, ?, 'merge_pr', ?, ?, 'pending', ?, NULL)
                        """,
                        (
                            created_effect_id,
                            self.workflow_id,
                            head_sha,
                            next_revision,
                            json.dumps(
                                {
                                    "pr_number": next_snapshot.context["pr_number"],
                                    "expected_head_sha": head_sha,
                                },
                                sort_keys=True,
                            ),
                        ),
                    )

                if changed:
                    updated = conn.execute(
                        """
                        UPDATE workflow_state
                        SET revision = ?, snapshot_json = ?
                        WHERE workflow_id = ? AND revision = ?
                        """,
                        (
                            next_revision,
                            json.dumps(next_serialized, sort_keys=True),
                            self.workflow_id,
                            current_revision,
                        ),
                    )
                    if updated.rowcount != 1:
                        raise StaleRevisionError("Concurrent revision conflict.")

                conn.execute(
                    """
                    INSERT INTO inbox_events (
                        workflow_id, event_id, event_type, source,
                        accepted, reason, recorded_revision, payload_json
                    ) VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        self.workflow_id,
                        envelope.event_id,
                        event_type,
                        envelope.source,
                        note,
                        next_revision,
                        json.dumps(envelope.event, sort_keys=True),
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO transition_log (
                        workflow_id, revision, event_id, event_type,
                        from_value, to_value, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.workflow_id,
                        next_revision,
                        envelope.event_id,
                        event_type,
                        json.dumps(current_snapshot.value),
                        json.dumps(next_snapshot.value),
                        note,
                    ),
                )

                if before_commit_hook is not None:
                    before_commit_hook()
                conn.execute("COMMIT")
                return DeliveryOutcome(
                    event_id=envelope.event_id,
                    accepted=True,
                    duplicate=False,
                    revision=next_revision,
                    state_value=next_snapshot.value,
                    reason=note,
                    created_effect_id=created_effect_id,
                )
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def reconcile_ambiguous_effects(
        self, adapter: FakeGitHubAdapter
    ) -> list[DeliveryOutcome]:
        """Reconcile dispatched/ambiguous merge intents with provider state."""
        outcomes: list[DeliveryOutcome] = []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT effect_id, head_sha, payload_json, status
                FROM effect_intents
                WHERE workflow_id = ? AND status IN ('dispatched', 'ambiguous')
                ORDER BY workflow_revision ASC
                """,
                (self.workflow_id,),
            ).fetchall()

        for row in rows:
            effect_id = str(row["effect_id"])
            expected_head_sha = str(row["head_sha"])
            payload = json.loads(row["payload_json"])
            pr_number = int(payload["pr_number"])
            pr_state = adapter.get_pr_state(pr_number)

            if (
                pr_state.merged
                and pr_state.merged_head_sha == expected_head_sha
                and pr_state.merge_commit_sha is not None
            ):
                outcomes.append(
                    self.handle_event(
                        EventEnvelope(
                            event_id=f"reconcile:{effect_id}:confirmed",
                            source="github_adapter",
                            event={
                                "type": "MERGE_CONFIRMED",
                                "head_sha": expected_head_sha,
                                "merge_commit_sha": pr_state.merge_commit_sha,
                                "effect_id": effect_id,
                            },
                        )
                    )
                )
            elif pr_state.merged or pr_state.head_sha != expected_head_sha:
                outcomes.append(
                    self.handle_event(
                        EventEnvelope(
                            event_id=f"reconcile:{effect_id}:stale",
                            source="github_adapter",
                            event={
                                "type": "MERGE_FAILED",
                                "head_sha": expected_head_sha,
                                "reason": "provider_head_mismatch",
                                "effect_id": effect_id,
                            },
                        )
                    )
                )
            else:
                # Confirmed unmerged on provider; return to pending if still eligible.
                with self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        _, snapshot = self._load_locked(conn)
                        still_eligible = (
                            snapshot.value == "merging"
                            and snapshot.context["head_sha"] == expected_head_sha
                            and snapshot.context["merge_head_sha"] == expected_head_sha
                        )
                        next_status = "pending" if still_eligible else "superseded"
                        conn.execute(
                            """
                            UPDATE effect_intents
                            SET status = ?
                            WHERE effect_id = ? AND workflow_id = ?
                            """,
                            (next_status, effect_id, self.workflow_id),
                        )
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise
        return outcomes

    def dispatch_pending_effects(
        self, adapter: FakeGitHubAdapter
    ) -> list[DeliveryOutcome]:
        """Claim eligible pending intents, call the adapter, and record tool results."""
        outcomes: list[DeliveryOutcome] = []
        while True:
            claimed: dict[str, Any] | None = None
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        """
                        SELECT effect_id, head_sha, workflow_revision, payload_json
                        FROM effect_intents
                        WHERE workflow_id = ? AND status = 'pending'
                        ORDER BY workflow_revision ASC
                        LIMIT 1
                        """,
                        (self.workflow_id,),
                    ).fetchone()
                    if row is None:
                        conn.execute("COMMIT")
                        break
                    _, snapshot = self._load_locked(conn)
                    effect_id = str(row["effect_id"])
                    expected_head_sha = str(row["head_sha"])
                    still_eligible = (
                        snapshot.value == "merging"
                        and snapshot.context["head_sha"] == expected_head_sha
                        and snapshot.context["merge_head_sha"] == expected_head_sha
                    )
                    if not still_eligible:
                        conn.execute(
                            """
                            UPDATE effect_intents
                            SET status = 'superseded',
                                result_json = ?
                            WHERE effect_id = ? AND workflow_id = ?
                            """,
                            (
                                json.dumps({"reason": "ineligible_before_dispatch"}),
                                effect_id,
                                self.workflow_id,
                            ),
                        )
                        conn.execute("COMMIT")
                        continue

                    conn.execute(
                        """
                        UPDATE effect_intents
                        SET status = 'dispatched'
                        WHERE effect_id = ? AND workflow_id = ? AND status = 'pending'
                        """,
                        (effect_id, self.workflow_id),
                    )
                    claimed = {
                        "effect_id": effect_id,
                        "expected_head_sha": expected_head_sha,
                        "payload": json.loads(row["payload_json"]),
                    }
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

            assert claimed is not None
            effect_id = claimed["effect_id"]
            expected_head_sha = claimed["expected_head_sha"]
            pr_number = int(claimed["payload"]["pr_number"])
            try:
                receipt = adapter.merge_pr(
                    pr_number=pr_number,
                    expected_head_sha=expected_head_sha,
                    idempotency_key=effect_id,
                )
            except TransportTimeoutError as exc:
                with self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        UPDATE effect_intents
                        SET status = 'ambiguous', result_json = ?
                        WHERE effect_id = ? AND workflow_id = ?
                        """,
                        (
                            json.dumps({"error": str(exc)}, sort_keys=True),
                            effect_id,
                            self.workflow_id,
                        ),
                    )
                    conn.execute("COMMIT")
                raise
            except HeadShaMismatchError as exc:
                outcomes.append(
                    self.handle_event(
                        EventEnvelope(
                            event_id=f"effect:{effect_id}:failed",
                            source="github_adapter",
                            event={
                                "type": "MERGE_FAILED",
                                "head_sha": expected_head_sha,
                                "reason": str(exc),
                                "effect_id": effect_id,
                            },
                        )
                    )
                )
                continue

            outcomes.append(
                self.handle_event(
                    EventEnvelope(
                        event_id=f"effect:{effect_id}:confirmed",
                        source="github_adapter",
                        event={
                            "type": "MERGE_CONFIRMED",
                            "head_sha": receipt.head_sha,
                            "merge_commit_sha": receipt.merge_commit_sha,
                            "effect_id": effect_id,
                        },
                    )
                )
            )
        return outcomes

    def inspect_records(self) -> dict[str, Any]:
        """Return checkpoint state, inbox, transitions, and effect records."""
        with self._connect() as conn:
            revision, snapshot = self._load_locked(conn)
            inbox = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT
                        event_id, event_type, source,
                        accepted, reason, recorded_revision
                    FROM inbox_events
                    WHERE workflow_id = ?
                    ORDER BY rowid ASC
                    """,
                    (self.workflow_id,),
                ).fetchall()
            ]
            transitions = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT
                        seq, revision, event_id, event_type,
                        from_value, to_value, note
                    FROM transition_log
                    WHERE workflow_id = ?
                    ORDER BY seq ASC
                    """,
                    (self.workflow_id,),
                ).fetchall()
            ]
            effects = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT
                        effect_id, kind, head_sha, workflow_revision,
                        status, payload_json, result_json
                    FROM effect_intents
                    WHERE workflow_id = ?
                    ORDER BY workflow_revision ASC
                    """,
                    (self.workflow_id,),
                ).fetchall()
            ]
        return {
            "workflow_id": self.workflow_id,
            "revision": revision,
            "state": snapshot.value,
            "status": snapshot.status,
            "blocked_reason": snapshot.context["blocked_reason"],
            "context": dict(snapshot.context),
            "output": snapshot.output,
            "inbox_events": inbox,
            "transitions": transitions,
            "effects": effects,
        }


def run_demo(db_path: Path) -> dict[str, Any]:
    """Run scripted demo covering provenance, restart, and lost merge reply."""
    sha_a = "a" * 40
    sha_b = "b" * 40
    adapter = FakeGitHubAdapter()
    adapter.create_pr(42, sha_a, author="alice")

    host = ContributionHost(db_path, workflow_id="pr-42", pr_author="alice")

    # 1. Revision A: push -> CI pass -> self-approval rejected -> approval.
    host.handle_event(
        EventEnvelope(
            event_id="evt-1",
            source="author",
            event={"type": "REVISION_PUSHED", "pr_number": 42, "sha": sha_a},
        )
    )
    host.handle_event(
        EventEnvelope(
            event_id="evt-2",
            source="ci",
            event={"type": "CI_RESULT", "sha": sha_a, "result": "success"},
        )
    )
    rejected = host.handle_event(
        EventEnvelope(
            event_id="evt-3",
            source="reviewer",
            event={
                "type": "REVIEW_RESULT",
                "sha": sha_a,
                "result": "approved",
                "reviewer": "alice",
            },
        )
    )
    assert not rejected.accepted and rejected.reason == "self_approval_forbidden"

    host.handle_event(
        EventEnvelope(
            event_id="evt-4",
            source="reviewer",
            event={
                "type": "REVIEW_RESULT",
                "sha": sha_a,
                "result": "approved",
                "reviewer": "bob",
            },
        )
    )
    rev, snap = host.load_snapshot()
    blocked = snap.context["blocked_reason"]
    print(f"revision A: state={snap.value} rev={rev} blocked={blocked}")

    # 2. Revision B invalidates A; stale A ignored; duplicate B deduplicated.
    adapter.push_revision(42, sha_b)
    host.handle_event(
        EventEnvelope(
            event_id="evt-5",
            source="author",
            event={"type": "REVISION_PUSHED", "pr_number": 42, "sha": sha_b},
        )
    )
    host.handle_event(
        EventEnvelope(
            event_id="evt-6",
            source="ci",
            event={"type": "CI_RESULT", "sha": sha_a, "result": "success"},
        )
    )
    host.handle_event(
        EventEnvelope(
            event_id="evt-7",
            source="ci",
            event={"type": "CI_RESULT", "sha": sha_b, "result": "success"},
        )
    )
    dup = host.handle_event(
        EventEnvelope(
            event_id="evt-7",
            source="ci",
            event={"type": "CI_RESULT", "sha": sha_b, "result": "success"},
        )
    )
    assert dup.duplicate
    host.handle_event(
        EventEnvelope(
            event_id="evt-8",
            source="reviewer",
            event={
                "type": "REVIEW_RESULT",
                "sha": sha_b,
                "result": "approved",
                "reviewer": "bob",
            },
        )
    )
    rev, snap = host.load_snapshot()
    print(f"revision B ready: state={snap.value} rev={rev}")

    # 3. Merge requested -> atomic outbox intent -> lost reply -> restart.
    host.handle_event(
        EventEnvelope(
            event_id="evt-9",
            source="maintainer",
            event={"type": "MERGE_REQUESTED", "expected_head_sha": sha_b},
        )
    )
    adapter.drop_next_merge_response = True
    try:
        host.dispatch_pending_effects(adapter)
    except TransportTimeoutError:
        print("merge dispatch: response lost (intent marked ambiguous)")

    # 4. Restart a fresh host from SQLite, reconcile with provider, no dup.
    restarted = ContributionHost(db_path, workflow_id="pr-42", pr_author="alice")
    restarted.reconcile_ambiguous_effects(adapter)
    restarted.dispatch_pending_effects(adapter)

    records = restarted.inspect_records()
    assert records["state"] == "merged"
    assert records["status"] == "done"
    assert len(adapter.merge_calls) == 1
    print(
        f"after restart & reconcile: state={records['state']} "
        f"merge_calls={len(adapter.merge_calls)} output={records['output']}"
    )
    return records


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="xstate-contrib-demo-") as tmp:
        run_demo(Path(tmp) / "workflow.sqlite3")


if __name__ == "__main__":
    main()
