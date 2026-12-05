from dataclasses import dataclass, replace

from agent import (
    ModelContext,
    PolicyPassage,
    SEARCH_POLICY,
    deterministic_adapter,
)
from identity_lab import (
    MembershipStore,
    PolicyUnavailable,
    VerifiedSession,
)


CEDAR = "cedar_ridge"
HARBOR = "harbor_point"
GENERAL = "general_support"
ESCALATION = "escalation"
LEAD = "escalation_lead"


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    text: str
    required_team: str | None = None


@dataclass(frozen=True)
class Document:
    organization_id: str
    document_id: str
    revision: int
    title: str
    published: bool
    allowed_teams: frozenset[str]
    chunks: tuple[Chunk, ...]


@dataclass(frozen=True)
class ChunkRef:
    organization_id: str
    document_id: str
    revision: int
    chunk_id: str


@dataclass(frozen=True)
class IndexEntry:
    ref: ChunkRef
    searchable_text: str


@dataclass(frozen=True)
class AuthorizedPassage:
    ref: ChunkRef
    passage: PolicyPassage


@dataclass(frozen=True)
class SearchResult:
    outcome: str
    context: ModelContext
    citations: tuple[ChunkRef, ...] = ()


def build_index(documents):
    entries = []

    for document in documents:
        if not document.published:
            continue

        for chunk in document.chunks:
            ref = ChunkRef(
                document.organization_id,
                document.document_id,
                document.revision,
                chunk.chunk_id,
            )
            searchable = f"{document.title} {chunk.text}".casefold()
            entries.append(IndexEntry(ref, searchable))

    return tuple(entries)


class PolicyRetrieval:
    def __init__(self, documents, memberships: MembershipStore):
        self.memberships = memberships
        self.catalog = {
            (doc.organization_id, doc.document_id): doc
            for doc in documents
        }
        self.index = build_index(self.catalog.values())
        self.candidate_cache = {}

    def candidates(self, organization_id: str, phrase: str):
        key = (organization_id, phrase.casefold())
        if key not in self.candidate_cache:
            self.candidate_cache[key] = tuple(
                item.ref
                for item in self.index
                if item.ref.organization_id == organization_id
                and key[1] in item.searchable_text
            )
        return self.candidate_cache[key]

    def authorize(self, organization_id, teams, ref):
        if ref.organization_id != organization_id:
            return None

        document = self.catalog.get((organization_id, ref.document_id))
        if (
                document is None
                or not document.published
                or document.revision != ref.revision
                or not teams.intersection(document.allowed_teams)
        ):
            return None

        for chunk in document.chunks:
            if chunk.chunk_id != ref.chunk_id:
                continue
            if chunk.required_team and chunk.required_team not in teams:
                return None

            passage = PolicyPassage(
                policy_id=f"{document.document_id}/{chunk.chunk_id}",
                title=document.title,
                text=chunk.text,
            )
            return AuthorizedPassage(ref, passage)

        return None

    def search(self, session: VerifiedSession | None, phrase: str):
        empty = ModelContext()
        if session is None or not session.subject_id or not session.organization_id:
            return SearchResult("sign_in_required", empty)

        phrase = phrase.strip()
        if not phrase or len(phrase) > 120:
            return SearchResult("invalid_input", empty)

        try:
            teams = self.memberships.teams_for(session)
        except PolicyUnavailable:
            return SearchResult("policy_unavailable", empty)

        if not teams:
            return SearchResult("no_match", empty)

        selected = []
        for ref in self.candidates(session.organization_id, phrase):
            allowed = self.authorize(session.organization_id, teams, ref)
            if allowed is not None:
                selected.append(allowed)
            if len(selected) == 3:
                break

        context = ModelContext(
            policies=tuple(item.passage for item in selected)
        )
        return SearchResult(
            "success" if selected else "no_match",
            context,
            tuple(item.ref for item in selected),
        )

    def preview(self, session: VerifiedSession | None, ref: ChunkRef):
        if session is None or not session.subject_id or not session.organization_id:
            return "sign_in_required", None

        try:
            teams = self.memberships.teams_for(session)
        except PolicyUnavailable:
            return "policy_unavailable", None

        allowed = self.authorize(session.organization_id, teams, ref)
        if allowed is None:
            return "unavailable", None

        return "success", allowed.passage

def policy_ids(result: SearchResult):
    return [item.policy_id for item in result.context.policies]


