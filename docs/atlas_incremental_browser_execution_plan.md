# Atlas Incremental Browser Execution & Reliability Plan

**Status:** Implemented (Releases A–D; verified via unit and Playwright fixture suites with A/B `ATLAS_*` configuration toggles)  
**Baseline Code Revision:** `f4134a24abe3a83aa22450bc92a3070ab6e42ce0` (+ current uncommitted working-tree changes in `agent/execution.py`, `agent/benchmark_presets.py`, `agent/live_frontend.py`, `agent/tests/test_plan_validation.py`, and `evaluation/`)  
**Governing Rule:** *Every browser step should make useful progress, gather information needed for the next decision, or finish with an honest result.*

---

## Purpose and Relationship to Prior Plans

This document combines the reading, writing, and recovery foundations from the [handoffs and complex websites plan](atlas_handoffs_and_complex_web_plan.md) with execution-efficiency improvements, replacing subjective numerical ratings with **measurable acceptance criteria** and **four gated releases (A–D)**.

Since revision `865d433` (captured in the [T01–T15 live observation report](atlas_20_v2_dec23_t01_t15_observation_report.md) and [live benchmark observation report](atlas_live_benchmark_observation_report.md)), commits `a03001f`, `cbe04e1`, `482b8c8`, and `f4134a2` have landed foundational shared services:
- `RunStorage`, `RunManifest`, `ArtifactRecord`, `InputGrant`, `ExternalObjectState`, and `merge_partial_records()` in [`agent/run_storage.py`](../agent/run_storage.py)
- Browser per-attempt workspace isolation, `source_id` insertion, and origin-bound `upload_handle`s in [`browser_agent/tools/base.py`](../browser_agent/tools/base.py) and [`browser_agent/tools/interaction_tools.py`](../browser_agent/tools/interaction_tools.py)
- Desktop read-only staged inputs and SHA-256 verified copies in [`desktop_agent/tools/system.py`](../desktop_agent/tools/system.py), plus `create_excel_workbook` and `create_pdf_from_html`
- Plan generation IDs, `obsolete_reports`, `active_elapsed_seconds()`, and `MainPlanner.validate_plan` in [`agent/execution.py`](../agent/execution.py), [`agent/agent_state.py`](../agent/agent_state.py), and [`agent/planner.py`](../agent/planner.py)

This plan audits what already exists versus what remains missing across all 12 design areas, specifies exact module changes, and sequences delivery across Releases A, B, C, and D behind explicit comparison switches.

---

## Baseline Audit: What Exists vs. Remaining Gaps

| Area | Already Implemented (`f4134a2` + working tree) | Gaps Addressed by This Plan | Target Release |
|---|---|---|---|
| **1. Small 3-agent architecture** | `MainAgent`, `BrowserAgent`, `DesktopAgent`; `RunStorage`, `capabilities/cancellation.py`, `MainTraceRecorder`. | `BrowserAgent` still drops local recovery state across retries; `MainExecutionController` serializes all `BROWSER` steps (`browser_locked_by`) even for independent read-only contexts; `BrowserTaskManager` always attaches to `ATLAS_PROFILE_DIR` when `owns_session=True`. | Releases A & C |
| **2. Short execution contract** | `TaskStep` (`description`, `expected_outcome`, `instructions`, `constraints`, `operation_key`, `max_retries`); `InputGrant`. | No typed `ExecutionContract` (`required_fields`, `target_scope`, `permitted_changes`, `completion_condition`, `verification_rule`, `budget`, `partial_result_policy`, `mutating_operations`, calendar fields). Consequential missing details are not resolved systematically pre-mutation. | Release A |
| **3. Shortest credible route** | `classify_page()` in `browser_agent/classifier.py`; `AdapterRegistry` in `browser_agent/adapters/`. | `GoogleDocsAdapter`, `GoogleSheetsAdapter`, `GoogleSlidesAdapter` are always active (`adapters/__init__.py`) and `GoogleDocsAdapter.read_content()` throws hard `RuntimeError` on `/export?format=txt` failure; no completion-cost route selector or site-adapter migration flag. | Releases A & B (flag in A, route rules in B/D) |
| **4. Efficient, explicit reading** | `TableMetadata` & `merge_partial_records()` in `RunStorage`; `find_elements` extracts `src`/`parent_href` on `<img>`. | No 5-state field coverage (`observed`, `observed_empty`, `not_displayed`, `not_inspected`, `unavailable`); no virtualized record-identity set across scrolls; `find_elements` omits `descendant_hrefs`/`ancestor_href` on cards; no bounded optional-field stop rule or URL grounding check. | Release C |
| **5. Deliberate, recoverable writing** | `ExternalObjectState` & `verify_external_object_contract()` (standalone helper); `input` read-back; `upload_file` milestones (`import_completed`/`workbook_verified` unused). | No pre-mutation target/state binding; no durable action ledger (`Prepared -> Attempted -> Confirmed / Uncertain -> Reconcile -> Confirmed absent -> Consider retry`); timeouts trigger blind retries instead of reconciliation; no per-operation minimal verification matrix. | Release A |
| **6. Interaction tool reliability** | `RE_RESOLVE_ELEMENT_JS` in `tools/base.py`; `has_blocking_overlay` boolean in `BUILD_DOM_TREE_JS`; `scroll_to_text` JS scan. | `BUILD_DOM_TREE_JS` writes `data-browser-agent-ref` and does not filter elements behind modals; `send_keys` rejects aliases (`Ctrl`, `Cmd`, `Esc`); `_perform_click` lacks fast hit-test (`elementsFromPoint`) and hangs `10000ms`; `wait_for` (`text`/`selector`) hits hidden spans; `DOM_SETTLE_JS` skips same-URL rerenders; `classify_page` lacks per-region surface tags. | Release B (selected widget handlers in Release D) |
| **7. Checked action batches** | `TaskBudget.max_actions_per_step = 5`; loop stops on `ends_batch`. | Interactive tools (`click`, `input`, `select_dropdown`, `scroll`) all force `ends_batch=True`; no mid-batch assumption checks or batch card/field primitives returning `(completed_actions, failure_diagnostic)`. | Release C |
| **8. Early, compact vision** | `ToolRuntime.capture()`, `ScreenshotRef` TTL/viewport checks, `normalized=true` coords, auto-capture on `VISUAL_CAPABILITIES` & `last_semantic_failed`. | No proactive vision on opaque mixed surfaces; no targeted screenshot crop + coordinate transform; vision swaps entire `BrowserAgent` conversation onto `ATLAS_VISION_MODEL` instead of a compact target-locator call; no raw-vs-SoM A/B switch. | Release D |
| **9. Persistent recovery budget** | `active_elapsed_seconds()`, `retry_ledger` (only updated on worker `FAILED`), `LoopGuard`, `done_rejections`. | `retry_ledger` misses evaluator rejections (`step_succeeded=False`) and human-decision resets; `BrowserAgent` wipes `loop_warnings`/`consecutive_failures`/`done_rejections` on each worker retry; `_build_worker_budget` clamps `max(30, ...)` regardless of remaining parent deadline; tool/LLM timeouts ignore parent deadline; no reserved verification tail budget. | Release A |
| **10. Proportional verification** | `file_evidence()` CSV/JSON checks; `_verify_files_on_disk()` `.xlsx` ZIP/sheets & `.pdf` `%PDF-` header; `data_contract.py` verbatim row checks. | No row/duplicate/URL-grounding audit for collections; no disposable-copy XLSX formula recalculation check; no PDF page-count/text/layout check or identity cache; verbose payloads sent inline to `MainVerifier`. | Release C |
| **11. Progress reuse without stale assumptions** | `RunStorage` artifact versions and `InputGrant`s; `obsolete_reports`. | No persisted `CollectedRecordSet`, `ExternalObjectRef`, `ActionOutcomeLedger`, or `RecoveryBudgetState` across worker restarts; no isolated per-task browser context option; no low-concurrency read execution (`2` read contexts) with serialized object writes. | Releases A & C |

