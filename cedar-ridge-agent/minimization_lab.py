import json
import re
from dataclasses import asdict, dataclass, replace
from uuid import uuid4

from connector_lab import build_ticket_context, fixture
from identity_lab import Message


EMAIL = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)
DEMO_PAYMENT_REF = re.compile(
    r"\bPAY-DEMO-[0-9]{4}\b", re.IGNORECASE
)

INTERNAL_MARKER = "RIDGE-FRAUD-REVIEW-84"
CONTACT_ADDRESS = "maya-test@example.invalid"
PAYMENT_REFERENCE = "PAY-DEMO-1842"

MAX_TURN_LENGTH = 600
MAX_DRAFT_LENGTH = 1200


@dataclass(frozen=True)
class Guidance:
    text: str
    customer_shareable: bool


@dataclass(frozen=True)
class DraftTurn:
    author: str
    text: str


@dataclass(frozen=True)
class DraftInput:
    task: str
    turns: tuple[DraftTurn, ...]
    guidance: str


@dataclass(frozen=True)
class DraftResult:
    outcome: str
    text: str | None = None


PUBLIC_GUIDANCE = Guidance(
    text="Ask whether the portal issue affects one user or several users.",
    customer_shareable=True,
)


def redact(text: str) -> str:
    text = EMAIL.sub("[contact removed]", text)
    return DEMO_PAYMENT_REF.sub("[reference removed]", text)


def contains_blocked_value(text: str) -> bool:
    return bool(
        EMAIL.search(text)
        or DEMO_PAYMENT_REF.search(text)
        or INTERNAL_MARKER.casefold() in text.casefold()
    )


def prepare_input(ticket, guidance: Guidance) -> DraftInput | None:
    if not guidance.customer_shareable:
        return None

    approved_guidance = guidance.text.strip()
    if not approved_guidance or len(approved_guidance) > MAX_TURN_LENGTH:
        return None
    if contains_blocked_value(approved_guidance):
        return None

    selected = [
                   message
                   for message in ticket.messages
                   if message.author in {"customer", "specialist"}
                      and message.text.strip()
               ][-2:]

    turns = []
    for message in selected:
        text = redact(message.text.strip())
        if len(text) > MAX_TURN_LENGTH or contains_blocked_value(text):
            return None
        turns.append(DraftTurn(author=message.author, text=text))

    if not any(turn.author == "customer" for turn in turns):
        return None

    return DraftInput(
        task="draft_customer_reply",
        turns=tuple(turns),
        guidance=approved_guidance,
    )

def lab_adapter(_draft_input: DraftInput) -> str:
    return (
        "Thanks for letting us know that you still can't sign in "
        "after resetting your password. Could you confirm whether "
        "the issue affects only your account or other users at "
        "your company?"
    )


def check_output(value) -> str | None:
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text or len(text) > MAX_DRAFT_LENGTH:
        return None
    if contains_blocked_value(text):
        return None

    return text


def draft_reply(
        session,
        ticket_id,
        policy,
        connector,
        guidance,
        adapter=lab_adapter,
):
    request_id = uuid4().hex
    trace = [
        {
            "request_id": request_id,
            "event": "request_received",
            "operation": "draft_customer_reply",
        }
    ]

    def finish(outcome, reason, text=None):
        trace.append({
            "request_id": request_id,
            "event": "request_completed",
            "outcome": outcome,
            "reason": reason,
        })
        return DraftResult(outcome, text), tuple(trace)

    read_result, model_context = build_ticket_context(
        session, ticket_id, policy, connector, timeout=2.0
    )
    if model_context is None:
        return finish("withheld", read_result.outcome)

    draft_input = prepare_input(model_context.ticket, guidance)
    if draft_input is None:
        return finish("withheld", "input_policy")

    trace.append({
        "request_id": request_id,
        "event": "draft_context_prepared",
        "turn_count": len(draft_input.turns),
    })

    try:
        candidate = adapter(draft_input)
    except Exception:
        return finish("withheld", "adapter_error")

    checked = check_output(candidate)
    if checked is None:
        return finish("withheld", "output_policy")

    return finish("review_required", "candidate_ready", checked)

