"""Unit tests for Atlas rulebook models, validation, trusted loading, and deterministic compilation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.rulebook import (
    AgentScope,
    RulebookLoadError,
    RulebookValidationError,
    RulePhase,
    clear_compile_cache,
    compile_prompt,
    get_rulebook,
    load_rulebook_from_root,
    reload_rulebook,
    reset_rulebook_cache,
)


def _write_valid_root(root: Path, *, version: str = "1.0.0", core_body: str = "- Always follow registered schemas.\n") -> None:
    (root / "packs").mkdir(parents=True, exist_ok=True)
    (root / "skills").mkdir(parents=True, exist_ok=True)
    registry = {
        "schema_version": 1,
        "rulebook_version": version,
        "packs": [
            {
                "pack_id": "core",
                "path": "packs/core.md",
                "order": 10,
                "agent_types": ["main", "browser", "desktop"],
                "phases": ["*"],
                "cache_stable": True,
                "required": True,
                "rules": [
                    {
                        "id": "CORE-001",
                        "title": "Core Rule",
                        "enforcement": "runtime",
                        "severity": "critical",
                        "category": "grounding",
                        "runtime_owner": "agent/verification.py:MainVerifier",
                    }
                ],
            },
            {
                "pack_id": "browser",
                "path": "packs/browser.md",
                "order": 20,
                "agent_types": ["browser"],
                "phases": ["*"],
                "cache_stable": True,
                "required": False,
                "rules": [
                    {
                        "id": "BROWSER-001",
                        "title": "Browser Rule",
                        "enforcement": "prompt",
                        "severity": "important",
                    }
                ],
            },
        ],
        "deprecated_rules": [],
    }
    (root / "registry.json").write_text(json.dumps(registry, indent=2), encoding="utf-8")
    (root / "skills" / "registry.json").write_text(
        json.dumps({"schema_version": 1, "skills": []}, indent=2),
        encoding="utf-8",
    )
    (root / "packs" / "core.md").write_text(
        f"# Core\n\n### [CORE-001] Core Rule\n{core_body}",
        encoding="utf-8",
    )
    (root / "packs" / "browser.md").write_text(
        "# Browser\n\n### [BROWSER-001] Browser Rule\n- Prefer DOM tools first.\n",
        encoding="utf-8",
    )


def test_real_package_loads_and_compiles_deterministically():
    reset_rulebook_cache()
    clear_compile_cache()
    try:
        rb = get_rulebook()
        assert rb.rulebook_version == "1.0.0"
        assert rb.get_pack("core") is not None

        c1 = compile_prompt(AgentScope.MAIN, RulePhase.PLANNING, rulebook=rb)
        c2 = compile_prompt("main", "planning", rulebook=rb)
        assert c1.system_text == c2.system_text
        assert c1.cache_prefix_key == c2.cache_prefix_key
        assert c1.rulebook_hash == rb.rulebook_hash
        assert c1.pack_ids == ("core",)
        assert "CORE-001" in c1.rule_ids
        assert c1.static_chars == len(c1.system_text)
        assert c1.estimated_tokens > 0
    finally:
        reset_rulebook_cache()
        clear_compile_cache()


def test_registry_schema_and_enum_validation(tmp_path: Path):
    _write_valid_root(tmp_path)

    # Unsupported schema_version
    reg_path = tmp_path / "registry.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["schema_version"] = 99
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError, match="schema_version"):
        load_rulebook_from_root(tmp_path)

    # Unknown agent type
    _write_valid_root(tmp_path)
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["packs"][1]["agent_types"] = ["alien"]
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError):
        load_rulebook_from_root(tmp_path)

    # Unknown phase
    _write_valid_root(tmp_path)
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["packs"][1]["phases"] = ["teleport"]
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError):
        load_rulebook_from_root(tmp_path)

    # Unknown enforcement class
    _write_valid_root(tmp_path)
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["packs"][1]["rules"][0]["enforcement"] = "magic"
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError):
        load_rulebook_from_root(tmp_path)

    # Unknown severity
    _write_valid_root(tmp_path)
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["packs"][1]["rules"][0]["severity"] = "catastrophic"
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError):
        load_rulebook_from_root(tmp_path)


def test_duplicate_ids_and_pack_names_rejected(tmp_path: Path):
    _write_valid_root(tmp_path)
    reg_path = tmp_path / "registry.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["packs"].append(dict(reg["packs"][1], order=30))
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError, match="Duplicate"):
        load_rulebook_from_root(tmp_path)

    # Duplicate rule ID across different packs
    _write_valid_root(tmp_path)
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["packs"][1]["rules"][0]["id"] = "CORE-001"
    (tmp_path / "packs" / "browser.md").write_text(
        "# Browser\n\n### [CORE-001] Browser Rule\n- Duplicate.\n",
        encoding="utf-8",
    )
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError, match="Duplicate rule ID"):
        load_rulebook_from_root(tmp_path)


def test_path_traversal_and_absolute_paths_rejected(tmp_path: Path):
    for bad_path in (
        "../outside.md",
        "packs/../secret.md",
        "/etc/passwd.md",
        "C:\\temp\\evil.md",
        "skills/evil.md",
        "packs/missing.md",
    ):
        _write_valid_root(tmp_path)
        reg_path = tmp_path / "registry.json"
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        reg["packs"][1]["path"] = bad_path
        reg_path.write_text(json.dumps(reg), encoding="utf-8")
        with pytest.raises(RulebookValidationError):
            load_rulebook_from_root(tmp_path)


def test_missing_core_pack_and_critical_prompt_only_rejected(tmp_path: Path):
    _write_valid_root(tmp_path)
    reg_path = tmp_path / "registry.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["packs"] = [reg["packs"][1]]
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError, match="core"):
        load_rulebook_from_root(tmp_path)

    # Critical permission prompt-only rule rejected
    _write_valid_root(tmp_path)
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["packs"][1]["rules"][0]["severity"] = "critical"
    reg["packs"][1]["rules"][0]["category"] = "permission"
    reg["packs"][1]["rules"][0]["enforcement"] = "prompt"
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError, match="critical/security"):
        load_rulebook_from_root(tmp_path)


def test_markdown_integrity_placeholders_and_secret_scan(tmp_path: Path):
    # Untagged prose rejected
    _write_valid_root(tmp_path)
    (tmp_path / "packs" / "browser.md").write_text(
        "# Browser\n\nUntagged instruction line.\n\n### [BROWSER-001] Browser Rule\n- Ok.\n",
        encoding="utf-8",
    )
    with pytest.raises(RulebookValidationError, match="untagged prose"):
        load_rulebook_from_root(tmp_path)

    # Duplicate rule ID inside same markdown rejected
    _write_valid_root(tmp_path)
    (tmp_path / "packs" / "browser.md").write_text(
        "# Browser\n\n### [BROWSER-001] Browser Rule\n- A.\n\n### [BROWSER-001] Browser Rule\n- B.\n",
        encoding="utf-8",
    )
    with pytest.raises(RulebookValidationError, match="duplicate rule ID"):
        load_rulebook_from_root(tmp_path)

    # Missing rule from markdown rejected
    _write_valid_root(tmp_path)
    (tmp_path / "packs" / "core.md").write_text(
        "# Core\n\n### [CORE-001] Core Rule\n- Ok.\n\n### [CORE-002] Extra\n- Undeclared.\n",
        encoding="utf-8",
    )
    with pytest.raises(RulebookValidationError, match="undeclared rule"):
        load_rulebook_from_root(tmp_path)

    # Dynamic rule inside cache_stable pack rejected
    _write_valid_root(tmp_path)
    reg_path = tmp_path / "registry.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["packs"][1]["rules"][0]["enforcement"] = "dynamic_context"
    reg_path.write_text(json.dumps(reg), encoding="utf-8")
    with pytest.raises(RulebookValidationError, match="dynamic/non-cacheable"):
        load_rulebook_from_root(tmp_path)

    # Unknown skill ID passed to compiler rejected
    _write_valid_root(tmp_path)
    rb = load_rulebook_from_root(tmp_path)
    with pytest.raises(RulebookValidationError, match="Unknown or untrusted skill_id"):
        compile_prompt("browser", "execution", rulebook=rb, skill_ids=("nonexistent",))

    # Forbidden dynamic placeholder rejected
    _write_valid_root(tmp_path, core_body="- Objective is {task_objective}.\n")
    with pytest.raises(RulebookValidationError, match="placeholder"):
        load_rulebook_from_root(tmp_path)

    # Secret literal rejected
    _write_valid_root(tmp_path, core_body='- Use token "sk-testsecretkey1234567890abcd".\n')
    with pytest.raises(RulebookValidationError, match="secret"):
        load_rulebook_from_root(tmp_path)


def test_content_hashing_normalization_and_change_sensitivity(tmp_path: Path):
    _write_valid_root(tmp_path, core_body="- Line one.\n- Line two.\n")
    rb_lf = load_rulebook_from_root(tmp_path)

    core_path = tmp_path / "packs" / "core.md"
    core_path.write_bytes(core_path.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))
    rb_crlf = load_rulebook_from_root(tmp_path)
    assert rb_lf.rulebook_hash == rb_crlf.rulebook_hash

    c_v1 = compile_prompt("browser", "execution", rulebook=rb_lf)
    c_tools_a = compile_prompt("browser", "execution", rulebook=rb_lf, tools_spec="- click()")
    c_tools_b = compile_prompt("browser", "execution", rulebook=rb_lf, tools_spec="- navigate()")
    assert c_v1.cache_prefix_key != c_tools_a.cache_prefix_key
    assert c_tools_a.cache_prefix_key != c_tools_b.cache_prefix_key

    _write_valid_root(tmp_path, version="1.0.1", core_body="- Line one.\n- Line two.\n")
    rb_v2 = load_rulebook_from_root(tmp_path)
    assert rb_v2.rulebook_hash != rb_lf.rulebook_hash
    c_v2 = compile_prompt("browser", "execution", rulebook=rb_v2)
    assert c_v2.cache_prefix_key != c_v1.cache_prefix_key


def test_reload_behavior_dev_strict_and_prod_fail_safe(tmp_path: Path, monkeypatch):
    reset_rulebook_cache()
    clear_compile_cache()
    try:
        _write_valid_root(tmp_path, version="1.0.0")
        rb1 = reload_rulebook(package_root=tmp_path, strict=True)
        assert rb1.rulebook_version == "1.0.0"

        # Break the manifest on disk
        (tmp_path / "registry.json").write_text("{bad json", encoding="utf-8")

        # Strict dev/test fails immediately
        with pytest.raises(RulebookValidationError):
            reload_rulebook(package_root=tmp_path, strict=True)

        # Production retains last known good validated version
        monkeypatch.setenv("ATLAS_ENV", "production")
        rb_retained = reload_rulebook(package_root=tmp_path)
        assert rb_retained.rulebook_version == "1.0.0"
        assert rb_retained.rulebook_hash == rb1.rulebook_hash

        # With no valid cached version in-process, fails closed
        reset_rulebook_cache()
        with pytest.raises(RulebookValidationError):
            reload_rulebook(package_root=tmp_path, strict=False)
    finally:
        reset_rulebook_cache()
        clear_compile_cache()
