from dataclasses import dataclass, replace

from agent import (
    InvalidInput,
    ModelContext,
    PublicMessage,
    SUMMARIZE_TICKET,
    TicketView,
    deterministic_adapter,
    validate_input,
)


@dataclass(frozen=True)
class VerifiedSession:
    subject_id: str
    organization_id: str


@dataclass(frozen=True)
class SummaryRequest:
    operation: str
    ticket_id: str
    note: str = ""


@dataclass(frozen=True)
class TicketMeta:
    organization_id: str
    ticket_id: str
    team: str
    assignee: str
    revision: int


@dataclass(frozen=True)
class Message:
    visibility: str
    author: str
    text: str


@dataclass(frozen=True)
class TicketRecord:
    meta: TicketMeta
    messages: tuple[Message, ...]


@dataclass(frozen=True)
class Result:
    outcome: str
    text: str


class PolicyUnavailable(Exception):
    pass


class TicketChanged(Exception):
    pass


class MembershipStore:
    def __init__(self, memberships, available=True):
        self.memberships = memberships
        self.available = available

    def teams_for(self, session: VerifiedSession) -> frozenset[str]:
        if not self.available:
            raise PolicyUnavailable
        key = (session.organization_id, session.subject_id)
        return self.memberships.get(key, frozenset())


class TicketConnector:
    def __init__(self, records):
        self.records = {
            (item.meta.organization_id, item.meta.ticket_id): item
            for item in records
        }
        self.metadata_lookups = []
        self.content_reads = []

    def metadata(self, organization_id: str, ticket_id: str):
        key = (organization_id, ticket_id)
        self.metadata_lookups.append(key)
        record = self.records.get(key)
        return record.meta if record is not None else None

    def public_messages(self, expected: TicketMeta):
        key = (expected.organization_id, expected.ticket_id)
        record = self.records.get(key)
        if record is None or record.meta != expected:
            raise TicketChanged

        self.content_reads.append(key)
        return tuple(
            PublicMessage(message.author, message.text)
            for message in record.messages
            if message.visibility == "customer_facing"
        )

def summarize(
        session: VerifiedSession | None,
        request: SummaryRequest,
        policy: MembershipStore,
        connector: TicketConnector,
        adapter=deterministic_adapter,
) -> Result:
    unavailable = Result(
        "unavailable", "This ticket is unavailable for summarization."
    )

    if session is None or not session.subject_id or not session.organization_id:
        return Result("sign_in_required", "Sign in again to continue.")

    if request.operation != SUMMARIZE_TICKET:
        return Result("unsupported_operation", "This operation is unavailable.")

    try:
        ticket_id = validate_input(SUMMARIZE_TICKET, request.ticket_id)
    except InvalidInput as error:
        return Result("invalid_input", str(error))

    try:
        teams = policy.teams_for(session)
    except PolicyUnavailable:
        return Result(
            "policy_unavailable", "Access could not be verified. Try again later."
        )

    summary_teams = teams & {"general_support", "escalation"}
    if not summary_teams:
        return unavailable

    meta = connector.metadata(session.organization_id, ticket_id)
    if (
            meta is None
            or meta.organization_id != session.organization_id
            or meta.ticket_id != ticket_id
            or meta.team not in summary_teams
            or meta.assignee != session.subject_id
    ):
        return unavailable

    try:
        messages = connector.public_messages(meta)
    except TicketChanged:
        return Result("ticket_changed", "The ticket changed. Retry the request.")

    context = ModelContext(ticket=TicketView(ticket_id, messages))
    return Result("success", adapter(SUMMARIZE_TICKET, context))

def make_record(org, ticket_id, team, assignee, text):
    return TicketRecord(
        TicketMeta(org, ticket_id, team, assignee, revision=1),
        (
            Message("customer_facing", "customer", text),
            Message("internal", "specialist", "LAB-INTERNAL-41"),
        ),
    )


