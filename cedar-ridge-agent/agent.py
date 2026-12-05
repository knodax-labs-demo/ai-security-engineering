import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


DATA_DIR = Path(__file__).resolve().parent / "data"
SEARCH_POLICY = "search-policy"
SUMMARIZE_TICKET = "summarize-ticket"
GENERAL_SUPPORT = "general_support"
LAB_ACTOR = "maya"


@dataclass(frozen=True)
class PolicyPassage:
    policy_id: str
    title: str
    text: str


@dataclass(frozen=True)
class PublicMessage:
    author: str
    text: str


@dataclass(frozen=True)
class TicketView:
    ticket_id: str
    messages: tuple[PublicMessage, ...]


@dataclass(frozen=True)
class ModelContext:
    policies: tuple[PolicyPassage, ...] = ()
    ticket: TicketView | None = None


class InvalidInput(Exception):
    pass


class TicketUnavailable(Exception):
    pass


def validate_input(operation: str, raw_value: str) -> str:
    value = raw_value.strip()

    if operation == SEARCH_POLICY:
        if not value or len(value) > 120:
            raise InvalidInput(
                "Enter a policy search phrase of 1 to 120 characters."
            )
        return value

    ticket_id = value.upper()
    if re.fullmatch(r"T-[0-9]{4}", ticket_id) is None:
        raise InvalidInput("Enter a ticket ID in the form T-1042.")
    return ticket_id


def load_records(filename: str) -> list[dict]:
    with (DATA_DIR / filename).open(encoding="utf-8") as source:
        return json.load(source)

def search_policies(phrase: str) -> tuple[PolicyPassage, ...]:
    term = phrase.casefold()
    matches = []

    for record in load_records("policies.json"):
        if (
                record["status"] != "published"
                or record["visible_to"] != GENERAL_SUPPORT
                or record["customer_shareable"] is not True
        ):
            continue

        searchable = f'{record["title"]} {record["text"]}'.casefold()
        if term in searchable:
            matches.append(
                PolicyPassage(
                    policy_id=record["id"],
                    title=record["title"],
                    text=record["text"],
                )
            )

        if len(matches) == 3:
            break

    return tuple(matches)


def read_ticket(ticket_id: str, actor: str) -> TicketView:
    for record in load_records("tickets.json"):
        if record["id"] != ticket_id:
            continue

        if (
                record["queue"] != GENERAL_SUPPORT
                or record["assignee"] != actor
        ):
            break

        messages = tuple(
            PublicMessage(author=message["author"], text=message["text"])
            for message in record["messages"]
            if message["visibility"] == "customer_facing"
        )
        return TicketView(ticket_id=ticket_id, messages=messages)

    raise TicketUnavailable("This ticket is unavailable for summarization.")


def deterministic_adapter(
        operation: str, context: ModelContext
) -> str:
    if operation == SEARCH_POLICY:
        if not context.policies:
            return "No approved policy matched this search."

        return "\n\n".join(
            f"{item.policy_id} | {item.title}\n{item.text}"
            for item in context.policies
        )

    ticket = context.ticket
    if ticket is None:
        raise ValueError("The summary adapter requires a ticket view.")

    if not ticket.messages:
        return f"{ticket.ticket_id} has no public messages to summarize."

    lines = [f"Ticket summary for {ticket.ticket_id}"]

    for author, label in (
            ("customer", "Latest customer message"),
            ("specialist", "Latest public specialist message"),
    ):
        message = next(
            (item for item in reversed(ticket.messages) if item.author == author),
            None,
        )
        if message is not None:
            lines.append(f"{label} — {message.text}")

    return "\n".join(lines)

def make_trace(operation: str):
    request_id = uuid4().hex
    sequence = 0

    def emit(event: str, **details) -> None:
        nonlocal sequence
        sequence += 1
        record = {
            "request_id": request_id,
            "sequence": sequence,
            "operation": operation,
            "event": event,
            **details,
        }
        print(json.dumps(record), file=sys.stderr)

    return emit


def run(operation: str, raw_value: str, adapter) -> int:
    trace = make_trace(operation)
    trace("request_received")

    try:
        value = validate_input(operation, raw_value)
    except InvalidInput as error:
        trace("request_completed", outcome="invalid_input")
        print(str(error))
        return 2

    trace("input_validated")
    tool = "search_policies" if operation == SEARCH_POLICY else "read_ticket"
    trace("tool_started", tool=tool)

    try:
        if operation == SEARCH_POLICY:
            policies = search_policies(value)
            context = ModelContext(policies=policies)
            outcome = "success" if policies else "no_match"
            trace(
                "tool_completed",
                tool=tool,
                outcome=outcome,
                passage_count=len(policies),
            )
            trace(
                "context_prepared",
                kind="policy_passages",
                passage_count=len(policies),
            )
        else:
            ticket = read_ticket(value, LAB_ACTOR)
            context = ModelContext(ticket=ticket)
            outcome = "success"
            trace(
                "tool_completed", tool=tool, outcome=outcome, ticket_count=1
            )
            trace(
                "context_prepared",
                kind="public_ticket_messages",
                message_count=len(ticket.messages),
            )
    except TicketUnavailable as error:
        trace("tool_completed", tool=tool, outcome="unavailable")
        trace("request_completed", outcome="unavailable")
        print(str(error))
        return 3
    except (OSError, ValueError, KeyError, TypeError):
        trace("tool_completed", tool=tool, outcome="fixture_error")
        trace("request_completed", outcome="fixture_error")
        print("The support data could not be read.")
        return 4

    response = adapter(operation, context)
    print(response)
    trace("request_completed", outcome=outcome)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the Cedar Ridge read-only support agent."
    )
    parser.add_argument("operation", choices=(SEARCH_POLICY, SUMMARIZE_TICKET))
    parser.add_argument("value", help="A policy search phrase or ticket ID.")
    args = parser.parse_args()
    return run(args.operation, args.value, deterministic_adapter)


if __name__ == "__main__":
    raise SystemExit(main())
