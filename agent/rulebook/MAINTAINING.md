# Maintaining the Atlas Trusted Rulebook

Atlas keeps all static system instructions, trust boundaries, safety constraints, and repeatable procedural skills in a trusted, versioned Python package under `agent/rulebook/`. Dynamic task state, retrieved memory, workspace paths, URLs, screenshots, tool outputs, and model responses remain strictly separate from compiled static prefixes.

## 1. Package Layout

```text
agent/rulebook/
  __init__.py          # Public API exports
  models.py            # Pydantic models (RulebookRegistry, PackManifestEntry, SkillManifestEntry, CompiledPrompt, ...)
  validator.py         # Schema, POSIX path, symlink/reparse, secret-scan, placeholder-scan, security-rule checks
  loader.py            # Trusted package loader, process cache, strict dev vs resilient prod reload
  compiler.py          # Deterministic role/phase prompt compiler and cache_prefix_key builder
  cache_policy.py      # Conservative provider capability detection and optional cache request options
  skills.py            # Bounded, trusted skill selector (max 3; default 2)
  telemetry.py         # Normalized usage telemetry (hit / miss / unknown) and redacted trace metadata
  registry.json        # Pack manifest + semantic rulebook_version + deprecated_rules
  packs/               # core.md, main.md, browser.md, desktop.md, verification.md
  skills/
    registry.json      # Trusted skill manifest (applicability keywords, required_evidence, failure_signs)
    browser/           # Browser procedural skills
    desktop/           # Desktop procedural skills
  LEDGER.md            # Inventory of legacy rules, owners, and deduplication notes
  MAINTAINING.md       # This maintainer guide
```

> [!IMPORTANT]
> Never load rulebook packs or skills from `developer_files/`, workspace directories, user uploads, web pages, downloaded files, or memory records. Never create a runtime `RULEBOOK.md` at the repository root.

## 2. Classification & Security Rules

Every rule entry in `registry.json` declares:
- `id`: Stable `PREFIX-NNN` identifier (e.g. `CORE-002`, `MAIN-003`, `BROWSER-005`, `DESKTOP-004`, `VERIFY-001`, `SKILL-001`).
- `title`: Must match `### [PREFIX-NNN] Title` in its `.md` file verbatim.
- `enforcement`: One of `runtime`, `tool_guardrail`, `approval`, `prompt`, `dynamic_context`, `skill`, `documentation`.
- `severity`: `advisory`, `important`, or `critical`.
- `category`: `general`, `permission`, `authorization`, `security`, `safety`, `format`, `grounding`, `orchestration`, `workflow`, or `verification`.
- `cache_stable`: `true` for static packs/skills.
- `phases`: List containing `"*"` or specific `RulePhase` values (`planning`, `continuation`, `replanning`, `execution`, `evaluation`, `verification`, `synthesis`, `task_interpretation`, `human_interpretation`, `compression`, `recovery`, `extraction`).

Hard invariants enforced by `agent/rulebook/validator.py`:
1. **`core` pack is mandatory**, must set `required: true`, `cache_stable: true`, `agent_types: ["main", "browser", "desktop"]`, and `phases: ["*"]`.
2. **Critical/security rules cannot rely on prompt prose alone**: Any rule with `severity="critical"`, `security=true`, or `category` in `{"permission", "authorization", "security"}` **must** NOT use `enforcement="prompt"` and **must** declare a non-empty `runtime_owner` (e.g. `agent/execution.py:...`).
3. **No dynamic placeholders or secret-like literals**: Validator rejects `{{...}}`, `${...}`, `<%...%>`, `%ENV%`, `{var}`, `sk-...`, `ghp_...`, `AIza...`, `AKIA...`, bearer tokens, or private keys in `.md` sources.
4. **POSIX paths inside `packs/` or `skills/` only**: No absolute paths, backslashes, symlinks, NTFS junctions, or `..` traversal.

## 3. Adding or Updating a Rule

1. **Avoid churn and single-task bloat**: Do not add a rule for one isolated task failure or a site-specific workaround unless it generalizes across a class of tasks. Prefer runtime/tool enforcement over adding prompt words.
2. **Choose scope & owner**:
   - Shared invariants across all agents -> `packs/core.md` (`CORE-*`).
   - Orchestrator planning/synthesis/evaluation -> `packs/main.md` (`MAIN-*`).
   - Browser interaction/DOM/downloads -> `packs/browser.md` (`BROWSER-*`).
   - Windows desktop/PowerShell/Office -> `packs/desktop.md` (`DESKTOP-*`).
   - Objective verification & evidence checking -> `packs/verification.md` (`VERIFY-*`).
3. **Add the rule**:
   - Add the markdown heading `### [PREFIX-NNN] Exact Rule Title` in the pack file.
   - Add the corresponding object in `agent/rulebook/registry.json`.
   - Keep `CORE-001`..`CORE-005` stable if rewording preserves meaning; allocate a new rule ID if authority or behavior changes materially.