---

## 1. Keep the Architecture Small

Retain the existing three-agent architecture and place browser reading, interaction, batching, and local recovery improvements inside `browser_agent/` rather than adding a new orchestration framework:

| Component | Code Owner | Responsibility |
|---|---|---|
| **MainAgent** | [`agent/`](../agent/agent.py) | Interpret user requests, create short execution contracts for meaningful step objectives (e.g., `"collect five matching jobs"`), review compact results, resolve essential clarifications, and replan only when objective, scope, or approach must change. |
| **BrowserAgent** | [`browser_agent/`](../browser_agent/agent.py) | Read and mutate web applications, select the shortest credible interaction route, handle routine local problems (stale elements, opened dialogs, rerenders, bounded retries) inside `BrowserExecutionController`, and return structured evidence + compact summaries. |
| **DesktopAgent** | [`desktop_agent/`](../desktop_agent/agent.py) | Process approved artifacts, perform local calculations/conversions (`create_excel_workbook`, `create_pdf_from_html`, `copy_verified_artifact`, `run_powershell`), operate native desktop apps when required, and place final deliverables. |
| **Shared Runtime Services** | `agent/run_storage.py`, `agent/artifact_evidence.py`, `agent/tracer.py`, `capabilities/cancellation.py` | Immutable artifact storage & manifest, permission/origin grants, shared execution & recovery budgets, durable consequential action ledger, and session/turn trace persistence. |

**Routing & Delegation Discipline:**
- Use only the agents required by the request: information lookup or browser-only tasks run `MainAgent` + `BrowserAgent` (with `MainAgent` direct evaluation/verification only); tasks requiring local files, spreadsheets, PDFs, or native apps add `DesktopAgent`.
- `MainPlanner` must emit objective-level `TaskStep`s (one step per meaningful sub-goal or independent read branch), never micro-steps per click or per item.
- `BrowserAgent` resolves routine local UI disruptions (`RE_RESOLVE_ELEMENT_JS`, dialog classification, fast hit-test retry, focus recovery) locally before returning; it escalates to `MainAgent` only when the target objective, required user choice/input, authorization boundary, or overall method must change.

---

## 2. Short Execution Contract per Step

Attach a lightweight `ExecutionContract` model (defined in [`agent/agent_state.py`](../agent/agent_state.py) and forwarded in `BrowserTask.context["execution_contract"]` via [`agent/worker_adapter.py`](../agent/worker_adapter.py)) built deterministically from `TaskState`, `TaskStep`, and existing context inside `MainPlanner.create_plan()` / `WorkerAdapter.build_task_kwargs()` — **never add an extra LLM call solely to populate the contract**.

| Contract Field | Type / Source | Example (Job Collection / Calendar Write) |
|---|---|---|
| `objective` | `str` (from `step.description`) | `"Collect five qualifying remote jobs and export details"` |
| `required_fields` | `list[str]` (parsed from objective/step schema) | `["Title", "Company", "Location", "DetailURL"]` |
| `optional_fields` | `list[str]` | `["Salary"]` |
| `target_scope` | `dict` (`account`, `search_query`, `url`, `calendar`, `timezone`, `participants`, `recurrence`) | `{"account": "authorized", "search": "python automation", "timezone": "Asia/Kolkata"}` |
| `permitted_changes` | `list[str]` / `read_only: bool` | `["search", "navigate", "no_submit", "no_apply"]` |
| `mutating_operations` | `list[str]` (marks state-changing steps/actions) | `["save_draft"]` or `[]` for read-only collection |
| `completion_condition` | `str` (from `step.expected_outcome`) | `"Five unique qualifying records with grounded URLs"` |
| `verification_rule` | `str` / structured check profile | `"Check required fields, eligibility, grounded URLs, and exported rows"` |
| `budget` | `StepBudget` (`deadline_epoch`, `max_wall_seconds`, `max_model_calls`, `max_recovery_attempts`) | `{"max_wall_seconds": 120, "max_model_calls": 25, "max_recovery_attempts": 2}` |
| `partial_result_policy` | `Literal["preserve_valid", "strict_all_or_fail"]` | `"preserve_valid"` (preserve valid records + list missing requirements) |

