"""M1 cross-scope cache invalidation, TTL expiry, and M0 concurrency/tool-boundary regressions."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import pytest

from agent.agent_state import AgentState, AgentType, TaskStep
from agent.worker_adapter import WorkerAdapter
from browser_agent.tools.registry import BrowserToolRegistry
from memory import (
    CaptureRequest,
    ControlRequest,
    ExecutionGrantScope,
    ExtractionProposal,
    GrantRevokedError,
    MemoryContextBundle,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedAssertion,
    ProposedEntity,
    ProposedForget,
    RequiredSlot,
    RetrievalRequest,
    StepMemoryRequest,
    TemporalFilter,
)
from memory.models import ScopeViolationError
from memory.session.context import BundleCache


def test_cross_scope_personal_mutation_and_deletion_invalidate_work_cache(h):
    work_p = PrincipalScope(owner_id="alice", workspace_id="work", include_personal_scope=True)
    personal_p = PrincipalScope(owner_id="alice", workspace_id="personal")
    h.enable("alice", "personal")
    h.service.update_settings(work_p, MemorySettingsUpdate(
        memory_enabled=True, capture_enabled=True, retrieval_enabled=True, include_personal_scope=True
    ))

    # Save preference in personal workspace; retrieve from work workspace with include_personal_scope=True
    h.save("prefer concise bullet answers", predicate="preference.response_style", principal=personal_p, conversation_id="p1")
    req_work = RetrievalRequest(principal=work_p, purpose="planning", topic_query="my preferences")
    b1 = h.service.retrieve(req_work)
    assert any("concise" in p.rendered_claim for p in b1.preferences)
    assert "personal" in b1.scope_generations

    # Cache hit on identical request
    b2 = h.service.retrieve(req_work)
    assert b2.bundle_id == b1.bundle_id

    # Update inside personal workspace must invalidate combined work bundle cache!
    h.save("detailed step-by-step tables", predicate="preference.response_style", principal=personal_p, conversation_id="p2", message_pos=2)
    b3 = h.service.retrieve(req_work)
    assert b3.bundle_id != b1.bundle_id
    assert any("detailed" in p.rendered_claim for p in b3.preferences)

    # Deletion in personal workspace also invalidates work cache immediately
    mem_id = b3.preferences[0].memory_id
    h.service.process_controls(
        ControlRequest(
            principal=personal_p,
            conversation_id="p_del",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="item", target_memory_ids=[mem_id]),
        )
    )
    b4 = h.service.retrieve(req_work)
    assert b4.bundle_id != b3.bundle_id
    assert not any("detailed" in p.rendered_claim for p in b4.preferences)


def test_time_based_cache_ttl_and_record_expiration(h):
    # Save a temporary 120s-TTL memory, verify cache hit before expiry and automatic eviction after advance
    exp_iso = (h.clock.now.replace(microsecond=0)).isoformat()
    from datetime import timedelta

    exp_120 = (h.clock.now + timedelta(seconds=120)).isoformat()
    h.save(
        "release freeze ends tonight",
        predicate="skill.technical",
        conversation_id="exp1",
        assertion_options={"expires_at": exp_120},
    )
    req = RetrievalRequest(
        principal=h.principal,
        purpose="planning",
        topic_query="release freeze",
        raw_user_query="release freeze",
        lexical_query="release freeze",
    )
    b1 = h.service.retrieve(req)
    assert any("release freeze" in f.rendered_claim for f in b1.facts)

    # Within TTL (<60s): cache hit
    h.clock.advance(20)
    b2 = h.service.retrieve(req)
    assert b2.bundle_id == b1.bundle_id

    # Beyond cache TTL (>60s) & record expires_at (120s): cache misses and expired record is purged
    h.clock.advance(110)
    b3 = h.service.retrieve(req)
    assert b3.bundle_id != b1.bundle_id
    assert not any("release freeze" in f.rendered_claim for f in b3.facts)


def test_m1_cache_key_separates_rewrites_slots_temporal_and_generations(h):
    cache = BundleCache()
    base = RetrievalRequest(
        principal=h.principal,
        raw_user_query="Who was my manager in 2021?",
        lexical_query="manager 2021",
        semantic_query="past reporting manager",
        required_slots=[RequiredSlot(slot_name="mgr", predicate="relationship.reports_to")],
        temporal_filter=TemporalFilter(valid_at="2021-06-01", include_historical=True),
    )
    b = MemoryContextBundle(owner_id="alice", workspace_id="work", generation=1)
    scope_gens = {"work": (1, 0, 0), "personal": (1, 0, 0)}
    cache.put(
        base,
        1,
        0,
        b,
        effective_workspaces=["work", "personal"],
        scope_generations=scope_gens,
        policy_version=1,
        active_profile_id="prof_a",
        now_iso=h.clock(),
    )
    assert (
        cache.get(
            base,
            1,
            0,
            effective_workspaces=["work", "personal"],
            scope_generations=scope_gens,
            policy_version=1,
            active_profile_id="prof_a",
            now_iso=h.clock(),
        )
        is not None
    )
    # Different lexical rewrite
    assert cache.get(base.model_copy(update={"lexical_query": "boss 2021"}), 1, 0, effective_workspaces=["work", "personal"], scope_generations=scope_gens) is None
    # Different semantic query
    assert cache.get(base.model_copy(update={"semantic_query": "other semantic"}), 1, 0, effective_workspaces=["work", "personal"], scope_generations=scope_gens) is None
    # Different temporal filter
    assert cache.get(base.model_copy(update={"temporal_filter": TemporalFilter(valid_at="2022-06-01")}), 1, 0, effective_workspaces=["work", "personal"], scope_generations=scope_gens) is None
    # Personal scope search/mutation generation bump invalidates combined entry
    assert cache.get(base, 1, 0, effective_workspaces=["work", "personal"], scope_generations={"work": (1, 0, 0), "personal": (1, 0, 1)}) is None
    # Policy version & profile id separation
    assert cache.get(base, 1, 0, effective_workspaces=["work", "personal"], scope_generations=scope_gens, policy_version=2) is None
    assert cache.get(base, 1, 0, effective_workspaces=["work", "personal"], scope_generations=scope_gens, active_profile_id="prof_b") is None


def test_cross_scope_grant_revoked_when_personal_scope_disabled_or_deleted(h):
    work_p = PrincipalScope(owner_id="alice", workspace_id="work", include_personal_scope=True)
    personal_p = PrincipalScope(owner_id="alice", workspace_id="personal")
    h.enable("alice", "personal")
    h.service.update_settings(work_p, MemorySettingsUpdate(
        memory_enabled=True, capture_enabled=True, retrieval_enabled=True, include_personal_scope=True
    ))
    h.service.save_explicit_contact(
        personal_p, person_name="Priya", predicate="contact.email", value="priya.pers@example.com"
    )
    personal_item = next(i for i in h.items(personal_p) if i.predicate == "contact.email")

    grant = h.service.issue_grant(
        StepMemoryRequest(
            principal=work_p,
            task_id="t1",
            step_id="s1",
            plan_generation=1,
            purpose="draft_email",
            memory_refs=[(personal_item.memory_id, personal_item.revision)],
            allowed_fields=["contact.email"],
            target_account="work@example.com",
            target_origin="https://mail.example.com",
        )
    )
    assert "personal" in grant.allowed_workspaces

    # Valid resolve succeeds
    eph = h.service.resolve_grant(
        grant.grant_id,
        ExecutionGrantScope(
            owner_id="alice",
            workspace_id="work",
            task_id="t1",
            step_id="s1",
            plan_generation=1,
            current_account="work@example.com",
            current_origin="https://mail.example.com",
        ),
    )
    assert eph.contact_values[0]["value"] == "priya.pers@example.com"

    # Disabling include_personal_scope denies cross-scope resolution
    h.service.update_settings(work_p, MemorySettingsUpdate(include_personal_scope=False))
    with pytest.raises((GrantRevokedError, ScopeViolationError)):
        h.service.resolve_grant(
            grant.grant_id,
            ExecutionGrantScope(
                owner_id="alice",
                workspace_id="work",
                task_id="t1",
                step_id="s1",
                plan_generation=1,
                current_account="work@example.com",
                current_origin="https://mail.example.com",
            ),
        )


def test_retrieval_deadline_exceeded_marks_incomplete(h):
    h.save("Python", predicate="skill.technical")
    past_deadline = (h.clock.now.replace(year=2020)).isoformat()
    bun = h.service.retrieve(
        RetrievalRequest(
            principal=h.principal,
            purpose="planning",
            topic_query="Python",
            retrieval_deadline=past_deadline,
        )
    )
    assert bun.traversal_incomplete is True
    assert "retrieval_deadline_exceeded" in bun.incomplete_reasons


def test_concurrent_disjoint_writes_and_m0_tool_origin_recheck(h):
    # 1. Disjoint parallel captures should all commit cleanly without losing writes
    def _cap(i: int):
        return h.service.capture(
            CaptureRequest(
                principal=h.principal,
                conversation_id=f"c_par_{i}",
                message_pos=i + 1,
                source_text=f"Skill item {i}",
                precomputed_proposal=ExtractionProposal(
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="skill.technical",
                            value_text=f"Skill_{i}",
                            capture_mode="explicit",
                        )
                    ]
                ),
            )
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(pool.map(_cap, range(6)))
    assert all(r.status == "committed" for r in receipts), receipts
    saved_skills = {i.display_value for i in h.items() if i.predicate == "skill.technical"}
    assert saved_skills == {f"Skill_{i}" for i in range(6)}

    # 2. WorkerAdapter.revalidate_step_memory_grant must NOT fall back to step.target_origin when target_url is unparseable
    contact = h.contact()
    st = AgentState(memory_service=h.service, memory_principal=h.principal)
    step = TaskStep(
        id="s_nav",
        description="Compose email",
        agent_type=AgentType.BROWSER,
        requested_memory_refs=[(contact.memory_id, contact.revision)],
        memory_purpose="draft_email",
        allowed_memory_fields=["contact.email"],
        target_account="work@example.com",
        target_origin="https://mail.example.com",
    )
    WorkerAdapter.prepare_step_memory_grant(step, st)
    with pytest.raises(ScopeViolationError):
        WorkerAdapter.revalidate_step_memory_grant(
            step, st, operation="navigate", target_url="about:blank"
        )

    # 3. BrowserToolRegistry navigate checks target arguments["url"] even when page_url is about:blank
    checked = []

    class _FakePage:
        url = "about:blank"
        def set_default_timeout(self, ms):
            return None

    class _FakeSession:
        def get_active_page(self):
            return _FakePage()

    reg = BrowserToolRegistry(
        _FakeSession(),
        context={"memory_grant_recheck": lambda **kw: checked.append(kw)},
    )
    reg.definitions["navigate"].function = lambda **kw: {"navigated": kw.get("url")}
    res = reg.execute(SimpleNamespace(tool_name="navigate", arguments={"url": "https://mail.example.com"}))
    assert res.success is True
    assert checked and checked[0]["target_url"] == "https://mail.example.com"
