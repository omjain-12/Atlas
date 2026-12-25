"""Characterization and parity tests for Phase 2 Atlas rule packs."""

from __future__ import annotations

from agent.rulebook import (
    AgentScope,
    RulePhase,
    clear_compile_cache,
    compile_prompt,
    get_rulebook,
    reset_rulebook_cache,
)
from desktop_agent.prompts import DEFAULT_CONSTRAINTS, DEFAULT_INSTRUCTIONS


def test_all_five_packs_load_and_validate():
    reset_rulebook_cache()
    clear_compile_cache()
    rb = get_rulebook()
    pack_ids = [p.manifest.pack_id for p in rb.packs]
    assert pack_ids == ["core", "main", "browser", "desktop", "verification"]


def test_main_planning_vs_synthesis_vs_verification_scoping():
    plan = compile_prompt(AgentScope.MAIN, RulePhase.PLANNING)
    assert plan.pack_ids == ("core", "main")
    assert "CORE-001" in plan.rule_ids
    assert "MAIN-002" in plan.rule_ids
    assert "MAIN-005" in plan.rule_ids
    assert "MAIN-007" not in plan.rule_ids
    assert "VERIFY-001" not in plan.rule_ids
    assert "CANNOT see or click Chrome native OS right-click" in plan.system_text
    assert "create_excel_workbook" in plan.system_text
    assert "Move-Item -Force" in plan.system_text
    assert "requires_human_approval=false" in plan.system_text

    synth = compile_prompt(AgentScope.MAIN, RulePhase.SYNTHESIS)
    assert synth.pack_ids == ("core", "main")
    assert "MAIN-007" in synth.rule_ids
    assert "MAIN-002" not in synth.rule_ids
    assert "BROWSER-001" not in synth.rule_ids
    assert "DESKTOP-001" not in synth.rule_ids

    verify = compile_prompt(AgentScope.MAIN, RulePhase.VERIFICATION)
    assert verify.pack_ids == ("core", "main", "verification")
    assert "VERIFY-001" in verify.rule_ids
    assert "VERIFY-002" in verify.rule_ids
    assert "MAIN-002" not in verify.rule_ids
    assert "valid_format=false" in verify.system_text
    assert "__semantic_contract__" in verify.system_text

    eval_p = compile_prompt(AgentScope.MAIN, RulePhase.EVALUATION)
    assert eval_p.pack_ids == ("core", "main", "verification")
    assert "VERIFY-001" in eval_p.rule_ids
    assert "VERIFY-002" not in eval_p.rule_ids


def test_browser_pack_preserves_required_policies_and_isolates_desktop():
    browser = compile_prompt(AgentScope.BROWSER, RulePhase.EXECUTION, tools_spec="- navigate(url:str)")
    assert browser.pack_ids == ("core", "browser")
    for expected in (
        "Response JSON schema:",
        "OPTIONAL login popup",
        "MANDATORY",
        "Continue as guest",
        "Never ask the user to paste passwords",
        "download_url(url, filename)",
        "encrypted-tbn0.gstatic.com",
        "Do not retry the exact same URL",
        "Registered tools:\n- navigate(url:str)",
    ):
        assert expected in browser.system_text
    assert "create_excel_workbook" not in browser.system_text
    assert "DESKTOP-001" not in browser.rule_ids


def test_desktop_pack_preserves_defaults_and_isolates_browser():
    desktop = compile_prompt(AgentScope.DESKTOP, RulePhase.EXECUTION)
    assert desktop.pack_ids == ("core", "desktop")
    for item in (*DEFAULT_INSTRUCTIONS, *DEFAULT_CONSTRAINTS):
        assert desktop.system_text.count(item) == 1
    assert "Login policy:" in desktop.system_text
    assert "optional sign-in" in desktop.system_text
    assert "mandatory for the requested work" in desktop.system_text
    assert "Never ask for passwords" in desktop.system_text
    assert "BROWSER-001" not in desktop.rule_ids
    assert "download_url(url, filename)" not in desktop.system_text

    # All Desktop phases produce the exact same cache-stable static prefix
    for phase in (RulePhase.PLANNING, RulePhase.RECOVERY, RulePhase.VERIFICATION):
        other = compile_prompt(AgentScope.DESKTOP, phase)
        assert other.system_text == desktop.system_text
        assert other.cache_prefix_key == desktop.cache_prefix_key