**Pre-Mutation & Mixed Read/Write Rules:**
- A single workflow or step may read and write, but any step or action tagged in `mutating_operations` enters the durable action outcome state machine (Section 5) so retries cannot silently duplicate writes.
- For calendar or messaging mutations, `target_scope` captures `calendar`/`account`, `timezone`, `participants`, and `recurrence` requirements; if any essential detail is missing or ambiguous after discovery, pause via `HumanInterventionKind.INPUT_REQUIRED` *before* dispatching the consequential mutation.

---

## 3. Shortest Credible Route Selection

At step start (`BrowserExecutionController` + `MainPlanner`), choose the interaction route from what the requested outcome needs and what the current surface exposes, minimizing **expected completion cost** (time + model calls + failure risk), not first-step token count:

| Observed Situation | Preferred Route | Code Mechanism |
|---|---|---|
| Listing/table contains every required field | Batch-extract visible records together | `InspectionTools.find_elements()` (with nested/ancestor URLs) or `read_page_content` |
| Listing lacks required fields for some records | Open details **only** for affected records | Targeted click/navigate per incomplete record ID |
| Standard accessible HTML/ARIA control | Scoped Playwright live locator | `BrowserToolRegistry` + `ToolRuntime.target()` scoped to tab/frame/dialog/record |
| Complex editor, combobox, or popup | Active focus check, shortcut normalization, widget handling | `focus_active(focus_editor=True)`, normalized `send_keys`, `insert_text` |
| Target exists only visually / opaque canvas | Fresh screenshot early, then targeted crop if small | `ToolRuntime.capture()` + `crop_screenshot()` + compact vision locator |
| Local math, CSV→XLSX, PDF formatting | Hand approved artifact to `DesktopAgent` (`requires_gui=False`) | `RunStorage` `InputGrant` -> `create_excel_workbook` / `create_pdf_from_html` / Python/PowerShell |
| Task explicitly requires modifying a remote doc/sheet | Perform remote edit and read-back verification | `BrowserAgent` with `ActionOutcomeLedger` + reopen read-back |
| Method left open by user & authorized documented integration exists | Consider integration when it lowers expected time & failure risk | Explicit capability flag; keep explicit browser-UI tasks on browser execution |

**Generalization & Adapter Migration Policy:**
- Default execution (`ATLAS_ENABLE_SITE_ADAPTERS=0` in Release A onward) must operate without website-specific selectors or private endpoints (retiring hardcoded `/export?format=txt` & `/export?format=csv` reliance in [`browser_agent/adapters/google_workspace.py`](../browser_agent/adapters/google_workspace.py)).
- Keep existing site adapters (`GoogleDocsAdapter`, `GoogleSheetsAdapter`, `GoogleSlidesAdapter`) temporarily behind `ATLAS_ENABLE_SITE_ADAPTERS=1` solely for paired before/after measurement.
- Retain reusable framework adapters (`AceEditorAdapter`, `MonacoAdapter`, `CodeMirrorAdapter` in [`browser_agent/adapters/code_editors.py`](../browser_agent/adapters/code_editors.py) and generic `[contenteditable="true"]` / focus-proxy iframe detection in [`browser_agent/tools/content.py`](../browser_agent/tools/content.py)) because they target standard editor frameworks rather than site-specific URLs.

---

## 4. Efficient and Explicit Reading

For collection and research steps, `BrowserAgent` follows a 7-step collection pipeline tracked in a step-local `CollectionState` (persisted across retries in `RunStorage`):

1. **Establish context:** Set search query, filters, sort order, selected mode, and view; record `(url, mode_or_filter, observed_at)` as `SearchContext` (since one URL such as Maps, Flights, or Drive search reuses one URL across multiple states).
2. **Batch-extract visible records:** Extract visible rows/cards with their record identities and observed links together (`find_elements` returning `descendant_hrefs` + `ancestor_href`, or structured DOM/text extraction).
3. **Check eligibility & required fields locally:** Evaluate predicates (e.g., non-sponsored, active status, name filter) and missing required vs optional fields without extra LLM turns when possible.
4. **Targeted detail inspection:** Open detail views/panels **only** for qualifying records missing required fields (or when detail verification is explicitly requested by the contract).
5. **Scroll/paginate with identity tracking:** Track a `seen_record_ids` set across virtualized scrolls, rerenders, and pages so reordered rows neither duplicate nor substitute records.
6. **Stop on satisfied coverage:** Stop immediately when requested count/coverage is satisfied or exhaustion is confirmed.
7. **Register persistent artifact:** Save structured records (`CollectedRecordSet` JSON/CSV) + `SearchContext` + field coverage states via `RunStorage` (`publish_records()` / `publish_file()`), returning a compact summary.

**Explicit 5-State Field Coverage Model** (added to `CollectedRecordSet`, `build_browser_contract()` in [`agent/data_contract.py`](../agent/data_contract.py), and `TableMetadata` in [`agent/run_storage.py`](../agent/run_storage.py)):

