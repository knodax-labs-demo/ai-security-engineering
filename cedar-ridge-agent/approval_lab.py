import hashlib
import json
from dataclasses import asdict, dataclass, replace
from uuid import uuid4

from identity_lab import (
    MembershipStore,
    PolicyUnavailable,
    VerifiedSession,
)
from proposal_lab import (
    CEDAR,
    GENERAL,
    OPERATION,
    PROPOSAL_ROUTE,
    MetadataReader,
    Preview,
    TicketMetadata,
    evaluate_proposal,
)


LEAD = "general_support_lead"
REVIEW_SECONDS = 300
APPROVAL_SECONDS = 120


@dataclass(frozen=True)
class QueueItem:
    proposal_id: str
    preview: Preview
    review_until: int
    fingerprint: str


@dataclass(frozen=True)
class ReviewDecision:
    outcome: str
    reviewer_id: str
    fingerprint: str
    decided_at: int
    valid_until: int | None


def fingerprint(proposal_id, preview, review_until):
    snapshot = {
        "proposal_id": proposal_id,
        "review_until": review_until,
        "action": asdict(preview),
    }
    encoded = json.dumps(
        snapshot, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()

class ApprovalQueue:
    def __init__(self, memberships, reader, now):
        self.memberships = memberships
        self.reader = reader
        self.now = now
        self.items = {}
        self.decisions = {}
        self.audit = []

    def submit(self, requester, raw):
        decision = evaluate_proposal(
            requester, PROPOSAL_ROUTE, raw,
            self.memberships, self.reader, self.audit,
        )
        if decision.outcome != "eligible":
            return decision.outcome, None

        preview = decision.preview
        if preview.next_step != "independent_lead_review":
            return "different_review_path", None

        proposal_id = uuid4().hex
        review_until = self.now() + REVIEW_SECONDS
        item = QueueItem(
            proposal_id,
            preview,
            review_until,
            fingerprint(proposal_id, preview, review_until),
        )
        self.items[proposal_id] = item
        self.audit.append({
            "event": "approval_requested",
            "proposal_id": proposal_id,
        })
        return "pending", item

    def reviewer_status(self, reviewer, item):
        if (
                reviewer is None
                or not reviewer.subject_id
                or reviewer.organization_id != item.preview.organization_id
                or reviewer.subject_id == item.preview.subject_id
        ):
            return "review_unavailable"

        try:
            teams = self.memberships.teams_for(reviewer)
        except PolicyUnavailable:
            return "policy_unavailable"

        if not {GENERAL, LEAD} <= teams:
            return "review_unavailable"
        return "authorized"

    def current_status(self, item):
        preview = item.preview
        requester = VerifiedSession(
            preview.subject_id, preview.organization_id
        )
        raw = {
            "operation": OPERATION,
            "ticket_id": preview.ticket_id,
            "field": preview.field,
            "target_status": preview.target_status,
            "reason": preview.reason,
        }
        current = evaluate_proposal(
            requester, PROPOSAL_ROUTE, raw,
            self.memberships, self.reader, self.audit,
        )
        if current.outcome == "policy_unavailable":
            return "policy_unavailable"
        if current.outcome != "eligible" or current.preview != preview:
            return "stale"
        return "current"

    def review(self, reviewer, proposal_id):
        item = self.items.get(proposal_id)
        if item is None:
            return "review_unavailable", None

        status = self.reviewer_status(reviewer, item)
        if status != "authorized":
            return status, None

        if proposal_id in self.decisions:
            return "already_decided", None
        if self.now() >= item.review_until:
            return "expired", None

        status = self.current_status(item)
        if status != "current":
            return status, None
        return "pending", item

    def decide(self, reviewer, proposal_id, viewed_fingerprint, choice):
        if choice not in ("approve", "reject"):
            return "invalid_decision"

        status, item = self.review(reviewer, proposal_id)
        if status != "pending":
            return status
        if viewed_fingerprint != item.fingerprint:
            return "binding_mismatch"

        decided_at = self.now()
        if decided_at >= item.review_until:
            return "expired"

        outcome = "approved" if choice == "approve" else "rejected"
        valid_until = None
        if outcome == "approved":
            valid_until = min(
                decided_at + APPROVAL_SECONDS, item.review_until
            )

        self.decisions[proposal_id] = ReviewDecision(
            outcome, reviewer.subject_id, item.fingerprint,
            decided_at, valid_until,
        )
        self.audit.append({
            "event": "approval_decided",
            "proposal_id": proposal_id,
            "reviewer_id": reviewer.subject_id,
            "outcome": outcome,
            "decided_at": decided_at,
        })
        return outcome

    def readiness(self, proposal_id, intended_action):
        item = self.items.get(proposal_id)
        if item is None:
            return "unavailable"

        decision = self.decisions.get(proposal_id)
        if decision is None:
            return "expired" if self.now() >= item.review_until else "pending"
        if decision.outcome == "rejected":
            return "rejected"
        if self.now() >= decision.valid_until:
            return "expired"

        intended_fingerprint = fingerprint(
            proposal_id, intended_action, item.review_until
        )
        if intended_fingerprint != decision.fingerprint:
            return "binding_mismatch"

        reviewer = VerifiedSession(
            decision.reviewer_id, item.preview.organization_id
        )
        status = self.reviewer_status(reviewer, item)
        if status != "authorized":
            return status

        status = self.current_status(item)
        if status != "current":
            return status
        if self.now() >= decision.valid_until:
            return "expired"

        return "ready_for_execution_check"

def fixture():
    maya = VerifiedSession("maya", CEDAR)
    rowan = VerifiedSession("rowan", CEDAR)
    luis = VerifiedSession("luis", CEDAR)

    memberships = MembershipStore({
        (CEDAR, "maya"): frozenset({GENERAL, LEAD}),
        (CEDAR, "rowan"): frozenset({GENERAL, LEAD}),
        (CEDAR, "luis"): frozenset({GENERAL}),
    })
    record = TicketMetadata(
        CEDAR, "T-1060", GENERAL, "maya", "Resolved", 5
    )
    reader = MetadataReader([record])
    clock = {"second": 1000}
    queue = ApprovalQueue(memberships, reader, lambda: clock["second"])
    raw = {
        "operation": OPERATION,
        "ticket_id": "T-1060",
        "field": "status",
        "target_status": "Open",
        "reason": "The customer confirmed the access problem returned.",
    }
    return queue, maya, rowan, luis, clock, raw, record


def submit_pending(queue, maya, raw):
    status, item = queue.submit(maya, raw)
    assert status == "pending"
    return item


def verify_lab():
    queue, maya, rowan, luis, clock, raw, record = fixture()
    item = submit_pending(queue, maya, raw)
    assert queue.review(maya, item.proposal_id)[0] == "review_unavailable"
    assert queue.review(luis, item.proposal_id)[0] == "review_unavailable"
    assert queue.review(rowan, item.proposal_id) == ("pending", item)

    assert queue.decide(
        rowan, item.proposal_id, "other-snapshot", "approve"
    ) == "binding_mismatch"
    assert queue.decide(
        rowan, item.proposal_id, item.fingerprint, "approve"
    ) == "approved"
    assert queue.readiness(
        item.proposal_id, item.preview
    ) == "ready_for_execution_check"

    changed = replace(item.preview, field="priority", target_status="High")
    assert queue.readiness(
        item.proposal_id, changed
    ) == "binding_mismatch"
    assert queue.decide(
        rowan, item.proposal_id, item.fingerprint, "reject"
    ) == "already_decided"
    assert queue.reader.records[(CEDAR, "T-1060")] == record
    print("Approval binds to one proposal and does not change the ticket.")

    queue.memberships.memberships[(CEDAR, "rowan")] = frozenset({GENERAL})
    assert queue.readiness(
        item.proposal_id, item.preview
    ) == "review_unavailable"
    print("Reviewer privilege is checked again before use.")

    queue, maya, rowan, luis, clock, raw, record = fixture()
    item = submit_pending(queue, maya, raw)
    assert queue.decide(
        rowan, item.proposal_id, item.fingerprint, "approve"
    ) == "approved"
    newer = replace(record, revision=6)
    queue.reader.records[(CEDAR, "T-1060")] = newer
    assert queue.readiness(item.proposal_id, item.preview) == "stale"
    assert queue.reader.records[(CEDAR, "T-1060")] == newer
    print("An approved proposal becomes stale after a version change.")

    queue, maya, rowan, luis, clock, raw, record = fixture()
    item = submit_pending(queue, maya, raw)
    clock["second"] = item.review_until
    assert queue.decide(
        rowan, item.proposal_id, item.fingerprint, "approve"
    ) == "expired"

    fresh = submit_pending(queue, maya, raw)
    assert fresh.proposal_id != item.proposal_id
    assert queue.decide(
        rowan, fresh.proposal_id, fresh.fingerprint, "reject"
    ) == "rejected"
    assert queue.readiness(fresh.proposal_id, fresh.preview) == "rejected"

    revised = submit_pending(
        queue, maya, {**raw, "reason": "The customer supplied new details."}
    )
    assert revised.proposal_id != fresh.proposal_id
    assert queue.decide(
        rowan, revised.proposal_id, revised.fingerprint, "approve"
    ) == "approved"
    clock["second"] = queue.decisions[revised.proposal_id].valid_until
    assert queue.readiness(revised.proposal_id, revised.preview) == "expired"
    assert queue.reader.records[(CEDAR, "T-1060")] == record
    print("Rejection, resubmission, and both deadlines are enforced.")


if __name__ == "__main__":
    verify_lab()