def sensitive_fixture():
    session, policy, provider, connector = fixture()
    key = ("cedar_ridge", "T-1042")
    record = provider.records[key]

    provider.records[key] = replace(
        record,
        messages=(
            Message(
                "customer_facing", "customer",
                "I still cannot sign in after resetting my password. "
                f"My email is {CONTACT_ADDRESS}. "
                f"The payment reference is {PAYMENT_REFERENCE}.",
            ),
            Message(
                "customer_facing", "specialist",
                "Does the issue affect anyone else at your company?",
            ),
            Message(
                "internal", "specialist",
                f"Internal fraud-review flag: {INTERNAL_MARKER}.",
            ),
        ),
    )
    return session, policy, provider, connector


def verify_no_fixture_values(text):
    for value in (CONTACT_ADDRESS, PAYMENT_REFERENCE, INTERNAL_MARKER):
        assert value not in text


def verify_lab():
    session, policy, provider, connector = sensitive_fixture()
    original = dict(provider.records)
    seen = []

    def record_input(draft_input):
        seen.append(draft_input)
        return lab_adapter(draft_input)

    result, trace = draft_reply(
        session, "T-1042", policy, connector,
        PUBLIC_GUIDANCE, record_input,
    )
    assert result.outcome == "review_required"
    assert len(seen) == 1
    assert len(seen[0].turns) == 2

    payload = json.dumps(asdict(seen[0]))
    assert "resetting my password" in payload
    assert "Ask whether the portal issue" in payload
    assert "[contact removed]" in payload
    assert "[reference removed]" in payload
    verify_no_fixture_values(payload)
    verify_no_fixture_values(result.text)

    trace_text = json.dumps(trace)
    verify_no_fixture_values(trace_text)
    assert "resetting my password" not in trace_text
    assert PUBLIC_GUIDANCE.text not in trace_text
    assert result.text not in trace_text
    assert len({event["request_id"] for event in trace}) == 1

    assert provider.records == original
    assert INTERNAL_MARKER in original[
        ("cedar_ridge", "T-1042")
    ].messages[-1].text
    print("Allowed draft uses minimized context and requires review.")

    session, policy, provider, connector = sensitive_fixture()

    def unsuitable_reply(_draft_input):
        return f"Send the details to {CONTACT_ADDRESS}."

    withheld, trace = draft_reply(
        session, "T-1042", policy, connector,
        PUBLIC_GUIDANCE, unsuitable_reply,
    )
    assert withheld == DraftResult("withheld")
    assert trace[-1]["reason"] == "output_policy"
    verify_no_fixture_values(json.dumps(trace))
    assert [call[0] for call in provider.calls] == [
        "metadata", "public_messages"
    ]
    print("Output check withholds an unsuitable candidate.")

    session, policy, provider, connector = sensitive_fixture()
    seen.clear()
    private_guidance = Guidance(
        text="Consult the internal review queue.",
        customer_shareable=False,
    )

    withheld, trace = draft_reply(
        session, "T-1042", policy, connector,
        private_guidance, record_input,
    )
    assert withheld == DraftResult("withheld")
    assert trace[-1]["reason"] == "input_policy"
    assert not seen
    print("Internal guidance does not reach the drafting adapter.")

    session, policy, provider, connector = sensitive_fixture()

    def adapter_error(_draft_input):
        raise RuntimeError(f"Diagnostic detail: {CONTACT_ADDRESS}")

    withheld, trace = draft_reply(
        session, "T-1042", policy, connector,
        PUBLIC_GUIDANCE, adapter_error,
    )
    assert withheld == DraftResult("withheld")
    assert trace[-1]["reason"] == "adapter_error"
    verify_no_fixture_values(json.dumps(trace))
    print("Adapter failure produces a limited trace event.")


if __name__ == "__main__":
    verify_lab()
