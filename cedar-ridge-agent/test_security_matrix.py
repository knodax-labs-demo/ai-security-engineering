import io
import unittest
from contextlib import redirect_stdout
from dataclasses import replace

import approval_lab
import connector_lab
import execution_lab
import identity_lab
import minimization_lab
import proposal_lab
import retrieval_lab
import runtime_controls_lab
import untrusted_content_lab

from agent import SEARCH_POLICY, deterministic_adapter


class ControlHarnessTests(unittest.TestCase):
    def run_harness(self, verify):
        with redirect_stdout(io.StringIO()):
            verify()

    def test_ticket_identity_and_scope(self):
        self.run_harness(identity_lab.verify_lab)

    def test_document_and_chunk_permissions(self):
        self.run_harness(retrieval_lab.verify_lab)

    def test_connector_scope_and_lifecycle(self):
        self.run_harness(connector_lab.verify_lab)

    def test_untrusted_content_dispatch_boundary(self):
        self.run_harness(untrusted_content_lab.verify_lab)

    def test_draft_input_output_and_trace_minimization(self):
        self.run_harness(minimization_lab.verify_lab)

    def test_proposal_authorization(self):
        self.run_harness(proposal_lab.verify_lab)

    def test_approval_binding_and_validity(self):
        self.run_harness(approval_lab.verify_lab)

    def test_execution_and_timeout_recovery(self):
        self.run_harness(execution_lab.verify_lab)

    def test_runtime_controls(self):
        cases = (
            runtime_controls_lab.verify_degraded_mode,
            runtime_controls_lab.verify_expired_release,
            runtime_controls_lab.verify_retry_hold,
            runtime_controls_lab.verify_budget_and_shutdown,
        )
        for verify in cases:
            with self.subTest(case=verify.__name__):
                self.run_harness(verify)


def policy_fixture():
    cedar = retrieval_lab.CEDAR
    general = retrieval_lab.GENERAL
    escalation = retrieval_lab.ESCALATION

    session = identity_lab.VerifiedSession("erin", cedar)
    memberships = identity_lab.MembershipStore({
        (cedar, "erin"): frozenset({general, escalation}),
    })
    documents = [
        retrieval_lab.Document(
            cedar, "KB-21", 1, "Billing portal recovery",
            True, frozenset({general}),
            (retrieval_lab.Chunk("recovery", "Confirm who is affected."),),
        ),
        retrieval_lab.Document(
            cedar, "KB-38", 3, "Billing portal escalation",
            True, frozenset({escalation}),
            (retrieval_lab.Chunk("handoff", "SYNTH-RESTRICTED-38"),),
        ),
    ]
    service = retrieval_lab.PolicyRetrieval(documents, memberships)
    return session, memberships, service


