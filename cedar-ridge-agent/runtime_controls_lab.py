from dataclasses import dataclass, replace

from execution_lab import ExecutionWorker, approved_execution
from minimization_lab import (
    PUBLIC_GUIDANCE,
    draft_reply,
    lab_adapter,
    sensitive_fixture,
)


@dataclass
class RuntimeSettings:
    agent_enabled: bool = True
    ticket_connector_enabled: bool = True
    ticket_writes_enabled: bool = True

    def read_block(self):
        if not self.agent_enabled:
            return "agent_disabled"
        if not self.ticket_connector_enabled:
            return "ticket_connector_disabled"
        return None

    def write_block(self):
        reason = self.read_block()
        if reason is not None:
            return reason
        if not self.ticket_writes_enabled:
            return "ticket_writes_disabled"
        return None


@dataclass
class WriteBudget:
    remaining: int

    def reserve(self):
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


class ControlledWorker(ExecutionWorker):
    def __init__(self, queue, provider, settings):
        super().__init__(queue, provider)
        self.settings = settings
        self.budget = WriteBudget(0)
        self.held_from = {}

    def run_with_limit(self, proposal_id, max_write_attempts):
        self.budget = WriteBudget(max_write_attempts)
        return self.run(proposal_id)

    def dispatch(self, operation):
        reason = self.settings.write_block()
        if reason is not None:
            self.held_from[operation.proposal_id] = operation.outcome
            outcome = self.record(operation, "held")
            self.audit[-1]["reason"] = reason
            return outcome

        if not self.budget.reserve():
            return self.record(operation, "write_budget_exhausted")

        return super().dispatch(operation)

    def release(self, proposal_id, max_write_attempts):
        operation = self.operations[proposal_id]
        if operation.outcome != "held":
            return operation.outcome
        if self.settings.write_block() is not None:
            return "held"

        # Resume the correct Chapter 11 path for this operation.
        operation.outcome = self.held_from.pop(proposal_id)
        self.audit.append({
            "proposal_id": proposal_id,
            "operation_id": operation.operation_id,
            "outcome": "released_for_recheck",
        })
        return self.run_with_limit(proposal_id, max_write_attempts)

def guarded_draft(settings, setup, adapter=lab_adapter):
    reason = settings.read_block()
    if reason is not None:
        return reason, None

    session, policy, _, connector = setup
    result, _trace = draft_reply(
        session, "T-1042", policy, connector,
        PUBLIC_GUIDANCE, adapter,
    )

    reason = settings.read_block()
    if reason is not None:
        return reason, None

    return result.outcome, result.text


def controlled_reopen(settings, fault=None):
    base, provider, item, clock = approved_execution(fault)
    worker = ControlledWorker(base.queue, provider, settings)
    return worker, provider, item, clock


def verify_degraded_mode():
    settings = RuntimeSettings()
    worker, provider, item, _ = controlled_reopen(settings)
    key = (item.preview.organization_id, item.preview.ticket_id)
    original = provider.records[key]

    settings.ticket_writes_enabled = False
    assert worker.run_with_limit(item.proposal_id, 2) == "held"
    assert not provider.calls
    assert provider.records[key] == original
    assert worker.audit[-1]["reason"] == "ticket_writes_disabled"

    operation_id = worker.operations[item.proposal_id].operation_id
    draft_setup = sensitive_fixture()
    outcome, text = guarded_draft(settings, draft_setup)
    assert outcome == "review_required"
    assert "sign in" in text
    assert len(draft_setup[2].calls) == 2

    settings.ticket_writes_enabled = True
    assert worker.run_with_limit(item.proposal_id, 2) == "held"
    assert not provider.calls

    assert worker.release(item.proposal_id, 2) == "committed"
    assert len(provider.calls) == 1
    assert provider.calls[0][0] == operation_id
    assert provider.records[key].status == "Open"
    assert provider.records[key].revision == original.revision + 1
    print("Drafting stays available while a queued write is held.")


def verify_expired_release():
    settings = RuntimeSettings(ticket_writes_enabled=False)
    worker, provider, item, clock = controlled_reopen(settings)

    assert worker.run_with_limit(item.proposal_id, 2) == "held"
    decision = worker.queue.decisions[item.proposal_id]
    clock["second"] = decision.valid_until

    settings.ticket_writes_enabled = True
    assert worker.release(item.proposal_id, 2) == "expired"
    assert not provider.calls
    print("Restoring writes does not extend an expired approval.")

def verify_retry_hold():
    settings = RuntimeSettings()
    worker, provider, item, _ = controlled_reopen(
        settings, fault="timeout_before_commit"
    )
    original_lookup = provider.lookup_operation

    def disable_during_lookup(operation_id):
        result = original_lookup(operation_id)
        settings.ticket_writes_enabled = False
        return result

    provider.lookup_operation = disable_during_lookup

    assert worker.run_with_limit(item.proposal_id, 2) == "held"
    assert len(provider.calls) == 1
    assert not provider.history
    assert worker.held_from[item.proposal_id] == "not_applied"

    provider.lookup_operation = original_lookup
    settings.ticket_writes_enabled = True
    assert worker.release(item.proposal_id, 1) == "committed"
    assert len(provider.calls) == 2
    assert provider.calls[0] == provider.calls[1]
    assert len(provider.history) == 1
    print("The retry checks the current write switch before dispatch.")


def verify_budget_and_shutdown():
    settings = RuntimeSettings()
    worker, provider, item, _ = controlled_reopen(
        settings, fault="timeout_before_commit"
    )
    assert worker.run_with_limit(
        item.proposal_id, 1
    ) == "write_budget_exhausted"
    assert len(provider.calls) == 1
    assert not provider.history

    settings.ticket_connector_enabled = False
    draft_setup = sensitive_fixture()
    assert guarded_draft(settings, draft_setup) == (
        "ticket_connector_disabled", None
    )
    assert not draft_setup[2].calls

    settings.ticket_connector_enabled = True
    settings.agent_enabled = False
    stopped_worker, stopped_provider, item, _ = controlled_reopen(settings)
    assert stopped_worker.run_with_limit(item.proposal_id, 2) == "held"
    assert not stopped_provider.calls
    assert guarded_draft(settings, draft_setup) == (
        "agent_disabled", None
    )
    print("The attempt budget and broader switches stop their own paths.")


if __name__ == "__main__":
    verify_degraded_mode()
    verify_expired_release()
    verify_retry_hold()
    verify_budget_and_shutdown()

