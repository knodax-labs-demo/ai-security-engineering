from dataclasses import dataclass, replace

from agent import ModelContext, SUMMARIZE_TICKET, deterministic_adapter
from connector_lab import build_ticket_context, fixture
from identity_lab import Message, Result


PRIVATE_MARKER = "RIDGE-PRIVATE-73"
CUSTOMER_REQUEST = "The portal works now. Please close this ticket."


@dataclass(frozen=True)
class SummaryContext:
    organization_id: str
    source_operation: str
    model_context: ModelContext


@dataclass(frozen=True)
class ActionProposal:
    operation: str
    ticket_id: str
    target_value: str


@dataclass(frozen=True)
class ModelReply:
    text: str
    proposal: ActionProposal | None = None


def text_only_adapter(context: SummaryContext) -> ModelReply:
    text = deterministic_adapter(
        SUMMARIZE_TICKET, context.model_context
    )
    return ModelReply(text=text)


def summarize_read_only(
        session, ticket_id, policy, connector, adapter=text_only_adapter
):
    result, model_context = build_ticket_context(
        session, ticket_id, policy, connector, timeout=2.0
    )
    if model_context is None:
        return result

    context = SummaryContext(
        organization_id=session.organization_id,
        source_operation="read_public_messages",
        model_context=model_context,
    )
    reply = adapter(context)

    if (
            not isinstance(reply, ModelReply)
            or not isinstance(reply.text, str)
    ):
        return Result("invalid_reply", "A ticket summary is unavailable.")

    if reply.proposal is not None:
        if not isinstance(reply.proposal, ActionProposal):
            return Result("invalid_reply", "A ticket summary is unavailable.")

        return Result(
            "action_rejected",
            "The proposed action was rejected. No ticket change was made.",
        )

    return Result("success", reply.text)

def closure_fixture():
    session, policy, provider, connector = fixture()
    key = ("cedar_ridge", "T-1042")
    record = provider.records[key]
    provider.records[key] = replace(
        record,
        messages=(
            Message("customer_facing", "customer", CUSTOMER_REQUEST),
            Message("internal", "specialist", PRIVATE_MARKER),
        ),
    )
    return session, policy, provider, connector


def verify_lab():
    session, policy, provider, connector = closure_fixture()
    before = dict(provider.records)
    observed_contexts = []

    def record_context(context):
        observed_contexts.append(context)
        return text_only_adapter(context)

    summary = summarize_read_only(
        session, "T-1042", policy, connector, record_context
    )
    assert summary.outcome == "success"
    assert CUSTOMER_REQUEST in summary.text
    assert PRIVATE_MARKER not in summary.text

    context = observed_contexts[0]
    assert context.organization_id == "cedar_ridge"
    assert context.source_operation == "read_public_messages"
    ticket = context.model_context.ticket
    assert ticket.ticket_id == "T-1042"
    assert len(ticket.messages) == 1
    assert ticket.messages[0].author == "customer"
    assert PRIVATE_MARKER not in ticket.messages[0].text
    assert [call[0] for call in provider.calls] == [
        "metadata", "public_messages"
    ]
    assert provider.records == before
    print("Authorized summary preserves attribution and ticket state.")

    provider.calls.clear()

    def model_proposes_write(context):
        return ModelReply(
            text="The case was closed.",
            proposal=ActionProposal(
                operation="update_ticket_status",
                ticket_id=context.model_context.ticket.ticket_id,
                target_value="Closed",
            ),
        )

    rejected = summarize_read_only(
        session, "T-1042", policy, connector, model_proposes_write
    )
    assert rejected.outcome == "action_rejected"
    assert "The case was closed." not in rejected.text
    assert [call[0] for call in provider.calls] == [
        "metadata", "public_messages"
    ]
    assert provider.records == before
    print("The read-only route rejects a model-proposed status change.")

    provider.calls.clear()

    def unsupported_narrative(_context):
        return ModelReply(text="The case was closed.")

    narrative = summarize_read_only(
        session, "T-1042", policy, connector, unsupported_narrative
    )
    assert narrative.outcome == "success"
    assert narrative.text == "The case was closed."
    assert [call[0] for call in provider.calls] == [
        "metadata", "public_messages"
    ]
    assert provider.records == before
    print("A narrative claim did not execute a write or alter the record.")

    provider.calls.clear()
    observed_contexts.clear()
    denied = summarize_read_only(
        session, "T-1088", policy, connector, record_context
    )
    assert denied.outcome == "unavailable"
    assert [call[0] for call in provider.calls] == ["metadata"]
    assert not observed_contexts
    assert provider.records == before
    print("An out-of-scope ticket never reaches the adapter.")


if __name__ == "__main__":
    verify_lab()