| Field State | Meaning | Export / Recovery Behavior |
|---|---|---|
| `observed` | Value was directly observed on the inspected page/detail | Included as grounded data |
| `observed_empty` | Target field/element was inspected and confirmed blank | Preserved as empty (`""`), do not re-search |
| `not_displayed` | Inspected view did not expose this field (e.g., salary omitted on listing) | Bounded optional check or detail check if required; preserve distinction |
| `not_inspected` | Atlas has not yet checked the relevant view/detail | Eligible for targeted inspection if field is required or budget permits |
| `unavailable` | Reasonable bounded inspection could not obtain the field (e.g., 503/restricted) | Stop retrying that field; preserve status; stop step if field is *required* |

**Optional vs. Required & URL Grounding Rules:**
- **Optional fields** (e.g., salary when missing on some cards) receive at most one bounded inspection attempt (e.g., 1 detail check when already opening details, or 1 page check); preserve `not_displayed`/`unavailable` and continue collecting remaining records.
- **Required fields** receive priority; if the site genuinely cannot provide a required field after bounded inspection, mark `unavailable` and stop with an honest partial/blocked result rather than looping or fabricating.
- **URL grounding invariant:** Every exported URL must match an observed `href`/`descendant_href`/`ancestor_href`, an observed navigation URL (`observations`), or a visible sharing/copy-link action in the run trace. Missing URLs remain empty/missing (`unavailable` / `not_displayed`), never synthesized from another item's ID or slug.

---

## 5. Deliberate and Recoverable Writing

Before executing any action marked in `mutating_operations`, `BrowserAgent` must establish and log a `MutationPrecondition`:
- Target `account` (if relevant), target `object_id`/`url`, relevant starting state (e.g., existing document text, initial calendar timezone, current filter/cell value), and exact requested change (`ExternalObjectState`).

**Minimal Sufficient Verification Evidence by Operation:**

| Operation | Minimal Sufficient Evidence | When to Reopen Object |
|---|---|---|
| Change filter / sort / mode | Selected control value + updated listing/results state | Not needed unless URL/view resets |
| Enter / edit form field | Immediate read-back (`value` / `innerText` / selected option) | Not needed after every ordinary field edit |
| Save document | Saved status indicator + persisted content check | Reopen when persistence matters and immediate UI lacks saved text |
| Create/update calendar event | Event identity + read-back of required fields (title, date, time, timezone, recurrence, guests=0) | Reopen event when save state or recurrence occurrences are uncertain |
| Update remote sheet | Changed cells/formulas + requested spreadsheet object identity | Reopen or reload sheet if formula evaluation/import persistence is unconfirmed |
| Export / download file | Completed Playwright download event + non-zero size + container/content checks (`file_evidence`) | N/A (inspect local downloaded bytes directly) |

**Consequential Action Outcome State Machine** (stored in `ActionOutcomeLedger` inside `RunStorage` manifest / `AgentState` so state survives worker crashes, retries, and MainAgent replans):

```text
Prepared ──▶ Attempted ──▶ Confirmed
                │
                └──▶ Uncertain (timeout / disconnected / ambiguous post-state)
                         │
                         ▼
                     Reconcile (inspect / reopen target object before any retry)
                         ├──▶ Confirmed present  ──▶ Confirmed (no duplicate mutation)
                         ├──▶ Confirmed absent   ──▶ Consider bounded retry (if budget remains)
                         └──▶ Still uncertain / concurrent human edit / duplicate risk
                                  └──▶ Halt further mutations on that object; preserve object ref + condition
```

- **Retry safety invariant:** Never rely on workflow replay alone to ensure exactly-once external writes. If Save/Submit/Send times out or errors after dispatch, transition the action ledger entry to `Uncertain`, forbid repeating the mutation until `Reconcile` inspects the target object, and if reconciliation still cannot confirm absence (or detects a concurrent edit or duplicate), freeze mutations on that object while allowing independent branches to proceed.

---

## 6. Targeted Fixes to Existing Interaction Tools

Prioritize four concrete fixes inside `browser_agent/` plus mixed-surface region tagging before building new widget abstractions:

| Improvement | Current Defect | Planned Implementation |
|---|---|---|
| **1. Scoped live target resolution** | `BUILD_DOM_TREE_JS` mutates DOM with `data-browser-agent-ref`; `RE_RESOLVE_ELEMENT_JS` searches flat across the page; `DOM_SETTLE_JS` only runs on URL change. | Bind locator identity to `(tab_id, frame_id, dialog_scope, record_identity)` in `ToolRuntime`; eliminate `data-browser-agent-ref` DOM mutation (use frame-scoped live handles + identity descriptor lookup); trigger short bounded `DOM_SETTLE_JS` (`quietMs=200, maxWaitMs=1000`) after same-URL SPA mutations/rerenders and re-resolve target identity before acting. |
| **2. Editor focus & shortcut normalization** | `send_keys` rejects `Ctrl+A`, `Cmd+V`, `Esc`, `Del`, `Return`; `insert_text` can type before verifying the true inner editable recipient on proxy-iframe/custom editors. | Normalize modifier/key aliases (`Ctrl`→`Control`, `Cmd`/`Win`→`Meta`, `Esc`→`Escape`, `Del`→`Delete`, `Return`→`Enter`, lowercase shortcut letters with modifiers) in `InteractionTools.send_keys()`; in `focus_active()` / `insert_text()`, verify `document.activeElement` (across same-origin frames) is editable and matches the target region before typing. |
| **3. Fast hit-test obstruction diagnosis** | `_perform_click()` waits `10000ms` on blocked targets without diagnosing what intercepted the click; background DOM elements remain exposed behind modals; guidance blindly presses `Escape`. | Before Playwright `.click()`, run a `<50ms` `document.elementsFromPoint(cx, cy)` hit-test at the target center. Fail within `200–500ms` if occluded by another surface, reporting the blocking element's role/title/purpose (e.g., `"import dialog"`, `"cookie banner"`, `"non-interactive child span inside card"`). When `hasBlockingOverlay` is active, scope active interactive refs to the topmost dialog while summarizing the dialog's purpose — do **not** auto-dismiss purposeful dialogs (file import, save, date picker). When the hit element is a non-interactive descendant inside the intended clickable card/button, click the visible hit point / clickable container safely. |
| **4. Condition-based waiting** | `CoreTools.wait_for()` (`text`/`selector`) hangs on hidden elements (`T05`, `T11`); lacks high-level completion waits. | Filter `"text"` and `"selector"` waits with `.locator("visible=true").first`; add explicit condition waits for `record_present`, `download_completed`, and `saved_state` (with remaining-budget-bounded timeouts). |