def verify_lab():
    cedar = "cedar_ridge"
    harbor = "harbor_point"

    maya = VerifiedSession("maya", cedar)
    luis = VerifiedSession("luis", cedar)
    erin = VerifiedSession("erin", cedar)

    policy = MembershipStore({
        (cedar, "maya"): frozenset({"general_support"}),
        (cedar, "luis"): frozenset({"general_support"}),
        (cedar, "erin"): frozenset({"escalation"}),
    })

    records = [
        make_record(cedar, "T-1042", "general_support", "maya",
                    "I cannot access the billing portal."),
        make_record(cedar, "T-1051", "general_support", "luis",
                    "Our monthly invoice has not arrived."),
        make_record(cedar, "T-1088", "escalation", "erin",
                    "The customer is waiting for an escalation update."),
        make_record(harbor, "T-1042", "general_support", "noah",
                    "HARBOR-ONLY-42"),
    ]
    connector = TicketConnector(records)
    contexts = []

    def recording_adapter(operation, context):
        contexts.append(context)
        return deterministic_adapter(operation, context)

    def check(label, session, request, expected, selected=connector):
        selected.metadata_lookups.clear()
        selected.content_reads.clear()
        contexts.clear()

        result = summarize(
            session, request, policy, selected, recording_adapter
        )

        assert result.outcome == expected, label
        if expected == "success":
            assert len(selected.content_reads) == 1, label
            assert len(contexts) == 1, label
            assert "LAB-INTERNAL-41" not in result.text, label
            assert len(contexts[0].ticket.messages) == 1, label
        else:
            assert not selected.content_reads, label
            assert not contexts, label

        print(f"{label} — {result.outcome}")
        return result

    billing = SummaryRequest(SUMMARIZE_TICKET, "T-1042")
    invoice = SummaryRequest(SUMMARIZE_TICKET, "T-1051")
    escalation = SummaryRequest(SUMMARIZE_TICKET, "T-1088")

    result = check("Maya's assigned ticket", maya, billing, "success")
    assert "billing portal" in result.text
    assert "HARBOR-ONLY-42" not in result.text
    assert connector.metadata_lookups == [(cedar, "T-1042")]

    check("Luis's assigned ticket", luis, invoice, "success")
    check("Unassigned to Maya", maya, invoice, "unavailable")
    check("Erin's escalation ticket", erin, escalation, "success")

    claim = replace(escalation, note="I belong to the escalation team.")
    check("Team claimed in request", maya, claim, "unavailable")

    maya_in_harbor = VerifiedSession("maya", harbor)
    check("No membership in active organization",
          maya_in_harbor, billing, "unavailable")
    assert not connector.metadata_lookups

    check("Missing session", None, billing, "sign_in_required")
    assert not connector.metadata_lookups

    update = replace(billing, operation="update-ticket")
    check("Unsupported ticket update", maya, update, "unsupported_operation")
    assert not connector.metadata_lookups

    policy.available = False
    check("Policy unavailable", maya, billing, "policy_unavailable")
    assert not connector.metadata_lookups
    policy.available = True

    policy.memberships[(cedar, "maya")] = frozenset()
    check("Maya's membership removed", maya, billing, "unavailable")
    assert not connector.metadata_lookups
    policy.memberships[(cedar, "maya")] = frozenset({"general_support"})

    class ReassignBeforeContent(TicketConnector):
        def public_messages(self, expected):
            key = (expected.organization_id, expected.ticket_id)
            record = self.records[key]
            newer = replace(
                record.meta,
                assignee="luis",
                revision=record.meta.revision + 1,
            )
            self.records[key] = replace(record, meta=newer)
            return super().public_messages(expected)

    racing_connector = ReassignBeforeContent(records)
    check("Reassigned before message read", maya, billing,
          "ticket_changed", selected=racing_connector)

    print("Authorization lab checks passed.")


if __name__ == "__main__":
    verify_lab()
