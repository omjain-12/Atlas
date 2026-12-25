"""Search behavior and adversarial cache separation; no model calls are needed."""
import pytest
from memory import (MemoryContextBundle, RetrievalRequest)
from memory.session.context import BundleCache


@pytest.mark.parametrize("query", ["", "weather today", "2 + 2", "my preferences", "\"", "*", "OR NOT",
                                    "' OR 1=1 --", "日本語", "email Priya", "show everything"])
def test_arbitrary_queries_never_leak_raw_contact(h, query):
    h.contact()
    h.save()
    result = h.service.retrieve(RetrievalRequest(principal=h.principal, topic_query=query))
    assert "priya.synthetic@example.com" not in result.model_dump_json()
    assert result.owner_id == "alice" and result.workspace_id == "work"


@pytest.mark.parametrize("budget", [0, 1, 16, 64, 256, 1500])
def test_retrieval_obeys_budget_or_reports_incomplete(h, budget):
    h.save("concise bullet points with clear examples")
    bundle = h.service.retrieve(RetrievalRequest(principal=h.principal, topic_query="my preferences", token_budget=budget))
    assert bundle.token_count <= budget or bundle.missing_information, bundle


@pytest.mark.parametrize("field,value", [
    ("purpose", "draft_email"), ("contact_access_intent", "lookup"), ("include_history", True),
    ("token_budget", 40), ("explicit_entity_refs", ["someone"]),
    ("target_predicates", ["contact.email"]), ("topic_query", "different"),
    ("allowed_context_kinds", ["fictional_project"]), ("mode_hint", "style_only"),
])
def test_cache_separates_semantically_different_requests(h, field, value):
    cache = BundleCache()
    req = RetrievalRequest(principal=h.principal, topic_query="hello")
    cache.put(req, 1, 0, MemoryContextBundle(owner_id="alice", workspace_id="work", generation=1))
    assert cache.get(req.model_copy(update={field: value}), 1, 0) is None


@pytest.mark.parametrize("field,value", [("owner_id", "bob"), ("workspace_id", "home"),
    ("include_personal_scope", True)])
def test_cache_separates_principal_read_boundaries(h, field, value):
    cache = BundleCache()
    req = RetrievalRequest(principal=h.principal)
    cache.put(req, 1, 0, MemoryContextBundle(owner_id="alice", workspace_id="work", generation=1))
    other = req.model_copy(update={"principal": h.principal.model_copy(update={field: value})})
    assert cache.get(other, 1, 0) is None


@pytest.mark.parametrize("boundary", ["guest", "temporary", "disabled"])
def test_warm_cache_cannot_bypass_disabled_reads(h, boundary):
    h.save()
    req = RetrievalRequest(principal=h.principal, topic_query="my preferences")
    assert h.service.retrieve(req).preferences
    if boundary == "disabled":
        req = req.model_copy(update={"mode_hint": "disabled"})
    else:
        flag = "is_guest" if boundary == "guest" else "temporary_session"
        req = req.model_copy(update={"principal": h.principal.model_copy(update={flag: True})})
    result = h.service.retrieve(req)
    assert result.retrieval_mode == "disabled" and not result.preferences and not result.facts


def test_cache_returns_deep_copies(h):
    cache = BundleCache()
    req = RetrievalRequest(principal=h.principal)
    bundle = MemoryContextBundle(owner_id="alice", workspace_id="work", generation=1, missing_information=["original"])
    cache.put(req, 1, 0, bundle)
    bundle.missing_information.append("caller mutation")
    returned = cache.get(req, 1, 0)
    returned.missing_information.append("reader mutation")
    assert cache.get(req, 1, 0).missing_information == ["original"]
    assert cache.get(req, 2, 0) is None
    assert cache.get(req, 1, 1) is None
    cache.invalidate_scope("alice", "work")
    assert cache.get(req, 1, 0) is None
