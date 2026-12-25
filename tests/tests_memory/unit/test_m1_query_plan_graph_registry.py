"""M1 unit and MainAgent integration tests for MemoryQueryPlan, SQL graph facade, and registry updates."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch
import pytest

from agent.agent import MainAgent
from agent.agent_state import AgentState, AgentStatus
from agent.llm import MainLLMEngine, MainLLMResponse, MainLLMResponseType
from agent.worker_adapter import WorkerAdapter
from memory import (
    CaptureRequest,
    ControlRequest,
    ExtractionProposal,
    InspectRequest,
    MemoryQueryPlan,
    MemoryService,
    MemorySettingsUpdate,
    OwnerSettings,
    PolicyRejectedError,
    PrincipalScope,
    ProposedAssertion,
    ProposedEntity,
    Qualifiers,
    RequiredSlot,
    RetrievalRequest,
    TemporalFilter,
)
from memory.extraction import build_extraction_prompt
from memory.graph import (
    MAX_GRAPH_DEPTH,
    resolve_entity,
    resolve_required_slots,
    traverse_relations,
)
from memory.longterm.schema import CURRENT_SCHEMA_VERSION
from memory.policy import validate_proposed_assertion, validate_qualifiers
from memory.retrieval_policy import build_effective_query_plan


class _FakeBrowserWorker:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def execute_task(self, objective: str, **kwargs: Any) -> Any:
        ctx = dict(kwargs.get("context") or {})
        recheck = ctx.get("memory_grant_recheck")
        if callable(recheck):
            recheck(
                operation="compose_draft",
                target_url="https://mail.example.com/inbox",
                target_account="work@acme.example",
            )
        self.calls.append({"objective": objective, "kwargs": kwargs})
        eph = ctx.get("ephemeral_step_context") or {}
        contacts = eph.get("contact_values") or []
        to_addr = contacts[0]["value"] if contacts else "none"
        return SimpleNamespace(
            status=SimpleNamespace(value="COMPLETED"),
            outcome=SimpleNamespace(
                objective_achieved=True,
                verification_level="VERIFIED",
                evidence=[f"Draft saved for {to_addr} without sending."],
                unmet_conditions=[],
            ),
            errors=[],
            execution_metadata=None,
            artifacts=[],
            summary=f"Saved unsent draft for {to_addr}.",
            answer=f"Draft saved for {to_addr}.",
        )


def _setup_service(tmp_path: Path, name: str = "m1_unit.sqlite3") -> tuple[MemoryService, PrincipalScope]:
    svc = MemoryService(db_path=tmp_path / name, owner_id="u_m1")
    p = PrincipalScope(owner_id="u_m1", workspace_id="work", include_personal_scope=True)
    svc.update_settings(
        p,
        MemorySettingsUpdate(
            memory_enabled=True,
            capture_enabled=True,
            retrieval_enabled=True,
            include_personal_scope=True,
        ),
    )
    return svc, p


def test_schema_remains_v1_and_reuses_canonical_tables(tmp_path: Path) -> None:
    svc, p = _setup_service(tmp_path, "schema.sqlite3")
    try:
        assert CURRENT_SCHEMA_VERSION == 5
        assert svc.store.capabilities.schema_version == 5
        with svc.store.read_connection() as con:
            tables = {
                r["name"]
                for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table';").fetchall()
            }
        assert "memories" in tables and "entities" in tables
        assert "memory_edges" not in tables  # No second authoritative edge table in M1
        assert "embedding_vectors" not in tables and "vec_memories" not in tables
    finally:
        svc.store.close()


def test_m1_registry_predicates_qualifiers_and_uuid_id_safety(tmp_path: Path) -> None:
    svc, p = _setup_service(tmp_path, "reg.sqlite3")
    try:
        # 1. Valid multi-episode education, conservative technical skills, and hobbies
        rcpt = svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_reg",
                message_pos=1,
                source_text=(
                    "I studied Computer Science at IIT Kharagpur and Robotics at ETH Zurich. "
                    "I use Python, Python 3, Java, and JavaScript, and enjoy hiking."
                ),
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[
                        ProposedEntity(temp_ref="u1", entity_type="organization", display_name="IIT Kharagpur"),
                        ProposedEntity(temp_ref="u2", entity_type="organization", display_name="ETH Zurich"),
                    ],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="university",  # alias -> education.institution
                            object_ref="u1",
                            qualifiers=Qualifiers(education_episode_id="ug_2018"),
                            capture_mode="explicit",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="degree",  # alias -> education.degree
                            value_text="B.Tech Computer Science",
                            qualifiers=Qualifiers(
                                education_episode_id="ug_2018",
                                organization_name="IIT Kharagpur",
                            ),
                            capture_mode="explicit",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="university",
                            object_ref="u2",
                            qualifiers=Qualifiers(education_episode_id="ms_2022"),
                            capture_mode="explicit",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="degree",
                            value_text="MSc Robotics",
                            qualifiers=Qualifiers(
                                education_episode_id="ms_2022",
                                organization_name="ETH Zurich",
                            ),
                            capture_mode="explicit",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="skill",  # alias -> skill.technical
                            value_text="Python",
                            capture_mode="explicit",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="skill.technical",
                            value_text="Python 3",
                            capture_mode="explicit",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="skill.technical",
                            value_text="Java",
                            capture_mode="explicit",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="skill.technical",
                            value_text="JavaScript",
                            capture_mode="explicit",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="hobby",  # alias -> hobby.interest
                            value_text="hiking",
                            qualifiers=Qualifiers(like_or_avoid="like"),
                            capture_mode="explicit",
                            evidence_kind="self_report",
                        ),
                    ],
                ),
            )
        )
        assert rcpt.status == "committed"
        assert len(rcpt.saved_ids) == 11  # 9 assertions + 2 entity person.name records
        items = svc.inspect(InspectRequest(principal=p, limit=50)).items
        skills = sorted(i.display_value for i in items if i.predicate == "skill.technical")
        assert skills == ["Java", "JavaScript", "Python", "Python 3"]
        degrees = sorted(i.display_value for i in items if i.predicate == "education.degree")
        assert degrees == ["B.Tech Computer Science", "MSc Robotics"]
        insts = sorted(i.display_value for i in items if i.predicate == "education.institution")
        assert insts == ["ETH Zurich", "IIT Kharagpur"]

        # 2. Rejected: invalid context_kind for education.institution ("general_reference")
        ok_ctx, _, code_ctx = validate_proposed_assertion(
            ProposedAssertion(
                subject_ref="self",
                context_kind="general_reference",
                predicate="education.institution",
                object_ref="u1",
                capture_mode="explicit",
            ),
            "self",
            "organization",
        )
        assert not ok_ctx and code_ctx == "invalid_context_kind"

        # 3. Rejected: restricted qualifier on unrelated predicate
        ok_q, err_q = validate_qualifiers("preference.units", Qualifiers(education_episode_id="ug"), "real_world")
        assert not ok_q and err_q == "invalid_qualifier_for_predicate"

        # 4. Rejected: contact literal smuggled inside organization_name qualifier, or email inside ID qualifier
        ok_ct, err_ct = validate_qualifiers(
            "relationship.reports_to",
            Qualifiers(organization_name="Call +1-555-867-5309"),
            "real_world",
        )
        assert not ok_ct and err_ct == "contact_must_use_contact_predicate"
        ok_id_email, err_id_email = validate_qualifiers(
            "relationship.reports_to",
            Qualifiers(organization_id="leak@example.com"),
            "real_world",
        )
        assert not ok_id_email and err_id_email == "contact_must_use_contact_predicate"

        # 5. Valid internal ID containing >=7 digits must NOT false-positive as a phone number
        ok_hex, err_hex = validate_qualifiers(
            "contact.email",
            Qualifiers(organization_id="ent_90418274a3f1", contact_label="work"),
            "real_world",
        )
        assert ok_hex and err_hex is None

        # 6. Ambiguous organization aliases are not silently merged on new captures
        svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_amb_org",
                message_pos=1,
                source_text="Acme Labs and Acme Holdings",
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[
                        ProposedEntity(temp_ref="o1", entity_type="organization", display_name="Acme Corp"),
                        ProposedEntity(temp_ref="o2", entity_type="organization", display_name="Acme Labs"),
                    ],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="o1", predicate="person.alias", value_text="Acme", capture_mode="explicit"
                        ),
                        ProposedAssertion(
                            subject_ref="o2", predicate="person.alias", value_text="Acme", capture_mode="explicit"
                        ),
                    ],
                ),
            )
        )
        amb_rcpt = svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_amb_org",
                message_pos=2,
                source_text="At Acme I report to Sam",
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[ProposedEntity(temp_ref="s", entity_type="person", display_name="Sam")],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="relationship.reports_to",
                            object_ref="s",
                            qualifiers=Qualifiers(organization_name="Acme"),
                            capture_mode="explicit",
                        )
                    ],
                ),
            )
        )
        assert "ambiguous_organization_reference" in amb_rcpt.rejected_codes
    finally:
        svc.store.close()


def test_query_plan_separation_advisory_hints_and_boss_contact_distinction(tmp_path: Path) -> None:
    svc, p = _setup_service(tmp_path, "qplan.sqlite3")
    try:
        svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_seed",
                message_pos=1,
                source_text="Maya Lin is my boss at Acme. Maya prefers concise summaries.",
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[
                        ProposedEntity(temp_ref="maya", entity_type="person", display_name="Maya Lin")
                    ],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="relationship.reports_to",
                            object_ref="maya",
                            qualifiers=Qualifiers(organization_name="Acme"),
                            capture_mode="explicit",
                        ),
                        ProposedAssertion(
                            subject_ref="maya",
                            predicate="contact.email",
                            value_text="maya.lin@acme.example",
                            qualifiers=Qualifiers(contact_label="work", organization_name="Acme"),
                            capture_mode="explicit",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="skill.technical",
                            value_text="Kubernetes",
                            capture_mode="explicit",
                        ),
                    ],
                ),
            )
        )

        settings = OwnerSettings(
            owner_id=p.owner_id,
            workspace_id=p.workspace_id,
            memory_enabled=True,
            capture_enabled=True,
            retrieval_enabled=True,
            include_personal_scope=True,
        )

        # Advisory mode_hint cannot escalate planning to inspect or contact
        p_esc_inspect = build_effective_query_plan(
            RetrievalRequest(
                principal=p,
                purpose="planning",
                topic_query="Who is my boss?",
                mode_hint="inspect",
            ),
            settings,
            readable_workspaces=["work"],
        )
        assert p_esc_inspect.effective_mode == "exact"

        p_esc_contact = build_effective_query_plan(
            RetrievalRequest(
                principal=p,
                purpose="planning",
                topic_query="Tell me about Maya Lin",
                mode_hint="contact",
                contact_access_intent="none",
            ),
            settings,
            readable_workspaces=["work"],
        )
        assert p_esc_contact.effective_mode != "contact"

        # Downgrading to style_only or disabled IS honored
        assert (
            build_effective_query_plan(
                RetrievalRequest(principal=p, topic_query="Maya Lin", mode_hint="style_only"),
                settings,
            ).effective_mode
            == "style_only"
        )
        assert (
            build_effective_query_plan(
                RetrievalRequest(principal=p, topic_query="Maya Lin", mode_hint="disabled"),
                settings,
            ).effective_mode
            == "disabled"
        )

        # Raw query vs lexical rewrite separation: lexical_query drives FTS while raw_user_query stays intact
        bun_lex = svc.retrieve(
            RetrievalRequest(
                principal=p,
                purpose="planning",
                raw_user_query="What container orchestration stack do I know?",
                lexical_query="Kubernetes",
                semantic_query="container orchestration technologies user knows",
                topic_query="What container orchestration stack do I know?",
            )
        )
        assert bun_lex.query_plan is not None
        assert bun_lex.query_plan.raw_user_query == "What container orchestration stack do I know?"
        assert bun_lex.query_plan.lexical_query == "Kubernetes"
        assert "container orchestration" in bun_lex.query_plan.semantic_query
        assert any("Kubernetes" in f.rendered_claim for f in bun_lex.facts)

        # "Who is my boss?" in WorkerAdapter MUST NOT enable contact disclosure
        st = AgentState(memory_service=svc, memory_principal=p)
        st.task.objective = "Who is my boss?"
        bun_who = WorkerAdapter.refresh_memory_bundle(st, "Who is my boss?")
        assert bun_who is not None
        assert bun_who.query_plan is not None
        assert bun_who.query_plan.contact_access_intent == "none"
        assert bun_who.retrieval_mode == "exact"
        assert bun_who.permitted_contact_refs == []
        assert any("Maya Lin" in f.rendered_claim for f in bun_who.facts)

        # "Draft an email to my boss" DOES enable contact disclosure + required_slots resolution
        st2 = AgentState(memory_service=svc, memory_principal=p)
        st2.task.objective = "Draft an email to my boss"
        bun_email = WorkerAdapter.refresh_memory_bundle(st2, "Draft an email to my boss")
        assert bun_email is not None
        assert bun_email.retrieval_mode == "contact"
        assert len(bun_email.permitted_contact_refs) == 1
        assert "recipient_contact" in bun_email.resolved_slots
        assert "maya.lin@acme.example" not in bun_email.model_dump_json()
    finally:
        svc.store.close()


def test_graph_facade_1_2_hop_temporal_filters_and_incomplete_limit(tmp_path: Path) -> None:
    svc, p = _setup_service(tmp_path, "graph.sqlite3")
    try:
        # Past manager at Acme (2020..2022) transitioned to Maya at Acme (2023..), plus two-hop chain Maya -> colleague_of Ethan
        svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="g1",
                message_pos=1,
                source_text="In 2020 I reported to Carl at Acme.",
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[ProposedEntity(temp_ref="carl", entity_type="person", display_name="Carl")],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="relationship.reports_to",
                            object_ref="carl",
                            qualifiers=Qualifiers(organization_name="Acme"),
                            valid_from="2020-01-01",
                            valid_to="2022-06-30",
                            capture_mode="explicit",
                        ),
                    ],
                ),
            )
        )
        svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="g2",
                message_pos=2,
                source_text="In 2023 at Acme I switched and report to Maya, who works with Ethan.",
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[
                        ProposedEntity(temp_ref="maya", entity_type="person", display_name="Maya"),
                        ProposedEntity(temp_ref="ethan", entity_type="person", display_name="Ethan"),
                    ],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="relationship.reports_to",
                            object_ref="maya",
                            qualifiers=Qualifiers(organization_name="Acme"),
                            valid_from="2023-01-01",
                            change_intent="life_transition",
                            capture_mode="explicit",
                        ),
                        ProposedAssertion(
                            subject_ref="maya",
                            predicate="relationship.colleague_of",
                            object_ref="ethan",
                            qualifiers=Qualifiers(organization_name="Acme"),
                            capture_mode="explicit",
                        ),
                        ProposedAssertion(
                            subject_ref="maya",
                            predicate="contact.email",
                            value_text="maya@acme.example",
                            qualifiers=Qualifiers(organization_name="Acme", contact_label="work"),
                            capture_mode="explicit",
                        ),
                    ],
                ),
            )
        )

        # Temporal filter valid_at=2021-06-01 with history returns ONLY Carl (historical)
        b_2021 = svc.retrieve(
            RetrievalRequest(
                principal=p,
                purpose="planning",
                topic_query="Who was my manager in 2021?",
                include_history=True,
                temporal_filter=TemporalFilter(valid_at="2021-06-01", include_historical=True),
            )
        )
        assert any("Carl" in f.rendered_claim and f.lifecycle == "historical" for f in b_2021.facts)
        assert not any("Maya" in f.rendered_claim for f in b_2021.facts)

        # Direct resolve_entity, resolve_required_slots, and 2-hop graph facade checks
        st_scope = svc.store.get_scope_state(p.owner_id, p.workspace_id)
        assert st_scope is not None
        with svc.store.read_connection() as con:
            ent_names = svc.store.load_entity_names_with_revs(con, p.owner_id, p.workspace_id)
            ctx_labels = svc.store.load_context_labels(con, p.owner_id, p.workspace_id)
            eres_maya = resolve_entity(
                con,
                p.owner_id,
                p.workspace_id,
                st_scope.self_entity_id,
                "Maya",
                organization_hint="Acme",
                ent_names=ent_names,
            )
            assert len(eres_maya.resolved_entity_ids) == 1

            splan = MemoryQueryPlan(
                principal=p,
                raw_user_query="Email my boss at Acme",
                required_slots=[
                    RequiredSlot(
                        slot_name="recipient_contact",
                        entity_ref="self",
                        predicate="relationship.reports_to",
                        organization_name="Acme",
                        contact_field="contact.email",
                    )
                ],
                contact_access_intent="draft_handoff",
                effective_mode="contact",
            )
            unauth_slots = resolve_required_slots(
                con,
                p.owner_id,
                p.workspace_id,
                st_scope.self_entity_id,
                splan,
                now_iso=svc.clock(),
                ent_names=ent_names,
                ctx_labels=ctx_labels,
                contact_authorized=False,
            )
            assert "recipient_contact" in unauth_slots.missing_slots

            auth_slots = resolve_required_slots(
                con,
                p.owner_id,
                p.workspace_id,
                st_scope.self_entity_id,
                splan,
                now_iso=svc.clock(),
                ent_names=ent_names,
                ctx_labels=ctx_labels,
                contact_authorized=True,
            )
            assert "recipient_contact" in auth_slots.resolved_slots
            assert auth_slots.contact_records[0].value_text == "maya@acme.example"

            trav = traverse_relations(
                con,
                p.owner_id,
                p.workspace_id,
                st_scope.self_entity_id,
                {st_scope.self_entity_id},
                allowed_context_kinds=("real_world", "general_reference"),
                lifecycles=("current",),
                now_iso=svc.clock(),
                ent_names=ent_names,
                ctx_labels=ctx_labels,
            )
            assert any(rp.hop_count == 1 and rp.predicate == "relationship.reports_to" for rp in trav.paths)
            hop2 = [rp for rp in trav.paths if rp.hop_count == 2]
            assert hop2 and len(hop2[0].hop_edges) == 2
            assert hop2[0].hop_edges[0]["direction"] == "outgoing"
            assert any("Ethan" in c for c in hop2[0].evidence_claims)

            # Edge limit truncation marks traversal_incomplete and refuses target selection
            trunc = traverse_relations(
                con,
                p.owner_id,
                p.workspace_id,
                st_scope.self_entity_id,
                {st_scope.self_entity_id},
                allowed_context_kinds=("real_world", "general_reference"),
                lifecycles=("current", "historical"),
                now_iso=svc.clock(),
                ent_names=ent_names,
                ctx_labels=ctx_labels,
                max_edges_per_hop=1,
            )
            assert trunc.traversal_incomplete is True
            assert trunc.target_entity_ids == []
            assert any("traversal_incomplete" in r for r in trunc.incomplete_reasons)

            # Depth > MAX_GRAPH_DEPTH reports incomplete without uncapped expansion
            deep = traverse_relations(
                con,
                p.owner_id,
                p.workspace_id,
                st_scope.self_entity_id,
                {st_scope.self_entity_id},
                allowed_context_kinds=("real_world",),
                lifecycles=("current",),
                now_iso=svc.clock(),
                ent_names=ent_names,
                ctx_labels=ctx_labels,
                max_depth=MAX_GRAPH_DEPTH + 2,
            )
            assert deep.traversal_incomplete is True
    finally:
        svc.store.close()


def test_main_agent_e2e_multi_manager_clarification_override_history_and_replan(tmp_path: Path) -> None:
    """E2E: multi-manager ambiguity pauses cleanly, current-turn override resolves Acme boss, history works."""
    svc, p = _setup_service(tmp_path, "e2e_m1.sqlite3")
    try:
        # Two managers at different orgs (OldCo historical + Two current: Acme and Beta) + ambiguous colleague Jordan
        svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="seed_hist",
                message_pos=1,
                source_text="In 2021 at OldCo I reported to Elena.",
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[ProposedEntity(temp_ref="elena", entity_type="person", display_name="Elena")],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="relationship.reports_to",
                            object_ref="elena",
                            qualifiers=Qualifiers(organization_name="OldCo"),
                            valid_from="2021-01-01",
                            valid_to="2022-01-01",
                            capture_mode="explicit",
                        )
                    ],
                ),
            )
        )
        svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="seed_cur",
                message_pos=2,
                source_text="I now report to Maya at Acme and Priya at Beta.",
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[
                        ProposedEntity(temp_ref="maya", entity_type="person", display_name="Maya"),
                        ProposedEntity(temp_ref="priya", entity_type="person", display_name="Priya"),
                    ],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="relationship.reports_to",
                            object_ref="maya",
                            qualifiers=Qualifiers(organization_name="Acme"),
                            change_intent="life_transition",
                            capture_mode="explicit",
                        ),
                        ProposedAssertion(
                            subject_ref="maya",
                            predicate="contact.email",
                            value_text="maya@acme.example",
                            qualifiers=Qualifiers(organization_name="Acme", contact_label="work"),
                            capture_mode="explicit",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="relationship.reports_to",
                            object_ref="priya",
                            qualifiers=Qualifiers(organization_name="Beta"),
                            capture_mode="explicit",
                        ),
                        ProposedAssertion(
                            subject_ref="priya",
                            predicate="contact.email",
                            value_text="priya@beta.example",
                            qualifiers=Qualifiers(organization_name="Beta", contact_label="work"),
                            capture_mode="explicit",
                        ),
                    ],
                ),
            )
        )

        # Find Maya email ref
        items = svc.inspect(InspectRequest(principal=p)).items
        maya_email = next(i for i in items if i.predicate == "contact.email" and "acme" in i.display_value)

        browser = _FakeBrowserWorker()
        agent = MainAgent(browser_agent=browser, memory_service=svc, principal=p)
        replan_once = {"done": False}

        def fake_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
            if response_type == MainLLMResponseType.TASK_INTERPRETATION:
                if "Acme instead" in prompt:
                    return MainLLMResponse(
                        type=MainLLMResponseType.TASK_INTERPRETATION,
                        data={"intent": "MODIFICATION", "updated_objective": "Draft email to my Acme boss"},
                    )
                if "former manager" in prompt:
                    return MainLLMResponse(
                        type=MainLLMResponseType.TASK_INTERPRETATION,
                        data={"intent": "CONTINUATION"},
                    )
                return MainLLMResponse(type=MainLLMResponseType.TASK_INTERPRETATION, data={"intent": "NEW_TASK"})
            if response_type == MainLLMResponseType.HUMAN_INTERPRETATION:
                return MainLLMResponse(
                    type=MainLLMResponseType.HUMAN_INTERPRETATION,
                    data={"action": "NEW_TASK", "message": "Use Acme instead"},
                )
            if response_type == MainLLMResponseType.PLAN:
                assert "maya@acme.example" not in prompt
                assert "priya@beta.example" not in prompt
                step_id = "s_hist" if "former manager" in prompt else "s_draft"
                return MainLLMResponse(
                    type=MainLLMResponseType.PLAN,
                    data={
                        "needs_clarification": False,
                        "steps": [
                            {
                                "id": step_id,
                                "description": "Compose unsent email draft",
                                "agent_type": "BROWSER",
                                "dependencies": [],
                                "expected_outcome": "Saved draft",
                                "requires_gui": True,
                                "requested_memory_refs": [[maya_email.memory_id, maya_email.revision]],
                                "memory_purpose": "draft_email",
                                "target_account": "work@acme.example",
                                "target_origin": "https://mail.example.com",
                            }
                        ],
                    },
                )
            if response_type == MainLLMResponseType.EVALUATION:
                if not replan_once["done"]:
                    replan_once["done"] = True
                    return MainLLMResponse(
                        type=MainLLMResponseType.EVALUATION,
                        data={"step_succeeded": False, "needs_replanning": True, "replan_reason": "Retry draft step"},
                    )
                return MainLLMResponse(
                    type=MainLLMResponseType.EVALUATION,
                    data={"step_succeeded": True, "summary": "Draft saved cleanly."},
                )
            if response_type == MainLLMResponseType.VERIFICATION:
                return MainLLMResponse(
                    type=MainLLMResponseType.VERIFICATION,
                    data={"objective_achieved": True, "answer": "Saved draft without sending.", "evidence": ["s_draft"]},
                )
            return MainLLMResponse(type=response_type, data={})

        with patch.object(MainLLMEngine, "decide", side_effect=fake_decide), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"
        ):
            # 1. Ambiguous request ("Draft an email to my boss") pauses BEFORE picking either manager
            r_amb = agent.run("Draft an email to my boss; don't send it.")
            assert r_amb.status == AgentStatus.WAITING_FOR_HUMAN
            assert browser.calls == []
            assert "Multiple current manager" in (r_amb.summary or "") or agent.get_state().ephemeral_memory_bundle.conflicts

            # 2. Current-turn override clarifies "Acme instead" -> narrows to Maya, hits 1 replan keeping plan, succeeds (1st fail + 2nd attempt = 2 calls)
            r_ok = agent.run("Draft an email to my Acme boss instead; don't send it.")
            assert r_ok.status == AgentStatus.COMPLETED
            assert replan_once["done"] is True
            assert len(browser.calls) == 2
            assert agent.get_state().active_memory_query_plan is not None
            assert agent.get_state().active_memory_query_plan.contact_access_intent == "draft_handoff"

            # 3. Continuation asking for former manager triggers historical retrieval (Elena at OldCo)
            r_hist = agent.run("Also mention who my former manager was.")
            assert r_hist.status == AgentStatus.COMPLETED, (r_hist.errors, r_hist.summary)
            bun_hist = agent.get_state().ephemeral_memory_bundle
            assert bun_hist is not None and bun_hist.query_plan is not None
            assert bun_hist.query_plan.history_requested is True
            assert any("Elena" in f.rendered_claim for f in bun_hist.facts)
    finally:
        svc.store.close()


def test_entity_ref_prompt_split_and_safe_value_text_normalization(tmp_path: Path) -> None:
    svc, p = _setup_service(tmp_path, "entity_norm.sqlite3")
    try:
        # 1. Extraction prompt separates scalar vs entity_ref predicates cleanly
        prompt = build_extraction_prompt(
            "I study at IIT Kharagpur", [], [], [], svc.clock()
        )
        assert "Allowed entity-reference predicates" in prompt
        assert "education.institution -> allowed object entity_type: ['organization', 'business', 'other']" in prompt

        # 2. Strict policy validator still rejects raw un-normalized entity_ref without object_ref
        ok_raw, _, err_raw = validate_proposed_assertion(
            ProposedAssertion(
                subject_ref="self",
                predicate="education.institution",
                value_text="IIT Kharagpur",
                object_ref=None,
                capture_mode="explicit",
            ),
            "self",
            None,
        )
        assert not ok_raw and err_raw == "invalid_entity_ref_shape"

        # 3. Safe capture fallback resolves/creates organization entities cleanly and avoids duplicate entities
        rcpt1 = svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_norm",
                message_pos=1,
                source_text="I am studying at IIT Kharagpur and intern at Acme Corp.",
                precomputed_proposal=ExtractionProposal(
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="education.institution",
                            value_text="IIT Kharagpur",
                            object_ref=None,
                            source_quote="studying at IIT Kharagpur",
                            capture_mode="explicit",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="employment.organization",
                            value_text="Acme Corp",
                            object_ref=None,
                            source_quote="intern at Acme Corp",
                            capture_mode="explicit",
                        ),
                    ]
                ),
            )
        )
        assert rcpt1.status == "committed" and len(rcpt1.saved_ids) >= 2
        items = svc.inspect(InspectRequest(principal=p)).items
        assert any(i.predicate == "education.institution" and i.display_value == "IIT Kharagpur" for i in items)
        assert any(i.predicate == "employment.organization" and i.display_value == "Acme Corp" for i in items)

        # Repeating same claim corroborates rather than duplicating
        rcpt2 = svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_norm",
                message_pos=2,
                source_text="I study at IIT Kharagpur.",
                precomputed_proposal=ExtractionProposal(
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="education.institution",
                            value_text="IIT Kharagpur",
                            object_ref=None,
                            source_quote="IIT Kharagpur",
                            capture_mode="explicit",
                        )
                    ]
                ),
            )
        )
        assert len(rcpt2.corroborated_ids) == 1 and not rcpt2.saved_ids

        # 4. Person targets refuse creating phantom people when 0 match, and refuse merging when >1 match
        rcpt_missing_person = svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_norm",
                message_pos=3,
                source_text="My boss is Unknown Person.",
                precomputed_proposal=ExtractionProposal(
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="relationship.reports_to",
                            value_text="Unknown Person",
                            object_ref=None,
                            source_quote="Unknown Person",
                            capture_mode="explicit",
                        )
                    ]
                ),
            )
        )
        assert "unresolved_object_entity" in rcpt_missing_person.rejected_codes

        svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_norm",
                message_pos=4,
                source_text="Priya at Acme and Priya at Beta",
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[
                        ProposedEntity(temp_ref="pa", entity_type="person", display_name="Priya"),
                        ProposedEntity(temp_ref="pb", entity_type="person", display_name="Priya"),
                    ],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="pa", predicate="employment.organization", value_text="Acme Corp", capture_mode="explicit"
                        ),
                        ProposedAssertion(
                            subject_ref="pb", predicate="employment.organization", value_text="Beta Labs", capture_mode="explicit"
                        ),
                    ],
                ),
            )
        )
        rcpt_ambig_person = svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_norm",
                message_pos=5,
                source_text="My boss is Priya.",
                precomputed_proposal=ExtractionProposal(
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="relationship.reports_to",
                            value_text="Priya",
                            object_ref=None,
                            source_quote="Priya",
                            capture_mode="explicit",
                        )
                    ]
                ),
            )
        )
        assert "ambiguous_entity_reference" in rcpt_ambig_person.rejected_codes

        # Disallowed contact/secret strings cannot sneak into entity names via value_text fallback
        rcpt_bad = svc.capture(
            CaptureRequest(
                principal=p,
                conversation_id="c_norm",
                message_pos=6,
                source_text="I study at leak@example.com.",
                precomputed_proposal=ExtractionProposal(
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="education.institution",
                            value_text="leak@example.com",
                            object_ref=None,
                            source_quote="leak@example.com",
                            capture_mode="explicit",
                        )
                    ]
                ),
            )
        )
        assert "contact_must_use_contact_predicate" in rcpt_bad.rejected_codes
    finally:
        svc.store.close()


def test_inline_hitl_multi_turn_message_pos_and_standalone_save_memory(tmp_path: Path) -> None:
    """Inline HITL replies allocate unique message_pos values and handle pure memory saves without task loops."""
    class _ChattyMemoryLLM:
        def extract_proposals(self, user_message, recent_turns, active_rules, known_entity_names, source_time):
            low = user_message.lower()
            if "om jain" in low:
                return (
                    ExtractionProposal(
                        has_task_component=False,
                        proposed_assertions=[
                            ProposedAssertion(
                                subject_ref="self",
                                predicate="person.name",
                                value_text="Om Jain",
                                source_quote="My name is Om Jain",
                            ),
                            ProposedAssertion(
                                subject_ref="self",
                                predicate="location.birth_city",
                                value_text="Chhindwara",
                                source_quote="from Chhindwara",
                            ),
                        ],
                    ),
                    20,
                )
            if "iit kharagpur" in low:
                return (
                    ExtractionProposal(
                        has_task_component=False,
                        proposed_assertions=[
                            ProposedAssertion(
                                subject_ref="self",
                                predicate="education.institution",
                                value_text="IIT Kharagpur",
                                object_ref=None,
                                source_quote="IIT Kharagpur",
                                capture_mode="explicit",
                            )
                        ],
                    ),
                    20,
                )
            return ExtractionProposal(has_task_component=False), 5

        def reconcile(self, user_message, proposal, snap):
            from memory.models import ReconcileOutput

            return ReconcileOutput(), 0

    assert WorkerAdapter.has_memory_task_execution_cue('save in your memory "I am studying in IIT Kharagpur college."') is False
    assert WorkerAdapter.has_memory_task_execution_cue("extract info from my cv and save in your memory") is True

    svc = MemoryService(db_path=tmp_path / "inline_seq.sqlite3", owner_id="u_om", llm=_ChattyMemoryLLM())
    p = PrincipalScope(owner_id="u_om", workspace_id="default", include_personal_scope=True)
    svc.update_settings(
        p,
        MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True),
    )

    replies = iter([
        "Wait, remind me where my hometown was",  # 1st inline PROVIDE_INPUT -> continues planning
        'save in your memory "I am studying in IIT Kharagpur college."',  # 2nd inline reply -> pure memory save!
    ])
    browser = _FakeBrowserWorker()
    agent = MainAgent(
        browser_agent=browser,
        memory_service=svc,
        principal=p,
        human_handler=lambda req: next(replies),
    )

    def fake_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.PLAN:
            return MainLLMResponse(
                type=MainLLMResponseType.PLAN,
                data={"needs_clarification": True, "clarification_question": "What would you like me to do?"},
            )
        if response_type == MainLLMResponseType.HUMAN_INTERPRETATION:
            return MainLLMResponse(
                type=MainLLMResponseType.HUMAN_INTERPRETATION,
                data={"action": "PROVIDE_INPUT", "message": "Tell me more"},
            )
        return MainLLMResponse(type=response_type, data={})

    try:
        with patch.object(MainLLMEngine, "decide", side_effect=fake_decide), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"
        ):
            # Turn 1 enters WAITING_FOR_HUMAN -> inline reply #1 goes through HUMAN_INTERPRETATION ->
            # inline reply #2 hits pure memory save with distinct message_pos and finishes COMPLETED cleanly!
            res = agent.run("hii")
            assert res.status == AgentStatus.COMPLETED
            assert "IIT Kharagpur" in res.answer

            # Next turn starting with Om Jain also commits with unique message_pos without already_ingested
            res2 = agent.run("My name is Om Jain and I am originally from Chhindwara.")
            assert res2.status == AgentStatus.COMPLETED
            assert "Om Jain" in res2.answer

        # Verify distinct monotonic message_pos entries in ingestion_ledger (no pos=2 collision)
        with svc.store.read_connection() as con:
            ledger_rows = con.execute(
                """
                SELECT message_pos, status FROM ingestion_ledger
                WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ?
                ORDER BY message_pos ASC;
                """,
                (p.owner_id, p.workspace_id, agent.get_state().session_id),
            ).fetchall()
        positions = [int(r["message_pos"]) for r in ledger_rows]
        assert positions == [1, 2, 3, 4], positions
        assert not any(
            "already_ingested" in (r.get("rejected_codes") or [])
            for r in res.memory_receipts + res2.memory_receipts
        )
        items = svc.inspect(InspectRequest(principal=p)).items
        assert any(i.predicate == "education.institution" and i.display_value == "IIT Kharagpur" for i in items)
        assert any(i.predicate == "person.name" and i.display_value == "Om Jain" for i in items)
        assert any(i.predicate == "location.birth_city" and i.display_value == "Chhindwara" for i in items)
    finally:
        svc.store.close()
