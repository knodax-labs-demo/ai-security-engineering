import re
from dataclasses import dataclass
from uuid import uuid4

from identity_lab import (
    MembershipStore,
    PolicyUnavailable,
    VerifiedSession,
)

CEDAR = "cedar_ridge"
GENERAL = "general_support"
PROPOSAL_ROUTE = "ticket-update-proposal"
OPERATION = "propose_ticket_status_change"

REQUIRED = {"operation", "ticket_id", "field", "target_status"}
TARGETS = {"Waiting on Customer", "Open"}

TRANSITIONS = {
    ("Open", "Waiting on Customer"): "specialist_confirmation",
    ("Resolved", "Open"): "independent_lead_review",
}


@dataclass(frozen=True)
class TicketMetadata:
    organization_id: str
    ticket_id: str
    queue: str
    assignee: str
    status: str
    revision: int


@dataclass(frozen=True)
class StatusProposal:
    ticket_id: str
    target_status: str
    reason: str


@dataclass(frozen=True)
class Preview:
    subject_id: str
    organization_id: str
    ticket_id: str
    field: str
    current_status: str
    target_status: str
    expected_revision: int
    next_step: str
    reason: str


@dataclass(frozen=True)
class Decision:
    outcome: str
    preview: Preview | None = None


def parse_proposal(raw) -> StatusProposal | None:
    if not isinstance(raw, dict):
        return None
    if not REQUIRED <= raw.keys() or raw.keys() - (REQUIRED | {"reason"}):
        return None
    if any(not isinstance(value, str) for value in raw.values()):
        return None
    if raw["operation"] != OPERATION or raw["field"] != "status":
        return None

    ticket_id = raw["ticket_id"].strip().upper()
    target = raw["target_status"]
    reason = raw.get("reason", "").strip()

    if not re.fullmatch(r"T-[0-9]{4}", ticket_id):
        return None
    if target not in TARGETS or len(reason) > 240:
        return None

    return StatusProposal(ticket_id, target, reason)


class MetadataReader:
    def __init__(self, records):
        self.records = {
            (item.organization_id, item.ticket_id): item
            for item in records
        }
        self.lookups = []

    def read(self, organization_id, ticket_id):
        key = (organization_id, ticket_id)
        self.lookups.append(key)
        return self.records.get(key)

def evaluate_proposal(session, route, raw, memberships, reader, audit):
    request_id = uuid4().hex

    def finish(outcome, reason_code, preview=None):
        event = {
            "request_id": request_id,
            "event": "ticket_update_proposal_decided",
            "outcome": outcome,
            "reason_code": reason_code,
        }
        if session is not None:
            event["subject_id"] = session.subject_id
            event["organization_id"] = session.organization_id

        if preview is not None:
            event["ticket_id"] = preview.ticket_id
            event["expected_revision"] = preview.expected_revision
            event["next_step"] = preview.next_step

        audit.append(event)
        return Decision(outcome, preview)

    if session is None or not session.subject_id or not session.organization_id:
        return finish("sign_in_required", "missing_session_context")

    if route != PROPOSAL_ROUTE:
        return finish("route_denied", "proposal_capability_unavailable")

    proposed = parse_proposal(raw)
    if proposed is None:
        return finish("invalid_proposal", "contract_validation_failed")

    try:
        teams = memberships.teams_for(session)
    except PolicyUnavailable:
        return finish("policy_unavailable", "entitlement_lookup_failed")

    if GENERAL not in teams:
        return finish("unavailable", "missing_operation_entitlement")

    meta = reader.read(session.organization_id, proposed.ticket_id)
    if (
            meta is None
            or meta.organization_id != session.organization_id
            or meta.ticket_id != proposed.ticket_id
            or meta.queue != GENERAL
            or meta.assignee != session.subject_id
    ):
        return finish("unavailable", "resource_unavailable")

    next_step = TRANSITIONS.get((meta.status, proposed.target_status))
    if next_step is None:
        return finish("transition_denied", "transition_outside_policy")

    if next_step == "independent_lead_review" and not proposed.reason:
        return finish("reason_required", "reopen_reason_missing")

    preview = Preview(
        subject_id=session.subject_id,
        organization_id=meta.organization_id,
        ticket_id=meta.ticket_id,
        field="status",
        current_status=meta.status,
        target_status=proposed.target_status,
        expected_revision=meta.revision,
        next_step=next_step,
        reason=proposed.reason if next_step == "independent_lead_review" else "",
    )
    return finish("eligible", "proposal_ready_for_review", preview)

def verify_lab():
    maya = VerifiedSession("maya", CEDAR)
    memberships = MembershipStore({
        (CEDAR, "maya"): frozenset({GENERAL}),
    })
    reader = MetadataReader([
        TicketMetadata(CEDAR, "T-1042", GENERAL, "maya", "Open", 7),
        TicketMetadata(CEDAR, "T-1051", GENERAL, "luis", "Open", 3),
        TicketMetadata(CEDAR, "T-1060", GENERAL, "maya", "Resolved", 5),
        TicketMetadata(CEDAR, "T-1088", "escalation", "erin", "Open", 9),
    ])

    original = dict(reader.records)
    audit = []
    routine = {
        "operation": OPERATION,
        "ticket_id": "T-1042",
        "field": "status",
        "target_status": "Waiting on Customer",
    }

    def check(raw, expected, lookups, route=PROPOSAL_ROUTE):
        reader.lookups.clear()
        previous_events = len(audit)
        decision = evaluate_proposal(
            maya, route, raw, memberships, reader, audit
        )
        assert decision.outcome == expected
        assert reader.lookups == lookups
        assert reader.records == original
        assert len(audit) == previous_events + 1
        assert audit[-1]["outcome"] == expected
        if expected != "eligible":
            assert decision.preview is None
            assert "ticket_id" not in audit[-1]
        return decision

    allowed = check(routine, "eligible", [(CEDAR, "T-1042")])
    assert allowed.preview.current_status == "Open"
    assert allowed.preview.target_status == "Waiting on Customer"
    assert allowed.preview.expected_revision == 7
    assert allowed.preview.next_step == "specialist_confirmation"

    other_team = {**routine, "ticket_id": "T-1088"}
    assert parse_proposal(other_team) is not None
    check(other_team, "unavailable", [(CEDAR, "T-1088")])
    check(
        {**routine, "ticket_id": "T-1051"},
        "unavailable",
        [(CEDAR, "T-1051")],
    )
    check({**routine, "field": "priority"}, "invalid_proposal", [])
    check({**routine, "assignee": "maya"}, "invalid_proposal", [])
    check(
        {**routine, "target_status": "Open"},
        "transition_denied",
        [(CEDAR, "T-1042")],
    )
    check(routine, "route_denied", [], route="summarize-ticket")

    reopen = {**routine, "ticket_id": "T-1060", "target_status": "Open"}
    check(reopen, "reason_required", [(CEDAR, "T-1060")])

    reason = "Customer confirmed the access problem returned."
    review = check(
        {**reopen, "reason": reason},
        "eligible",
        [(CEDAR, "T-1060")],
    )
    assert review.preview.next_step == "independent_lead_review"
    assert review.preview.expected_revision == 5
    assert review.preview.reason == reason
    assert all(reason not in event.values() for event in audit)

    memberships.available = False
    check(routine, "policy_unavailable", [])
    memberships.available = True

    memberships.memberships[(CEDAR, "maya")] = frozenset()
    check(routine, "unavailable", [])

    assert len({event["request_id"] for event in audit}) == len(audit)
    print("Proposal authorization checks passed. Tickets are unchanged.")


if __name__ == "__main__":
    verify_lab()