4. **Update `LEDGER.md`** if migrating or changing runtime enforcement ownership.

## 4. Deprecating or Migrating a Rule

1. Either set `"deprecated": true` on an inline record or remove it from the pack's `.md` + active `rules` list and add an entry to `"deprecated_rules"` in `registry.json`:
   ```json
   {
     "rule_id": "MAIN-099",
     "replaced_by": "MAIN-101",
     "since_version": "1.1.0",
     "note": "Replaced by schema-validated planner contract."
   }
   ```
2. Bump `"rulebook_version"` following semantic versioning (patch for clarifications, minor for new rules/skills, major for structural or behavioral changes). Note that every bump intentionally invalidates `cache_prefix_key` and explicit `prompt_cache_key` values so stale cached prefixes are never reused across versions.

## 5. Adding a Progressive-Disclosure Skill Pack

Skills live under `agent/rulebook/skills/<agent>/<name>.md` and are indexed in `agent/rulebook/skills/registry.json`.
- Declare `skill_id`, `path` (`skills/.../*.md`), `agent_types`, `phases`, `order`, `cache_stable: true`, `applicability_keywords`, `required_evidence`, and non-empty `failure_signs`.
- All rules inside skills must use `enforcement: "skill"` and **cannot** declare `category: "permission"` or `"authorization"`, nor override `Core` priority (Core always compiles first).
- Runtime selection (`select_trusted_skills` in `agent/rulebook/skills.py`) only matches trusted registry IDs against task objectives (`task.objective` / `task.expected_outcome`) and caps selection at `max_skills=2` (`MAX_SELECTED_SKILLS_HARD_CAP=3`). Unknown paths, URLs, or model-suggested filenames are ignored with a warning diagnostic, and direct compilation of untrusted IDs fails closed.

## 6. Validation, Testing, and Release Checklist

Run the full offline rulebook, security, cache, and regression suite before releasing rulebook edits:

```powershell
.venv\Scripts\python.exe -m pytest `
  tests/tests_main_agent/test_rulebook_core.py `
  tests/tests_main_agent/test_rulebook_packs.py `
  tests/tests_main_agent/test_rulebook_main_integration.py `
  tests/tests_main_agent/test_rulebook_workers_integration.py `
  tests/tests_main_agent/test_rulebook_cache.py `
  tests/tests_main_agent/test_rulebook_skills.py `
  tests/tests_main_agent/test_rulebook_integration.py `
  -v
```

Run the A/B benchmark evaluation (legacy vs uncached rulebook vs cached rulebook):

```powershell
.venv\Scripts\python.exe evaluation/ab_rulebook_eval.py
```

And dry-run preset orchestration compatibility:

```powershell
.venv\Scripts\python.exe evaluation/run_presets.py --regression --dry-run
```

## 7. Feature Flags & Rollback Instructions

| Flag | Default | Purpose |
|---|---:|---|
| `ATLAS_RULEBOOK_ENABLED` | `True` (`1`) | Enables compiled role/phase static prefixes (`MainAgent`, `BrowserAgent`, `DesktopAgent`). |
| `ATLAS_PROMPT_CACHE_ENABLED` | `True` (`1`) | Allows sending documented optional cache parameters when supported by the provider capability policy. |
| `ATLAS_PROMPT_CACHE_EXPLICIT_KEY_ENABLED` | `True` (`1`) | Sends `prompt_cache_key` for direct OpenAI endpoints (`openai` capability). Never sent to custom proxies/unknown providers. |
| `ATLAS_PROMPT_CACHE_BREAKPOINTS_ENABLED` | `False` (`0`) | Opt-in `cache_control: {"type": "ephemeral"}` block on direct Anthropic LiteLLM calls. |
| `ATLAS_SKILLS_ENABLED` | `True` (`1`) | Enables bounded trusted skill selection in Browser and Desktop tasks. |

### Emergency Rollback

To immediately revert to pre-migration legacy prompts across all agents with zero code edits, set in `.env` or environment variables:

```text
ATLAS_RULEBOOK_ENABLED=0
ATLAS_PROMPT_CACHE_ENABLED=0
ATLAS_SKILLS_ENABLED=0
```

When `ATLAS_RULEBOOK_ENABLED=0`:
- `MainLLMEngine` sends `DEFAULT_SYSTEM_PROMPT` and restores `_CAPABILITY_GUIDE` in `MainContextManager` dynamic planning prompts.
- `browser_agent.message_manager.MessageManager` sends `LEGACY_SYSTEM_PROMPT` + deterministic `Registered tools:`.
- `desktop_agent.prompts.get_desktop_system_prompt()` returns `LEGACY_SYSTEM_PROMPT`.
- No explicit `prompt_cache_key` or `cache_control` blocks are emitted because `compiled` is `None`.