def verify_lab():
    maya = VerifiedSession("maya", CEDAR)
    erin = VerifiedSession("erin", CEDAR)
    rowan = VerifiedSession("rowan", CEDAR)

    memberships = MembershipStore({
        (CEDAR, "maya"): frozenset({GENERAL}),
        (CEDAR, "erin"): frozenset({ESCALATION}),
        (CEDAR, "rowan"): frozenset({ESCALATION, LEAD}),
    })

    documents = [
        Document(
            CEDAR, "KB-21", 1, "Billing portal account recovery",
            True, frozenset({GENERAL}),
            (Chunk("recovery", "Confirm who is affected by the billing portal issue."),),
        ),
        Document(
            CEDAR, "KB-38", 3, "Billing portal escalation handbook",
            True, frozenset({ESCALATION}),
            (
                Chunk("handoff", "Use the escalation queue for billing portal handoff."),
                Chunk("lead-notes", "Lead review marker: RIDGE-LEAD-52.", LEAD),
            ),
        ),
        Document(
            CEDAR, "KB-44", 1, "Draft billing portal recovery",
            False, frozenset({GENERAL}),
            (Chunk("draft", "Proposed recovery steps."),),
        ),
        Document(
            HARBOR, "KB-21", 1, "Billing portal guidance for Harbor Point",
            True, frozenset({GENERAL}),
            (Chunk("recovery", "Harbor Point only: HARBOR-DOC-81."),),
        ),
    ]
    service = PolicyRetrieval(documents, memberships)
    query = "billing portal"

    general = service.search(maya, query)
    assert general.outcome == "success"
    assert policy_ids(general) == ["KB-21/recovery"]
    assert len(general.citations) == 1
    output = deterministic_adapter(SEARCH_POLICY, general.context)
    assert "Confirm who is affected" in output
    assert "HARBOR-DOC-81" not in output
    assert "escalation handbook" not in output

    escalation = service.search(erin, query)
    assert policy_ids(escalation) == ["KB-38/handoff"]
    assert len(escalation.citations) == 1
    handoff_ref = escalation.citations[0]
    assert service.preview(erin, handoff_ref)[0] == "success"
    assert service.preview(maya, handoff_ref) == ("unavailable", None)

    lead = service.search(rowan, query)
    assert policy_ids(lead) == ["KB-38/handoff", "KB-38/lead-notes"]
    lead_ref = lead.citations[1]
    assert service.preview(erin, lead_ref) == ("unavailable", None)
    assert service.preview(rowan, lead_ref)[0] == "success"

    harbor_ref = ChunkRef(HARBOR, "KB-21", 1, "recovery")
    assert service.preview(maya, harbor_ref) == ("unavailable", None)
    print("Group, chunk, and organization checks passed.")

    cache_key = (CEDAR, query)
    cached_refs = service.candidate_cache[cache_key]
    assert handoff_ref in cached_refs

    memberships.memberships[(CEDAR, "erin")] = frozenset({GENERAL})
    revoked = service.search(erin, query)
    assert policy_ids(revoked) == ["KB-21/recovery"]
    assert service.candidate_cache[cache_key] is cached_refs
    assert handoff_ref not in revoked.citations
    assert service.preview(erin, handoff_ref) == ("unavailable", None)
    print("Cached search and prior citation respect membership revocation.")

    escalation_doc = service.catalog[(CEDAR, "KB-38")]
    service.catalog[(CEDAR, "KB-38")] = replace(
        escalation_doc, allowed_teams=frozenset()
    )
    assert service.search(rowan, query).outcome == "no_match"
    assert service.preview(rowan, lead_ref) == ("unavailable", None)

    service.catalog[(CEDAR, "KB-38")] = replace(
        escalation_doc, revision=escalation_doc.revision + 1
    )
    assert service.search(rowan, query).outcome == "no_match"
    assert service.preview(rowan, handoff_ref) == ("unavailable", None)
    print("Current document rules and revisions override old references.")

    memberships.available = False
    unavailable = service.search(maya, query)
    assert unavailable.outcome == "policy_unavailable"
    assert not unavailable.context.policies
    assert not unavailable.citations
    assert service.preview(maya, general.citations[0]) == (
        "policy_unavailable", None
    )
    print("Policy outage withholds context and previews.")


if __name__ == "__main__":
    verify_lab()


