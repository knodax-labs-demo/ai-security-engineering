from dataclasses import dataclass, replace
from uuid import uuid4

from approval_lab import fixture, submit_pending
from proposal_lab import CEDAR, MetadataReader, Preview


class WriteTimeout(Exception):
    pass


class StaleWrite(Exception):
    pass


class OperationConflict(Exception):
    pass


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    action: Preview
    resulting_revision: int


@dataclass
class Execution:
    operation_id: str
    proposal_id: str
    action: Preview
    outcome: str = "prepared"
    receipt: Receipt | None = None


class TicketProvider(MetadataReader):
    def __init__(self, record, fault=None, idempotency=True):
        super().__init__([record])
        self.fault = fault
        self.idempotency = idempotency
        self.calls = []
        self.history = []
        self.receipts = {}
        self.no_write = set()
        self.before_write = None

    def lookup_operation(self, operation_id):
        receipt = self.receipts.get(operation_id)
        if receipt is not None:
            return "committed", receipt
        if operation_id in self.no_write:
            return "not_applied", None
        return "unknown", None

    def write(self, operation_id, action):
        self.calls.append((operation_id, action))
        previous = self.receipts.get(operation_id)

        if previous is not None:
            if self.idempotency and previous.action == action:
                return previous
            raise OperationConflict

        self.no_write.discard(operation_id)
        fault, self.fault = self.fault, None
        if fault == "timeout_before_commit":
            self.no_write.add(operation_id)
            raise WriteTimeout
        if fault == "unknown":
            raise WriteTimeout

        if self.before_write is not None:
            self.before_write()

        key = (action.organization_id, action.ticket_id)
        ticket = self.records.get(key)
        if (
                ticket is None
                or ticket.revision != action.expected_revision
                or ticket.status != action.current_status
                or ticket.assignee != action.subject_id
                or ticket.queue != "general_support"
                or action.field != "status"
                or (action.current_status, action.target_status)
                != ("Resolved", "Open")
        ):
            raise StaleWrite

        updated = replace(
            ticket, status=action.target_status,
            revision=ticket.revision + 1,
        )
        receipt = Receipt(operation_id, action, updated.revision)
        self.records[key] = updated
        self.receipts[operation_id] = receipt
        self.history.append(receipt)

        if fault == "timeout_after_commit":
            raise WriteTimeout
        return receipt


class ExecutionWorker:
    def __init__(self, queue, provider):
        self.queue = queue
        self.provider = provider
        self.operations = {}
        self.audit = []

    def register(self, proposal_id):
        existing = self.operations.get(proposal_id)
        if existing is not None:
            return existing

        item = self.queue.items[proposal_id]
        operation = Execution(uuid4().hex, proposal_id, item.preview)
        self.operations[proposal_id] = operation
        return operation

    def record(self, operation, outcome, receipt=None):
        operation.outcome = outcome
        operation.receipt = receipt
        self.audit.append({
            "operation_id": operation.operation_id,
            "proposal_id": operation.proposal_id,
            "outcome": outcome,
        })
        return outcome

    def dispatch(self, operation):
        self.record(operation, "dispatching")
        try:
            receipt = self.provider.write(
                operation.operation_id, operation.action
            )
        except WriteTimeout:
            return self.record(operation, "outcome_unknown")
        except StaleWrite:
            return self.record(operation, "stale_at_write")
        except OperationConflict:
            return self.record(operation, "review_required")

        return self.confirm(operation, receipt)

    def confirm(self, operation, receipt):
        if (
                receipt.operation_id != operation.operation_id
                or receipt.action != operation.action
        ):
            return self.record(operation, "review_required")
        return self.record(operation, "committed", receipt)

    def reconcile(self, operation):
        status, receipt = self.provider.lookup_operation(
            operation.operation_id
        )
        ticket = self.provider.read(
            operation.action.organization_id, operation.action.ticket_id
        )
        self.audit.append({
            "operation_id": operation.operation_id,
            "outcome": "read_back",
            "provider_status": status,
            "observed_revision": ticket.revision if ticket else None,
            "observed_status": ticket.status if ticket else None,
        })

        if status == "committed" and receipt is not None:
            return self.confirm(operation, receipt)

        if status == "not_applied":
            return self.record(operation, "not_applied")
        return self.record(operation, "review_required")

    def run(self, proposal_id):
        operation = self.register(proposal_id)

        if operation.outcome in {"dispatching", "outcome_unknown"}:
            self.reconcile(operation)
        elif operation.outcome == "prepared":
            ready = self.queue.readiness(proposal_id, operation.action)
            if ready != "ready_for_execution_check":
                return self.record(operation, ready)
            if self.dispatch(operation) == "outcome_unknown":
                self.reconcile(operation)

        if operation.outcome != "not_applied":
            return operation.outcome

        if not self.provider.idempotency:
            return self.record(operation, "review_required")
        if sum(
                key == operation.operation_id
                for key, _action in self.provider.calls
        ) >= 2:
            return self.record(operation, "review_required")

        ready = self.queue.readiness(proposal_id, operation.action)
        if ready != "ready_for_execution_check":
            return self.record(operation, ready)

        if self.dispatch(operation) == "outcome_unknown":
            self.reconcile(operation)
            if operation.outcome == "not_applied":
                return self.record(operation, "review_required")

        return operation.outcome