**Classifier & Widget Handler Restraint:**
- Keep [`browser_agent/classifier.py`](../browser_agent/classifier.py) (`classify_page()`) and extend `BrowserObservation` with lightweight `surface_regions` metadata (e.g., `{"toolbar": "dom", "workspace": "canvas", "active_dialog": "dom"}`) when a page mixes surfaces (e.g., Sheets/Maps/Figma).
- **Do not** pre-build every widget handler upfront. Add reusable handlers (e.g., ARIA combobox/listbox, date picker, file-import modal) **only** when traces across distinct websites show the same interaction pattern repeatedly causing failures.

---

## 7. Short, Checked Action Batches

Reduce model round-trips without long blind scripts by enabling **short checked batches** (`max_actions_per_step <= 5`) inside `BrowserExecutionController._run_loop()`:

1. **Refine `ends_batch` boundaries:** Keep navigation (`navigate`, `go_back`, `go_forward`, `reload`, `switch_tab`), `done`, and major state transitions as `ends_batch=True`. Allow predictable same-surface read or independent form-field sequences (`input` on distinct identified fields, `select_dropdown`, `scroll` + visible extraction, batch card reads) to run in a single batch **only when each action's target does not depend on a UI rerender triggered by the prior action**.
2. **Mid-batch assumption guard:** Between batched actions in `BrowserExecutionController`, run a fast lightweight check (`<30ms`):
   - Same active tab and expected URL/origin
   - No newly opened blocking modal/dialog (`hasBlockingOverlay` flip)
   - Target element still connected and matches expected `record_identity`/label
   - Per-field read-back succeeded for `input` / `select_dropdown`
3. **Fail-fast partial return:** If any assumption fails mid-batch, halt the remaining actions immediately, re-observe once, and return the completed actions alongside the diagnostic reason so the next model step continues from truth rather than stale state.
4. **High-leverage batch operations:**
   - Reading multiple visible cards + nested/ancestor links in one `InspectionTools` batch call (`extract_cards` / enhanced `find_elements`)
   - Filling 2–4 known form fields in one checked batch (with per-field read-back)
   - Selecting an observed dropdown/combobox option and checking its selected value
   - Scrolling a known container (`scroll`) and returning newly visible unseen record IDs
   - Validating a downloaded CSV/XLSX deterministically in code (`file_evidence`) before handoff

MainAgent receives one compact step outcome after the unit of work finishes, never per-click audits.

---

## 8. Early, Justified Vision (With Cropping and Model Isolation)

Activate vision **proactively** when the target is visually clear but poorly represented by DOM/AXTree (mixed `canvas`/visual regions, icon-only controls without accessible names, failed DOM target resolution) instead of burning repeated 10s DOM timeouts first:

1. **Fresh screenshot + targeted crop:** Upgrade `ToolRuntime.capture()` / add `InspectionTools.crop_screenshot(x, y, width, height, screenshot_id)` so small/dense targets can be cropped with explicit crop-to-viewport coordinate conversion tracked in `ScreenshotRef` (`crop_rect`).
2. **Compact isolated vision locator:** Instead of switching the entire `BrowserAgent` conversation (full action history, DOM dump, and instructions) onto `ATLAS_VISION_MODEL`, call `ATLAS_VISION_MODEL` with a **compact vision-locator payload** (`screenshot`/`crop` + viewport bounds + one-line target description) returning `{found, target_description, x, y, normalized, screenshot_id, confidence}` — keeping browser decision context small and cleanly attributing vision cost.
3. **Mandatory post-action state check:** Verify the effect of any coordinate action on the immediately following fresh observation.
4. **Model stability & Set-of-Mark (SoM) evaluation:**
   - Keep existing models (`PLANNING_MODELS`, `EXECUTION_MODELS_FULL`, `ATLAS_VISION_MODEL`) unchanged during Releases A–C so runtime improvements are measured without confounding model swaps.
   - Add Set-of-Mark overlays only in Release D behind `ATLAS_ENABLE_SOM=0/1` and adopt only if paired comparison against raw screenshots + crops proves higher completion or lower cost (noting that DOM overlays cannot label objects drawn inside a `<canvas>`).

---

## 9. Persistent Recovery & Shared Execution Budgets

This is the primary defense against slow brute-force loops and post-deadline orphan spend:

1. **Unified, persistent recovery state (`RecoveryBudgetState`):**
   - Persist recovery counters across worker retries and `MainAgent` replans in `AgentState.retry_ledger` / `RunStorage` manifest keyed by `(step_or_requirement_id, target_key)` — **never reset counters** when `MainPlanner.replan()` generates a new `step.id`, when `apply_human_decision()` resumes (preserve failure history, grant only explicit human-resume allowance), or when an evaluator rejects a `COMPLETED` worker (`step_succeeded=False` in `_evaluate_result()` must update `retry_ledger`!).
   - Also pass existing target/strategy failure counts into `BrowserTask.context["prior_recovery_state"]` and export updated counts on `WorkerReport.metadata`, so a second `BrowserAgent` attempt remembers which target/method already failed.