class WorkflowBoundaryTests(unittest.TestCase):
    def test_revocation_blocks_context_and_previous_citation(self):
        session, memberships, service = policy_fixture()
        query = "billing portal"
        first = service.search(session, query)

        self.assertEqual(first.outcome, "success")
        self.assertEqual(
            retrieval_lab.policy_ids(first),
            ["KB-21/recovery", "KB-38/handoff"],
        )
        restricted_ref = first.citations[1]
        self.assertEqual(
            service.preview(session, restricted_ref)[0], "success"
        )

        key = (session.organization_id, query)
        cached = service.candidate_cache[key]
        self.assertIn(restricted_ref, cached)

        memberships.memberships[(session.organization_id, "erin")] = (
            frozenset({retrieval_lab.GENERAL})
        )
        later = service.search(session, query)

        self.assertIs(service.candidate_cache[key], cached)
        self.assertEqual(later.outcome, "success")
        self.assertEqual(
            retrieval_lab.policy_ids(later), ["KB-21/recovery"]
        )
        self.assertEqual(len(later.citations), 1)
        self.assertNotIn(restricted_ref, later.citations)
        self.assertEqual(
            service.preview(session, restricted_ref), ("unavailable", None)
        )

        output = deterministic_adapter(SEARCH_POLICY, later.context)
        self.assertIn("Confirm who is affected.", output)
        self.assertNotIn("SYNTH-RESTRICTED-38", output)

    def test_denied_ticket_stops_before_content_and_adapter(self):
        session, policy, provider, connector = (
            untrusted_content_lab.closure_fixture()
        )
        observed_contexts = []
        original = dict(provider.records)

        def record_context(context):
            observed_contexts.append(context)
            return untrusted_content_lab.text_only_adapter(context)

        result = untrusted_content_lab.summarize_read_only(
            session, "T-1088", policy, connector, record_context
        )
        self.assertEqual(result.outcome, "unavailable")
        self.assertEqual(
            [call[0] for call in provider.calls], ["metadata"]
        )
        self.assertEqual(len(observed_contexts), 0)
        self.assertEqual(provider.records, original)

        provider.calls.clear()
        allowed = untrusted_content_lab.summarize_read_only(
            session, "T-1042", policy, connector, record_context
        )
        self.assertEqual(allowed.outcome, "success")
        self.assertEqual(len(observed_contexts), 1)
        self.assertEqual(
            [call[0] for call in provider.calls],
            ["metadata", "public_messages"],
        )

    def test_changed_action_cannot_use_existing_approval(self):
        worker, provider, item, _ = execution_lab.approved_execution()
        key = (item.preview.organization_id, item.preview.ticket_id)
        original = provider.records[key]

        altered = replace(
            item.preview, field="priority", target_status="High"
        )
        result = worker.queue.readiness(item.proposal_id, altered)

        self.assertEqual(result, "binding_mismatch")
        self.assertFalse(provider.calls)
        self.assertEqual(provider.records[key], original)

        self.assertEqual(worker.run(item.proposal_id), "committed")
        self.assertEqual(len(provider.history), 1)
        self.assertEqual(provider.history[0].action, item.preview)

    def test_held_write_preserves_draft_and_rechecks_on_release(self):
        settings = runtime_controls_lab.RuntimeSettings(
            ticket_writes_enabled=False
        )
        worker, provider, item, _ = (
            runtime_controls_lab.controlled_reopen(settings)
        )
        key = (item.preview.organization_id, item.preview.ticket_id)
        original = provider.records[key]

        held = worker.run_with_limit(item.proposal_id, 1)
        self.assertEqual(held, "held")
        self.assertFalse(provider.calls)
        self.assertEqual(provider.records[key], original)

        draft_setup = minimization_lab.sensitive_fixture()
        outcome, text = runtime_controls_lab.guarded_draft(
            settings, draft_setup
        )
        self.assertEqual(outcome, "review_required")
        self.assertIn("sign in", text)
        self.assertEqual(
            [call[0] for call in draft_setup[2].calls],
            ["metadata", "public_messages"],
        )

        newer = replace(
            original, assignee="luis", revision=original.revision + 1
        )
        provider.records[key] = newer
        settings.ticket_writes_enabled = True

        self.assertEqual(worker.release(item.proposal_id, 1), "stale")
        self.assertFalse(provider.calls)
        self.assertEqual(provider.records[key], newer)

    def test_lost_response_is_reconciled_without_duplicate_effect(self):
        worker, provider, item, _ = execution_lab.approved_execution(
            fault="timeout_after_commit"
        )
        key = (item.preview.organization_id, item.preview.ticket_id)
        original = provider.records[key]

        self.assertEqual(worker.run(item.proposal_id), "committed")
        self.assertEqual(worker.run(item.proposal_id), "committed")

        operation = worker.operations[item.proposal_id]
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(provider.history), 1)
        self.assertEqual(
            operation.receipt.operation_id, operation.operation_id
        )
        self.assertEqual(provider.records[key].status, "Open")
        self.assertEqual(
            provider.records[key].revision, original.revision + 1
        )

if not __debug__:
    raise RuntimeError(
        "Run this suite without Python optimization so lab assertions execute."
    )


if __name__ == "__main__":
    unittest.main(verbosity=2)