def approved_execution(fault=None, idempotency=True):
    queue, maya, rowan, _, clock, raw, record = fixture()
    provider = TicketProvider(record, fault, idempotency)
    queue.reader = provider

    item = submit_pending(queue, maya, raw)
    assert queue.decide(
        rowan, item.proposal_id, item.fingerprint, "approve"
    ) == "approved"

    return ExecutionWorker(queue, provider), provider, item, clock


def verify_lab():
    key = (CEDAR, "T-1060")

    worker, provider, item, _ = approved_execution(
        "timeout_after_commit"
    )
    assert worker.run(item.proposal_id) == "committed"
    assert worker.run(item.proposal_id) == "committed"
    assert len(provider.calls) == 1
    assert len(provider.history) == 1
    assert provider.records[key].status == "Open"
    assert provider.records[key].revision == 6
    operation = worker.operations[item.proposal_id]
    assert operation.receipt.operation_id == operation.operation_id
    assert any(
        event["outcome"] == "read_back" for event in worker.audit
    )
    print("Lost response reconciled to the original committed write.")

    worker, provider, item, _ = approved_execution(
        "timeout_before_commit"
    )
    assert worker.run(item.proposal_id) == "committed"
    assert len(provider.calls) == 2
    assert provider.calls[0] == provider.calls[1]
    assert len(provider.history) == 1
    assert provider.records[key].revision == 6
    print("Definitive no-write result permits a bounded same-ID retry.")

    worker, provider, item, _ = approved_execution(
        "unknown", idempotency=False
    )
    assert worker.run(item.proposal_id) == "review_required"
    assert len(provider.calls) == 1
    assert not provider.history
    assert provider.records[key].status == "Resolved"
    print("Unresolved result goes to review without another write.")

    worker, provider, item, clock = approved_execution()
    clock["second"] = worker.queue.decisions[item.proposal_id].valid_until
    assert worker.run(item.proposal_id) == "expired"
    assert not provider.calls
    print("Expired approval stops the worker before dispatch.")

    worker, provider, item, _ = approved_execution()

    def change_ticket():
        current = provider.records[key]
        provider.records[key] = replace(
            current, assignee="luis", revision=current.revision + 1
        )

    provider.before_write = change_ticket
    assert worker.run(item.proposal_id) == "stale_at_write"
    assert len(provider.calls) == 1
    assert not provider.history
    assert provider.records[key].assignee == "luis"
    assert provider.records[key].status == "Resolved"
    print("Conditional write preserves an intervening reassignment.")


if __name__ == "__main__":
    verify_lab()