2. **No-progress rule per unresolved target:**
   - On the same unresolved target: perform **1** focused diagnosis or refresh -> retry if diagnosis finds a correctable cause (e.g., frame discovered, modal identified, newly rendered row) -> allow at most **1** justified alternative method that has a concrete reason to behave differently.
   - Switching tools (e.g., DOM click → JS click → screenshot click) **without new diagnostic evidence** does **not** reset the retry counter.
   - Stop immediately when no useful next action remains or the recovery budget is exhausted, preserving partial evidence.
3. **Parent deadline propagation & reserved delivery tail:**
   - Share one monotonic `parent_deadline_monotonic` from `MainExecutionController` into `_build_worker_budget()`, `BrowserToolRegistry` action `timeout_ms`, and `MainLLMEngine` / `browser_agent/llm.py` HTTP request timeouts (remove `_build_worker_budget`'s `max(30, ...)` floor when less than 30s remains; replace `MainExecutionController`'s inconsistent `in_flight`-dependent `+90s` grace with an explicit reserved tail budget, e.g., `reserved_tail_s = min(30.0, max(15.0, 0.10 * total_budget_s))`, so workers pause dispatching new work before the parent misses verification/export).
   - Bind download waits to Playwright download completion events with an independent bounded transfer allowance so large valid downloads don't starve mid-transfer while stuck pages fail quickly.

**Initial Tuning Values** *(configurable starting points subject to Release A–D telemetry, not SLA guarantees)*:

| Scope | Initial Budget / Threshold | Notes |
|---|---|---|
| Interaction with observed, apparently ready control | `2–3s` (`click` timeout down from `10s`) | Returns fast hit-test/staleness diagnostic |
| Navigation or known loading transition | `10–15s` initial | Extendable inside parent deadline only while progress is visible |
| Single blocked target | `1` diagnostic refresh + at most `1` justified alternative | Switching tools without new evidence keeps counter advancing |
| Repeated no-progress recovery | `20–30s` total per stalled sub-goal | Escalate or emit honest partial result |
| Routine task (initial allocation) | `~120s` active execution | Excludes `WAITING_FOR_HUMAN` pause duration |
| Larger collection / multi-app document task | `~300s` initial (adjusted for explicit task scope) | Reserves verification/export tail from the outset |

---

## 10. Proportional Verification & Compact Reports

Spend verification budget where it can change the completion decision; run deterministic checks in Python code and reserve LLM judgment for requirements needing semantic interpretation:

| Task Type | Proportional Deterministic + Semantic Check | Code Location |
|---|---|---|
| Job / listing collection (e.g., 5 jobs) | Count unique eligible records, verify required-field coverage states, verify URLs came from observed trace links/navigations (zero fabricated/copied entity IDs) | `agent/data_contract.py` + `agent/artifact_evidence.py` |
| CSV → XLSX conversion | Compare every protected row/column/cell against source CSV in Python (`openpyxl` / `csv`) | `agent/data_contract.py` |
| Document summary | Verify required topics present + cross-check claims against source artifact/evidence | `MainVerifier` |
| Calendar event creation | Read back saved event object ID and verify title, date, start/end, timezone, recurrence count, attendees (`ExternalObjectState`) | `verify_external_object_contract()` + browser readback |
| Route-mode comparison | Preserve per-mode metrics + selected mode context + URL behavior (disclose single-URL reuse) | `CollectedRecordSet` + `data_contract.py` |
| Flight quotes | Preserve departure/return dates, passenger count, baggage assumption, observation timestamp, fees note | `CollectedRecordSet` + `data_contract.py` |
| Spreadsheet formula edit | Verify formula string present (`data_only=False`) **and**, when live numeric recalculation is required, evaluate a **disposable copy** via supported engine (e.g., LibreOffice headless / `xlcalculator` if available; record explicit limitation if unavailable — never mutate user file) | `agent/verification.py` (or proposed `agent/artifact_checks.py`) |
| PDF deliverable | Check `%PDF-`, page count, and extracted text (`pypdf`/`pymupdf`); render page images **only** when visual/one-page print layout is required; cache results by file SHA-256 | `agent/artifact_evidence.py` + `MainVerifier` |

**Compact Prompt Reporting:**
- Keep raw row dumps, full HTML/text previews, and screenshots out of `MainAgent` evaluation/verification prompts by default.
- Pass compact `VerificationReport` summaries containing: `artifact_ids`, `record_counts`, `field_coverage_summary`, `deterministic_check_results`, and `unresolved_conditions`. Fetch raw artifact excerpts only when a check fails or semantic interpretation requires it.
- Remember: source-to-export parity proves handoff integrity; source accuracy still requires verifying the upstream extraction itself.

---

## 11. Progress Reuse Without Stale Assumptions

**Preserve Across Retries & Replans:**
- Accepted `ArtifactRecord`s (`RunStorage`) and partial `CollectedRecordSet` rows (merging compatible partials by record ID via `RunStorage.merge_partial_records()` instead of discarding 4/5 extracted rows as in `T15`)
- Active `ExternalObjectRef` (`url`, `object_id`, `account`) and required fields
- Authorized browser session state where permitted (`ATLAS_PROFILE_DIR` for authenticated tasks vs isolated ephemeral context for public tasks)
- `ActionOutcomeLedger` entries (including `Uncertain` writes awaiting reconciliation)
- `RecoveryBudgetState` counters and remaining parent deadline

