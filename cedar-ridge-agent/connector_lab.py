from dataclasses import dataclass

from agent import (
    InvalidInput,
    ModelContext,
    PublicMessage,
    SUMMARIZE_TICKET,
    TicketView,
    deterministic_adapter,
    validate_input,
)
from identity_lab import (
    MembershipStore,
    PolicyUnavailable,
    Result,
    TicketChanged,
    VerifiedSession,
    make_record,
)


APPROVED_DESTINATION = "cedar-ridge-ticket-fixture"


class ConnectorStopped(Exception):
    pass


class DeadlineExpired(Exception):
    pass


class ProviderAuthorizationFailed(Exception):
    pass


class DestinationRejected(Exception):
    pass


@dataclass
class LabClock:
    elapsed: float = 0.0

    def now(self) -> float:
        return self.elapsed


@dataclass
class ConnectionState:
    enabled: bool = True
    generation: int = 1

    def disable(self) -> None:
        self.enabled = False
        self.generation += 1

    def enable(self) -> None:
        self.enabled = True

    def require_active(self, expected_generation: int) -> None:
        if not self.enabled or self.generation != expected_generation:
            raise ConnectorStopped


class SimulatedTicketService:
    def __init__(self, records, clock: LabClock):
        self.records = {
            (record.meta.organization_id, record.meta.ticket_id): record
            for record in records
        }
        self.clock = clock
        self.calls = []
        self.latency = {"metadata": 0.0, "public_messages": 0.0}
        self.credential_accepted = True
        self.before_reply = None

    def start_call(self, operation, destination, key, remaining):
        self.calls.append((operation, destination, key, remaining))

        if not self.credential_accepted:
            raise ProviderAuthorizationFailed

        self.clock.elapsed += self.latency[operation]
        if self.before_reply is not None:
            self.before_reply(operation)

    def read_metadata(self, destination, organization_id, ticket_id, remaining):
        key = (organization_id, ticket_id)
        self.start_call("metadata", destination, key, remaining)
        record = self.records.get(key)
        return record.meta if record is not None else None

    def read_public_messages(self, destination, expected, remaining):
        key = (expected.organization_id, expected.ticket_id)
        self.start_call("public_messages", destination, key, remaining)
        record = self.records.get(key)

        if record is None or record.meta != expected:
            raise TicketChanged

        return tuple(
            PublicMessage(message.author, message.text)
            for message in record.messages
            if message.visibility == "customer_facing"
        )

class ReadOnlyTicketConnector:
    def __init__(self, provider, clock, state, destination):
        self.provider = provider
        self.clock = clock
        self.state = state
        self.destination = destination

    def remaining(self, deadline, generation):
        self.state.require_active(generation)
        if self.destination != APPROVED_DESTINATION:
            raise DestinationRejected

        remaining = deadline - self.clock.now()
        if remaining <= 0:
            raise DeadlineExpired
        return remaining

    def read_metadata(self, organization_id, ticket_id, deadline, generation):
        budget = self.remaining(deadline, generation)
        metadata = self.provider.read_metadata(
            self.destination, organization_id, ticket_id, budget
        )
        self.remaining(deadline, generation)
        return metadata

    def read_public_messages(self, metadata, deadline, generation):
        budget = self.remaining(deadline, generation)
        messages = self.provider.read_public_messages(
            self.destination, metadata, budget
        )
        self.remaining(deadline, generation)
        return messages


def build_ticket_context(session, raw_ticket_id, policy, connector, timeout):
    unavailable = Result(
        "unavailable", "This ticket is unavailable for summarization."
    )

    if session is None or not session.subject_id or not session.organization_id:
        return Result("sign_in_required", "Sign in again to continue."), None

    try:
        ticket_id = validate_input(SUMMARIZE_TICKET, raw_ticket_id)
    except InvalidInput as error:
        return Result("invalid_input", str(error)), None

    deadline = connector.clock.now() + timeout
    generation = connector.state.generation

    try:
        teams = policy.teams_for(session) & {"general_support", "escalation"}
        if not teams:
            return unavailable, None

        metadata = connector.read_metadata(
            session.organization_id, ticket_id, deadline, generation
        )
        if (
                metadata is None
                or metadata.organization_id != session.organization_id
                or metadata.ticket_id != ticket_id
                or metadata.team not in teams
                or metadata.assignee != session.subject_id
        ):
            return unavailable, None

        messages = connector.read_public_messages(
            metadata, deadline, generation
        )
        context = ModelContext(ticket=TicketView(ticket_id, messages))
        return Result("success", ""), context

    except PolicyUnavailable:
        return Result("policy_unavailable", "Access could not be verified."), None
    except ConnectorStopped:
        return Result("connector_disabled", "The ticket connection is unavailable."), None
    except DeadlineExpired:
        return Result("timeout", "The ticket read did not finish in time."), None
    except (DestinationRejected, ProviderAuthorizationFailed):
        return Result("connection_error", "Support data could not be retrieved."), None
    except TicketChanged:
        return Result("ticket_changed", "The ticket changed. Retry the request."), None


def summarize_through_connector(
        session, ticket_id, policy, connector, adapter=deterministic_adapter
):
    result, context = build_ticket_context(
        session, ticket_id, policy, connector, timeout=2.0
    )
    if context is None:
        return result
    return Result("success", adapter(SUMMARIZE_TICKET, context))

def fixture(destination=APPROVED_DESTINATION):
    cedar = "cedar_ridge"
    maya = VerifiedSession("maya", cedar)
    policy = MembershipStore({
        (cedar, "maya"): frozenset({"general_support"}),
    })
    records = [
        make_record(
            cedar, "T-1042", "general_support", "maya",
            "I cannot access the billing portal.",
        ),
        make_record(
            cedar, "T-1088", "escalation", "erin",
            "The customer is waiting for an escalation update.",
        ),
    ]

    clock = LabClock()
    state = ConnectionState()
    provider = SimulatedTicketService(records, clock)
    connector = ReadOnlyTicketConnector(
        provider, clock, state, destination
    )
    return maya, policy, provider, connector


def check(label, setup, ticket_id, outcome, expected_operations):
    maya, policy, provider, connector = setup
    adapter_contexts = []

    def recording_adapter(operation, context):
        adapter_contexts.append(context)
        return deterministic_adapter(operation, context)

    result = summarize_through_connector(
        maya, ticket_id, policy, connector, recording_adapter
    )

    assert result.outcome == outcome, label
    assert [call[0] for call in provider.calls] == expected_operations, label

    if outcome == "success":
        assert len(adapter_contexts) == 1, label
        ticket = adapter_contexts[0].ticket
        assert ticket.ticket_id == ticket_id, label
        assert len(ticket.messages) == 1, label
        assert "LAB-INTERNAL-41" not in result.text, label
    else:
        assert not adapter_contexts, label

    print(f"{label} — {result.outcome}")
    return result


def verify_lab():
    result = check(
        "Eligible General Support ticket", fixture(), "T-1042",
        "success", ["metadata", "public_messages"],
    )
    assert "billing portal" in result.text

    check(
        "Escalation ticket outside Maya's scope", fixture(), "T-1088",
        "unavailable", ["metadata"],
    )

    check(
        "Unapproved destination", fixture("alternate-ticket-fixture"), "T-1042",
        "connection_error", [],
    )

    rejected = fixture()
    rejected[2].credential_accepted = False
    check(
        "Provider rejects credential", rejected, "T-1042",
        "connection_error", ["metadata"],
    )

    slow_metadata = fixture()
    slow_metadata[2].latency["metadata"] = 2.5
    check(
        "Metadata uses the budget", slow_metadata, "T-1042",
        "timeout", ["metadata"],
    )

    slow_messages = fixture()
    slow_messages[2].latency.update(metadata=1.25, public_messages=1.0)
    check(
        "Message reply arrives after deadline", slow_messages, "T-1042",
        "timeout", ["metadata", "public_messages"],
    )
    assert slow_messages[2].calls[1][3] == 0.75

    stopped = fixture()
    stopped[3].state.disable()
    check(
        "Connection disabled before dispatch", stopped, "T-1042",
        "connector_disabled", [],
    )

    changed = fixture()
    state = changed[3].state

    def reconnect_during_read(operation):
        if operation == "public_messages":
            state.disable()
            state.enable()

    changed[2].before_reply = reconnect_during_read
    check(
        "Old reply after disable and re-enable", changed, "T-1042",
        "connector_disabled", ["metadata", "public_messages"],
    )

    changed[2].before_reply = None
    changed[2].calls.clear()
    check(
        "New request uses current connection", changed, "T-1042",
        "success", ["metadata", "public_messages"],
    )

    print("Connector lab checks passed.")


if __name__ == "__main__":
    verify_lab()