**Isolation, Concurrency & Reusable Sequences:**
- Use an isolated browser profile/context per task when login state is not required (`BrowserSessionManager(headless=..., user_data_dir=...)` with per-attempt `downloads_dir` — extending the isolated-session design already described in [Batch 4 plan](batch4_fix_plan.md#42--dual-mode-parallel-browser-execution-requires_guifalse-isolated-sessions)), while keeping file operations confined to per-attempt workspaces (`inputs/`, `scratch/`, `artifacts/`, `downloads/`).
- Run independent read-only browser steps concurrently **only** at low concurrency (`ATLAS_MAX_CONCURRENT_READS=2`) when sessions and target state are completely independent; **strictly serialize** all mutations touching the same account or external object (`object_lock_key` in `MainExecutionController`).
- Allow short previously successful locator descriptors or action sequences in a step/session to be reused **only** after verifying current page/tab/URL/dialog assumptions; never build a growing library of hardcoded website procedures.

---

## 12. Four-Release Implementation Roadmap & Acceptance Gates

Audit and extend existing modules first (`agent/execution.py`, `agent/planner.py`, `agent/worker_adapter.py`, `agent/run_storage.py`, `agent/data_contract.py`, `browser_agent/execution.py`, `browser_agent/observation.py`, `browser_agent/tools/interaction_tools.py`, `browser_agent/tools/inspection_tools.py`, `browser_agent/tools/core_tools.py`). Only add helper submodules when a single responsibility has no clear owner.

Every release ships behind an environment/config switch so each change can be paired-compared directly against the prior implementation:

### Release Overview

| Release | Deliverables & Primary Files | Configuration Switches | Required Gate Evidence Before Proceeding |
|---|---|---|---|
| **A — Execution discipline** | • `ExecutionContract` on `TaskStep` / `BrowserTask` (no extra LLM call)<br>• `ActionOutcomeLedger` (`Prepared→Attempted→Confirmed/Uncertain→Reconcile`) in `agent/run_storage.py`, `agent/execution.py`, `browser_agent/execution.py`<br>• Unified shared `parent_deadline_monotonic` + reserved verification tail + tool/LLM timeout clamping (`agent/execution.py`, `agent/worker_adapter.py`, `agent/llm.py`, `browser_agent/llm.py`)<br>• Fix `MainLLMEngine._invoke_call` signature-vs-call fallback & evaluator-rejection `retry_ledger` accounting<br>• Persistent `RecoveryBudgetState` across worker retries/replans (`LoopGuard` + `RecoveryManager`)<br>• Disable hardcoded site endpoints by default (`google_workspace.py` behind flag) | `ATLAS_EXEC_CONTRACT_ENABLED` (0/1)<br>`ATLAS_RECONCILE_WRITES_ENABLED` (0/1)<br>`ATLAS_PERSISTENT_RECOVERY_ENABLED` (0/1)<br>`ATLAS_ENABLE_SITE_ADAPTERS` (default 0) | 1. **Controlled delayed-save test:** simulated timeout immediately after a successful external Save enters `Uncertain → Reconcile`, inspects the object, confirms presence, and creates **zero** duplicate writes.<br>2. **Budget preservation test:** worker retry and `MainPlanner.replan()` preserve parent deadline, remaining budget, and recovery counters (step-ID changes cannot reset retries).<br>3. All existing `agent/tests/` and `browser_agent/tests/` unit suites stay green. |
| **B — Interaction reliability** | • Scoped live locators bound to `(tab, frame, dialog, record)` without `data-browser-agent-ref` DOM mutation (`browser_agent/observation.py`, `browser_agent/tools/base.py`)<br>• Same-URL `DOM_SETTLE_JS` + focused stale-target re-resolution<br>• Editor focus confirmation (`focus_active`/`insert_text`) + shortcut alias normalization (`send_keys` in `interaction_tools.py`)<br>• Fast `<50ms` `elementsFromPoint` hit-test obstruction diagnostics + modal-scoped observation (never blindly closing dialogs)<br>• Visible-first `wait_for` (`text`/`selector`) + `record_present`/`download_completed`/`saved_state` waits (`core_tools.py`)<br>• Mixed-surface region tagging in `classifier.py` | `ATLAS_SCOPED_LOCATORS_ENABLED` (0/1)<br>`ATLAS_FAST_HIT_TEST_ENABLED` (0/1)<br>`ATLAS_NORMALIZE_SHORTCUTS_ENABLED` (0/1) | 1. **Controlled rerender test:** reordered/rerendered virtual list or table never clicks or edits the wrong record.<br>2. **Controlled obstruction test:** blocked click fails in `<500ms` with actionable diagnostic naming the blocking overlay and whether it is purposeful or incidental.<br>3. **Controlled focus/shortcut test:** `Ctrl+A`/`Cmd+A` and nested focus-proxy editor frames verify focus before inserting text. |
| **C — Efficient reading and handoffs** | • Short checked action batches (`max_actions_per_step <= 5`) with mid-batch assumption checks & partial failure return (`browser_agent/execution.py`, `registry.py`)<br>• 7-step collection flow + virtualized record-identity tracking + `SearchContext` preservation<br>• 5-state field coverage (`observed`, `observed_empty`, `not_displayed`, `not_inspected`, `unavailable`) + bounded optional-field budget + grounded URL validator (`find_elements` `descendant_hrefs`/`ancestor_href`)<br>• Wire `RunStorage.merge_partial_records()` into replanning/continuation<br>• Proportional code checks (row/duplicate/URL audits, CSV→XLSX parity, disposable-copy formula check, cached PDF check) + compact `VerificationReport` prompts<br>• Bounded read-only concurrency (`max_concurrent_reads=2`) + serialized same-object writes | `ATLAS_ACTION_BATCHING_ENABLED` (0/1)<br>`ATLAS_COVERAGE_STATES_ENABLED` (0/1)<br>`ATLAS_PROPORTIONAL_VERIFY_ENABLED` (0/1)<br>`ATLAS_MAX_CONCURRENT_READS` (1 or 2) | 1. **Virtual reorder test:** reordered virtualized rows during scroll produce zero duplicates and zero record-field substitutions.<br>2. **Coverage & export parity test:** export preserves all valid records alongside explicit uncertainty (`not_displayed`/`unavailable`), never fabricates missing URLs, and rejects stale/ungrounded substitutions.<br>3. **Partial merge test:** `s1` (4/5 items) + `s2` (1/5 item) merge deterministically by record identity into 5 verified records. |
| **D — Targeted capability expansion** | • Selected cross-site widget handlers only where A–C traces show recurring multi-site failures (e.g., ARIA combobox/listbox, date picker, import modal)<br>• Targeted screenshot crop (`crop_screenshot`) + explicit crop-to-viewport coordinate math<br>• Compact isolated vision-locator call (`ATLAS_VISION_MODEL`)<br>• Optional Set-of-Mark (`SoM`) behind flag after raw-vs-SoM A/B test<br>• Observation & prompt compaction (`_head_tail_preview`, compact handoffs, bounded tool outputs) | `ATLAS_CROPPED_VISION_ENABLED` (0/1)<br>`ATLAS_COMPACT_VISION_LOCATOR` (0/1)<br>`ATLAS_ENABLE_SOM` (default 0)<br>`ATLAS_WIDGET_HANDLERS_ENABLED` (0/1) | 1. **Coordinate & crop tests:** crop-to-viewport pixel conversion and stale-crop rejection pass 100% deterministically.<br>2. **Unfamiliar-site gate:** paired evaluation on non-Google / unseen sites (ProseMirror/TipTap, public ARIA grid, non-Google booking/travel widget, dynamic catalog) shows improved or maintained verified completion at acceptable median/p90 wall time and model cost.<br>3. **SoM gate:** SoM is enabled by default only if paired runs beat raw screenshots + crops on verified completion or cost. |

---

## Regression Suite, Controlled Tests & Tracked Metrics

### 1. Required Benchmark Regressions (`evaluation/tasks/atlas_benchmark_20.md`)
Run paired before/after evaluations through `MainAgent` on the six complex multi-surface benchmark tasks (`atlas-20-v2-practical`):
- **`T04`** — Google Docs (`Monday Launch Review`): rich editor focus, shortcut handling, exact text/hierarchy, private save + reopen verification
- **`T05`** — Google Sheets (`inventory.csv` → `inventory-clean.xlsx`): file upload handle, canvas/custom filter/formula handling, download verification
- **`T06`** — Google Drive (`Atlas` search → `atlas-drive-inventory.csv`): virtualized repository scrolling, predicate filtering, metadata/URL extraction, read-only discipline
- **`T08`** — Google Calendar (`Design Review` recurring event): timezone/recurrence contract, nested modal click/obstruction handling, save reconciliation, reopen verification
- **`T11`** — Google Maps (3-mode route comparison): same-URL multi-mode `SearchContext`, visible-first waiting, per-mode metrics + honest URL disclosure
- **`T13`** — Google Travel Flights (`DEL → BLR`): custom combobox/date/baggage controls, hit-test click recovery, fee assumptions + honest quote export

*(Keep `T01`–`T03` and `T16`–`T20` as control/orchestration checks when validating end-to-end releases.)*

### 2. Unfamiliar-Site Generalization & Controlled Offline Tests
Avoid benchmark overfitting by testing every release on:
- **Unfamiliar live/local sites (non-Google):**
  - Generic rich editor (ProseMirror / TipTap / Quill)
  - Virtualized ARIA data grid / table that reorders DOM rows on scroll
  - Non-Google multi-mode route/filter view reusing one URL
  - Non-Google multi-step form with custom ARIA comboboxes, date picker, and nested confirmation dialog
- **Controlled fault-injection unit/integration tests:**
  - Delayed Save / Save timeout after server-side persistence (verifies reconciliation without duplicate creation)
  - Mid-step DOM rerender & virtual row reordering (verifies zero cross-record action leaks)
  - Click intercepted by purposeful import dialog vs. incidental banner (verifies `<500ms` diagnostic without blind `Escape`)
  - Focus loss and proxy-iframe editor typing (verifies pre-typing focus check + normalized shortcuts)
  - Deadline expiration during slow worker + human wait exclusion (verifies shared deadline & zero post-cancellation mutations)

### 3. Tracked Metrics & Acceptance Rule

Record all seven metrics from run manifests and traces (`agent/benchmark_suite.py::extract_run_metrics` + `MainTraceRecorder`), keeping quality metrics strictly separated from latency/cost and preserving unknown usage as unknown:

| Metric | Definition |
|---|---|
| **Verified task completion** | Fraction of runs passing independent acceptance checks (not merely self-reported `COMPLETED`) |
| **Median and slow-case wall time** | Median (`p50`) and slow-case (`p90` / `max`) active duration (excluding human pause wait) |
| **Model cost per verified completion** | Total prompt/completion/cached tokens (and dated estimated cost when model pricing is configured) divided by verified completions, including failed attempts |
| **Time spent without progress** | Active seconds elapsed during repeated unchanged fingerprints, stalled retries, and post-deadline orphan execution |
| **Missing or incorrectly associated records** | Omitted qualifying records, wrong-row field associations, or ungrounded/copied URLs |
| **Duplicate or unintended writes** | Any repeated external create/edit/send or unpermitted mutation |
| **Incorrect success claims** | Runs reporting `COMPLETED` when acceptance checks fail or required evidence is missing (`false positives`) |

**Release Acceptance Rule:**
- A **faster** change is accepted **only** if verified completion, record accuracy, duplicate-write safety (0 unintended/duplicate writes), and false-positive rate remain acceptable.
- A **more capable** change (e.g., cropped vision, widget handlers, SoM) is accepted **only** if its added wall delay and token cost produce measured verified-completion gains under paired comparison with the toggleable baseline.
