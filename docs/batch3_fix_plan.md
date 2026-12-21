# Atlas Batch 3 Investigation & Fix Plan (Tasks 7–12 + Section 11 Follow-Ups)

> **Purpose:** Document every issue observed across the **12-task benchmark** ([`agent/benchmark_suite.py`](file:///c:/d/Codes/Atlas/agent/benchmark_suite.py)), explain each problem in plain language, examine how pre-implemented [`browser-use-main`](file:///c:/d/Codes/Atlas/browser-use-main) solves similar patterns where helpful, justify why each fix works, and specify the exact **Batch 3 (`3.1`–`3.8`)** implementation plan before touching any code.

---

## 1. Benchmark Baseline Summary (`Tasks 1–12`)

After Batch 2 Pass A & Pass B, **Tasks 1–6** achieved **`6/6 COMPLETED`** in [`benchmark_results_20261221_113244.md`](file:///c:/d/Codes/Atlas/logs/benchmark_results_20261221_113244.md) (`1,279.89 s`, `644,375` prompt tokens), with two remaining non-fatal slowdowns noted in [`run_56060282_investigation_report.md`](file:///c:/d/Codes/Atlas/docs/run_56060282_investigation_report.md#L1017-L1032) (Task 1 `s2` false verification rejection + Task 2 `s3` retry on already-moved files).

Running the new complex **Tasks 7–12** exposed deeper correctness, verification, and looping failures:

| # | Task | Run ID | Recorded Status | True Outcome | Wall (s) | LLM Calls | Prompt Tokens | Core Problem(s) |
|---|---|---|---:|---|---:|---:|---:|---|
| `7` | `gmail_search_csv_digest` | [`5addd64c`](file:///c:/d/Codes/Atlas/data/main-runs/5addd64c-b987-4cb4-8f0a-c8f63ab454b7/result.json) | `COMPLETED` (`5/5`) | **False Pass** | `209.5` | `23` | `62,326` | `s4 [MAIN]` received only `"CSV created"` confirmation, so **`gmail_digest.txt` is 100% generic hallucinated filler**; `s4` LLM call missing from `trace.jsonl`; `s3` column order swapped (`Date,Sender,Category,Subject`). |
| `8` | `gmail_compose_draft_safe` | [`87ee965a`](file:///c:/d/Codes/Atlas/data/main-runs/87ee965a-20c6-42c2-bf1b-2b7d5b7560f0/result.json) | `CANCELLED` (`0/1`) | Cancelled before start | `20.0` | `2` | `1,449` | Planner set `requires_human_approval=true` on a Draft-only step despite `"NEVER click Send"`; `--non-interactive` cancelled immediately. |
| `9` | `github_repo_comparison` | [`3f7dec8d`](file:///c:/d/Codes/Atlas/data/main-runs/3f7dec8d-14f0-4049-ab7a-f80c65bd9bbe/trace.jsonl) / [`2e652f3b`](file:///c:/d/Codes/Atlas/data/browser-runs/2e652f3b689a4b34a8391f887234b128/trace.jsonl) | `NO_RESULT` (stopped) | Infinite loop → aborted | `~568` | `50` | `521,320` | Verifier only saw `page_text[:6000]` while GitHub's `Releases v1.66.1` (`@11,242`) & `TypeScript 93%` (`@11,374`) sat past `6,000`; `9` rejected `done()`s + `switch_tab` ping-pong (`consecutive_failures` reset bug). |
| `10` | `jaipur_travel_pack_download` | [`e0f1783a`](file:///c:/d/Codes/Atlas/data/main-runs/e0f1783a-8ee2-4167-bb7f-b65a735624ef/result.json) | `FAILED` (`0/3`) | Timeout at `919s` | `919.1` | `68` | `699,125` | `scroll_to_text("Climate")` hung `10s` twice on hidden element; `read_page_content(start=0)` ignored `#Climate` + TOC clicks looped; weather geo-redirect / Cloudflare; Att 2 got `258s` budget and timed out. |
| `11` | `calculator_gui_and_powershell` | [`cc898098`](file:///c:/d/Codes/Atlas/data/main-runs/cc898098-8997-42ad-a31a-0c701fd1e551/result.json) | `COMPLETED` (`2/2`) | **False Pass (Wrong Math)** | `210.7` | `32` | `96,702` | Desktop forgot `0` key (`6000 + 36 = 6,036` ≠ `6,360`); `DesktopVerifier` regex matched `"clear"`/`"compute"` inside `s1` handoff header and broke `s2`; replan hardcoded `"= 6036 - Match confirmed"` via `write_file`. |
| `12` | `pypi_multi_tab_evaluation` | [`9bd0a125`](file:///c:/d/Codes/Atlas/data/main-runs/9bd0a125-4f71-403e-bf60-3327a43be4ac/result.json) | `FAILED` (`2/4`) | Killed at `904s` right after `s3` OK | `904.2` | `119` | `1,018,133` | `CONTENT_JS` stripped `.sidebar` (`License`); `kdtest-playwright` metadata (`MIT` `@10,446`, `Feb 4` `@10,570`) fell past `6k`/`3k` caps; 8-char ID error; `switch_tab` ping-pong burned `760s`; `900s` budget killed `s4/s5` right after `s3` finished. |

---

## 2. Plain-Language Explanation & Root-Cause Justification (`P1`–`P8`)

### `P1` — Browser Verifier Blind Spot (`page_text[:6000]`) & `CONTENT_JS` Stripping Sidebars/Infoboxes (`Tasks 9, 10, 12`)

- **What the problem is (in simple terms):**
  Two separate blinders hid real data that was right on the page:
  1. **The Verifier only reads Page 1 (`6,000` chars) with no DOM link/badge labels.** Meanwhile, the Browser Agent sees BOTH `page_text` AND all visible `interactive_elements` (buttons, links, language bars, release badges). So on [`microsoft/playwright`](file:///c:/d/Codes/Atlas/data/browser-runs/2e652f3b689a4b34a8391f887234b128/trace.jsonl), `Releases v1.66.1` sat at char `11,242` and `Languages TypeScript 93%` sat at char `11,374`. The Browser Agent read those exact values from DOM links and returned them — **and the Verifier rejected them 9 times as "fabricated"** simply because its [`page_text_preview`](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L420) was chopped off at `6,000` characters!
  2. **`read_page_content(scope="main")` actively deleted sidebars & fact boxes.** In [`browser_agent/tools/content.py#L13`](file:///c:/d/Codes/Atlas/browser_agent/tools/content.py#L13), `CONTENT_JS` runs `.querySelectorAll('...,aside,...,.sidebar,.navbox,.infobox,...').forEach(node => node.remove())`. On PyPI (`Task 12`), package License, Release date, Author, and Maintainers live in `.sidebar` / `aside`. On Wikipedia (`Task 10`), key geography/climate summary stats live in `.infobox`. So calling `read_page_content` literally threw away the requested metadata — and reading from `start=0` with `max_chars=2000..3000` missed `MIT` (`@10,446`) and `Feb 4, 2026` (`@10,570`) on `kdtest-playwright`.

- **What [`browser-use-main`](file:///c:/d/Codes/Atlas/browser-use-main) does for reference:**
  - In [`dom/markdown_extractor.py`](file:///c:/d/Codes/Atlas/browser-use-main/browser_use/dom/markdown_extractor.py#L65-L89) and [`tools/service.py#L1079-L1145`](file:///c:/d/Codes/Atlas/browser-use-main/browser_use/tools/service.py#L1079-L1145), `browser-use` does **not** strip `.sidebar` or `.infobox` during content extraction, supports `MAX_CHAR_LIMIT = 100000`, chunks by structure with `start_from_char`, and warns clearly about continuation chunks.

- **Why our fix helps (and avoids token bloat):**
  1. Raise `ToolRuntime.bind()`'s stored `page_text_preview` from `6,000` → **`16,000`** ([`tools/base.py#L420`](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L420)) and raise `verify_completion()`'s per-field string cap from `10,000` → **`16,000`** ([`verification.py#L33`](file:///c:/d/Codes/Atlas/browser_agent/verification.py#L33)).
     - *Why zero step-bloat:* `page_text_preview` inside `self.observations` is **only sent once at `done()`** to the Verifier — never in the per-step prompt! Sending `16k` once at `done()` (`~4k` tokens) replaces `510,000+` tokens of false rejection loops.
  2. In `ContextManager._observation()` ([`browser_agent/context.py#L208`](file:///c:/d/Codes/Atlas/browser_agent/context.py#L208)), keep the per-step `page_text` payload at **`6,000` chars**, **but when `len(observation.page_text) > 6000`**, send **`head[:4500] + "\n...[middle omitted; use search_page/read_page_content]...\n" + tail[-1500:]`** instead of blindly chopping off the bottom!
     - *Why this is high-leverage:* GitHub puts `About`, `Fork`, `Star`, file tree in the head, and puts `Releases` + `Languages` right at the tail (`11,242..11,441`); PyPI puts bottom metadata in the tail too. Same `6,000`-char token cost per step, with immediate tail visibility.
  3. In `CONTENT_JS` ([`tools/content.py#L13`](file:///c:/d/Codes/Atlas/browser_agent/tools/content.py#L13)), **stop removing `aside`, `.sidebar`, and `.infobox`** (still remove `script,style,nav,footer,noscript,[hidden],[aria-hidden="true"],.navbox,.mw-editsection`). On PyPI and Wikipedia, sidebars/infoboxes immediately become readable inside `read_page_content(scope="main")`.

---

### `P2` — Tab Ping-Pong, Unknown Short UUIDs, & Infinite `done()` Rejection Loop (`Tasks 9, 10, 12` = 2.2M+ Tokens)

- **What the problem is (in simple terms):**
  When collecting data across 2 or 3 tabs (GitHub repos in Task 9, PyPI packages in Task 12):
  1. `ContextManager._build_state_payload()` ([`browser_agent/context.py#L111-L118`](file:///c:/d/Codes/Atlas/browser_agent/context.py#L111-L118)) only lists `self.evidence` keys (`evidence-*`) in `evidence_ids` — it does **not** list earlier `self.observations` IDs (or which URL each ID came from!). When the agent switches from Tab A to Tab B, it loses easy access to Tab A's full UUID, sometimes guesses an 8-char prefix (`"d03f0745"` in Task 12 `s33` → `VALIDATION_ERROR: Unknown evidence IDs`), or calls `done()` with only Tab B's observation ID.
  2. When `verify_completion()` rejects `done()` saying *"missing evidence for Tab A"*, the agent switches back to Tab A, calls `done()` again passing *only* Tab A (forgetting Tab B), triggers `Alternating actions are not changing the page`, and ping-pongs between tabs.
  3. Worst of all, [`browser_agent/execution.py#L562-L570`](file:///c:/d/Codes/Atlas/browser_agent/execution.py#L562-L570) increments `state.consecutive_failures += 1` when `done()` is rejected, **but immediately sets `state.consecutive_failures = 0` at line 570 as soon as the very next `switch_tab` succeeds!** That disabled the abort guard completely, allowing `9` consecutive `done()` rejections in Task 9 and `7` in Task 12 Attempt 1!

- **What [`browser-use-main`](file:///c:/d/Codes/Atlas/browser-use-main) does for reference:**
  - In [`agent/service.py#L1297, L1582, L2610`](file:///c:/d/Codes/Atlas/browser-use-main/browser_use/agent/service.py#L1582), `consecutive_failures` is strictly governed (`max_failures=5` + `final_response_after_failure=True`), and agents record extracted text incrementally into files (`FileSystem`) rather than relying on live tab switching to re-prove already-visited pages.

- **Why our fix helps:**
  1. **Expose labeled `evidence_ids` + unique prefix resolution:**
     - In [`browser_agent/context.py#L111-L118`](file:///c:/d/Codes/Atlas/browser_agent/context.py#L111-L118), include both recent `self.evidence` keys (with short URL/kind tag like `"read:pypi.org/project/playwright"`) **AND** the latest distinct-URL `self.observations` full UUIDs (e.g., last 1 per URL, up to 6 distinct URLs, capped safely). Now the model always has the exact full UUIDs for all open tabs without switching back!
     - In [`tools/base.py#L481-L482`](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L481-L482) `resolve_evidence(key)`, if exact lookup misses and `len(key) >= 8`, match a **unique** prefix across `self.evidence` and `self.observations` (rejecting ambiguous multi-match or short `<8` prefixes). That prevents `"d03f0745"` validation crashes when a model copies an 8-char log prefix.
  2. **Dedicated `done_rejections` counter that `switch_tab` CANNOT reset:**
     - Add `done_rejections: int = 0` to `BrowserAgentState` ([`browser_agent/models.py#L336`](file:///c:/d/Codes/Atlas/browser_agent/models.py#L336)).
     - Inside `execution.py#L559-L568`, increment `state.done_rejections += 1` whenever `verified=False` (resetting to `0` *only* if `verified=True`).
     - At `done_rejections >= 2`, inject a specific recovery hint telling the agent *not* to loop `switch_tab` — instead use `search_page(pattern=...)` or `read_page_content(section=...)` on missing fields, or pass all per-tab IDs listed in `evidence_ids`.
     - At **`done_rejections >= 4`** (`>= 3` retries after first fail), set `state.status = AgentStatus.FAILED` cleanly with the last verification rejection reason so `MainAgent` can inspect or replan rather than burning 10 minutes / 500k tokens.
  3. **Also fix `LoopGuard` / `done()` reset interaction:**
     - In `execution.py#L526-L568`, do not clear `done_rejections` when `switch_tab`/`scroll` succeeds at line `570`; also when `LoopGuard` hits repeated tab-switching across consecutive `switch_tab` calls (`warning` fires at `count >= 2`), allow `RecoveryManager.attempt_recovery()` (`max_replans=2`) to force a strategy change (`search_page` / `read_page_content` / single-tab read) or terminate on exhaustion.

---

### `P3` — Fragile `scroll_to_text` Hangs 10s on Hidden Elements + `read_page_content` Ignores Section/Anchor (`Tasks 10 & 12`)

- **What the problem is (in simple terms):**
  1. `scroll_to_text("Climate")` in [`interaction_tools.py#L476-L485`](file:///c:/d/Codes/Atlas/browser_agent/tools/interaction_tools.py#L476-L485) blindly grabs Playwright's `.first` text match (`get_by_text(text).first`). On Wikipedia, `.first` is frequently inside a hidden/collapsed responsive menu or template, causing `scroll_into_view_if_needed(timeout=10000)` to stall **`10` full seconds** and raise `SYSTEM_ERROR: element is not visible`.
  2. When the agent clicked TOC `#Climate` to jump down Wikipedia, `read_page_content(scope="main", start=0, max_chars=8000)` still returned characters `0..8000` (the page intro/history!), so the agent thought the TOC click failed and clicked `#Climate` 4 times in a row.
  3. `search_page(pattern)` already existed at [`inspection_tools.py#L49`](file:///c:/d/Codes/Atlas/browser_agent/tools/inspection_tools.py#L49), **but wasn't even mentioned in `MessageManager.system_message`**, so the agent rarely thought to use it for targeted lookups like `License`, `Released:`, or `Climate`!

- **What [`browser-use-main`](file:///c:/d/Codes/Atlas/browser-use-main) does for reference:**
  - `find_text` ([`tools/service.py#L1504-L1522`](file:///c:/d/Codes/Atlas/browser-use-main/browser_use/tools/service.py#L1504-L1522)) avoids multi-second failure loops by returning a clean non-error status `"Text 'X' not found or not visible on page"`, and `extract` supports seeking via `start_from_char`.

- **Why our fix helps:**
  1. **Fix `scroll_to_text(text)` ([`interaction_tools.py#L476-L485`](file:///c:/d/Codes/Atlas/browser_agent/tools/interaction_tools.py#L476-L485)):**
     - Run a fast `<50 ms` DOM/JS visibility search first (scanning visible elements in `main, article, [role="main"], body` where `offsetWidth > 0 && offsetHeight > 0 && visibility !== 'hidden'`, preferring heading elements `h1..h6, [id]` matching `text`) and call `el.scrollIntoView({block: 'center'})` — falling back to `page.get_by_text(text, exact=False).locator("visible=true").first.scroll_into_view_if_needed(timeout=2500)` only if JS didn't match. If nothing visible matches, return `{"visible": False, "scrolled": False, "hint": "Use search_page(pattern=...) or read_page_content(section=...)"}` cleanly instead of hanging `10s` and crashing with `SYSTEM_ERROR`!
  2. **Add `section: Optional[str] = None` to `read_page_content()` ([`inspection_tools.py#L18-L46`](file:///c:/d/Codes/Atlas/browser_agent/tools/inspection_tools.py#L18-L46)):**
     - If `section` is supplied (or if `start == 0` is kept as default unless `section` is specified — 100% backwards compatible!), locate `section` (case-insensitive) inside `text` and set `start = max(0, match_pos - 150)`. Return `next_start` and `"matched_section"` cleanly.
  3. **Prompt guidance in [`MessageManager.system_message`](file:///c:/d/Codes/Atlas/browser_agent/message_manager.py#L24-L40):**
     - Mention `search_page(pattern=...)` and `read_page_content(section=...)` explicitly for long pages (Wikipedia sections, PyPI license/release metadata), mention `main img, article img, .infobox img` / `limit=40` when `find_elements('img')` returns page chrome icons, and note to switch cleanly after 1 CAPTCHA/Cloudflare/geo-redirect block on public weather/reference lookups (`Task 10`: `accuweather` → `timeanddate` Cloudflare → `openweathermap`).

---

### `P4` — `MAIN` Synthesis Step Given Only a Confirmation Line → Silent Hallucination + Invisible Trace (`Task 7`)

- **What the problem is (in simple terms):**
  In Task 7 (`5addd64c`):
  1. `s1 [BROWSER]` extracted the 5 real emails (`passport.admin` x2, `Epic Games`, `Bhavesh Meena`, `QuickAI`).
  2. `s3 [DESKTOP]` wrote them to `gmail_digest.csv`, returning `answer = "Successfully created gmail_digest.csv ... with 5 email records."` (putting the actual 5 records in `evidence`, not `answer`).
  3. `s4 [MAIN]` only depended on `s3` (`dependencies: ["s3"]`). [`WorkerAdapter._build_upstream_handoff`](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L157-L162) passed `dep.answer` (skipping `result_summary` and `evidence`), and `MAIN` cannot read CSV files on disk.
  4. So `s4` got **zero emails** (`258` prompt tokens), **made up a completely generic fake summary** (*"colleagues, service providers, and personal contacts..."*), `s5` wrote that fake summary to `gmail_digest.txt`, and [`MainVerifier._verify_files_on_disk`](file:///c:/d/Codes/Atlas/agent/verification.py#L94-L116) only checked `{exists: True, bytes: 879}` without reading file contents — stamping it **`COMPLETED`**.
  5. Meanwhile, `_dispatch_step` ran `s4 [MAIN]` inside `ThreadPoolExecutor` without copying Python's `ContextVar`, so `s4`'s LLM request/response never appeared in `trace.jsonl`.

- **Why our fix helps:**
  1. **Fix `MAIN` upstream dependency rule ([`agent/context.py#L20-L25`](file:///c:/d/Codes/Atlas/agent/context.py#L20-L25)):** State explicitly that when a `MAIN` step summarizes, compares, or formats extracted data, it **must depend directly on the extraction step(s)** (e.g. `s1`), not only an intermediate file-creation step (`s3`).
  2. **Richer `MAIN`-consumer handoff ([`agent/worker_adapter.py#L147-L193`](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L147-L193)):** When building handoff for `step.agent_type == AgentType.MAIN`:
     - Include `dep.result_summary` alongside `dep.answer` if they add distinct information.
     - If `dep.answer` is short (`< 400` chars) and lacks substantive records (`deliverable_contents` empty), append concise `worker_report.evidence` snippets (up to `2,000` chars) **and** if `dep.produced_artifacts` or `state.artifact_registry` contains small upstream `.csv`/`.txt`/`.md`/`.json` files (`<= 12 KB`), include bounded text previews (`[:3000]`) so `MAIN` can see what `DESKTOP` wrote on disk!
  3. **Strict Anti-Fabrication Gate in [`build_synthesis_prompt`](file:///c:/d/Codes/Atlas/agent/context.py#L213-L233) & [`_execute_main_step`](file:///c:/d/Codes/Atlas/agent/execution.py#L388-L427):**
     - Instruct `MAIN` synthesis: `"Ground every name, date, number, and detail strictly in # Upstream Data. If the needed underlying records are absent from # Upstream Data, return content starting with 'INSUFFICIENT_UPSTREAM_DATA: <what is missing>' rather than inventing generic filler."`
     - In `_execute_main_step()`, if `content.startswith("INSUFFICIENT_UPSTREAM_DATA:")`, return `WorkerReport(status="FAILED", objective_achieved=False, ...)` so `MainAgent` replans with `s1` attached instead of writing fake prose to disk.
  4. **Verify Actual Disk File Content in [`MainVerifier._verify_files_on_disk`](file:///c:/d/Codes/Atlas/agent/verification.py#L94-L116):**
     - For existing text files (`.txt`, `.md`, `.csv`, `.json`, `.log`) with `size <= 32768`, include `"content_preview": text[:2500]` (skipping binary/image files!).
     - In `build_verification_prompt()` ([`agent/context.py#L324`](file:///c:/d/Codes/Atlas/agent/context.py#L324)), instruct the verifier to cross-check `content_preview` against `step_results` for factual accuracy (no generic filler summaries, no arithmetic contradictions, no swapped/missing fields).
  5. **Propagate `ContextVar` to Worker Threads ([`agent/execution.py#L193-L201`](file:///c:/d/Codes/Atlas/agent/execution.py#L193-L201)):**
     - Submit `ctx = contextvars.copy_context(); pool.submit(ctx.run, ...)` so `MAIN` step LLM events are faithfully written into `trace.jsonl`.

---

### `P5` — `DesktopVerifier.required_action_ids()` Scanning Injected Upstream Handoff Text (`Task 11 s2` + `Section 11 Task 1 s2`)

- **What the problem is (in simple terms):**
  Look at why **Task 11 `s2` (`7adf89a3`)** AND earlier **Task 1 `s2` (`40df80ae`)** both failed 4 verification checks after executing the right PowerShell command:
  [`VerificationManager.required_action_ids()`](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L78-L135) builds `request = " ".join((state.task.objective, *state.task.instructions)).lower()`.
  When `MainAgent` sends a downstream step `s2`, [`WorkerAdapter`](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L84-L86) prepends:
  `Upstream task data:\n--- Output from s1 (Open Windows Calculator, clear it, compute 125 * 48 + 360, ...) ---`
  into `state.task.instructions[0]`!
  - In **Task 11 `s2`**, `required_action_ids()` checked `if re.search(r"\b(compute|calculate)\b", request):` **before** `write`, matched `"compute"` + `"clear"` from `s1`'s description inside `Upstream task data:`, demanded `"clear"` in `s2`'s PowerShell file-write arguments, found none, and returned **`set()`** — making verification **mathematically impossible to pass**!
  - In **Task 1 `s2`**, it matched `"write"` from `s1` (`"write system_info.txt"`) inside `Upstream task data:`, rejecting `s2`'s `read_file` check 4 times!

- **Why our fix helps:**
  - In [`desktop_agent/verifier.py#L80`](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L80), filter out upstream/retry preamble instructions before scanning keywords:
    ```python
    own_instructions = [
        str(item) for item in state.task.instructions
        if not str(item).lstrip().startswith(("Upstream task data:", "CORRECTION FROM PREVIOUS ATTEMPT:"))
    ]
    request = " ".join((state.task.objective, *own_instructions)).lower()
    ```
  - Also:
    1. If `state.task.objective.lower()` clearly indicates a pure read/verification step (matches `verify|check|read|confirm|inspect` and NOT `write|create|save|append|compute|calculate|type`) while `"write"` appeared only in leftover notes, include `read_file` / `run_powershell`!
    2. Keep [`test_batch2_pass_b.py`](file:///c:/d/Codes/Atlas/agent/tests/test_batch2_pass_b.py#L55-L110) 100% green (`write_file`, `run_powershell Set-Content`, and explicit GUI Notepad rejection stay identical).

---

### `P6` — Missed Calculator Digit (`6,036` vs `6,360`) & Fake `"Match confirmed"` Replan (`Task 11`)

- **What the problem is (in simple terms):**
  In Task 11 `s1` (`1acdf0f4`), DesktopAgent clicked `1`, `2`, `5`, `*`, `4`, `8`, `+`, `3`, `6`, `=` — **skipping `0`**! Calculator's UI automation tree literally displayed `'Expression is 6000 + 36='` and `'Display is 6,036'`.
  Yet **four layers failed silently**:
  1. DesktopAgent `1acdf0f4` completion + verifier saw `'6000 + 36='` and still lied `"confirming ... 6000 + 360 = 6,036"`.
  2. `MainAgent` evaluation accepted `s1`.
  3. After `P5` broke `s2` (which had actually evaluated `$(125 * 48 + 360)` = `6360`!), `MainPlanner.replan()` saw `s1`'s `"6,036"` and **hardcoded a fake instruction** for `s3`: `'PowerShell Verification: [math]::Round(125 * 48 + 360) = 6036 - Match confirmed'` using `write_file` (never running the calculation in PowerShell!).
  4. `MainVerifier` certified the whole run `COMPLETED`.

- **Why our fix helps:**
  1. **Calculator / UI operand verification in [`desktop_agent/verifier.py#L163`](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L163):**
     Add explicit check in `check_completion()` system prompt:
     *"For Calculator or arithmetic GUI tasks, compare every digit and operator of the UI expression (e.g., `CalculatorExpression` `'6000 + 36='` vs objective `'125 * 48 + 360'`) and verify the numeric result mathematically — reject missing digits, wrong operators, or incorrect totals immediately."*
  2. **Same check in [`MainContextManager.build_evaluation_prompt`](file:///c:/d/Codes/Atlas/agent/context.py#L204-L210):**
     Warn evaluator to verify digit-exact expressions/calculations in arithmetic steps (rejecting `'6000 + 36='` / `'6,036'` when asked for `125 * 48 + 360`).
  3. **Ban hardcoded PowerShell results in [`agent/context.py`](file:///c:/d/Codes/Atlas/agent/context.py#L24,L167):**
     Clarify in `_CAPABILITY_GUIDE` and `build_replan_prompt`: *"When verification uses PowerShell, NEVER hardcode expected arithmetic results or `'Match confirmed'` text into `write_file` — always evaluate the expression dynamically via `run_powershell` and compare honestly against the observed value."*
  4. **Caught automatically at end by `P4`'s `MainVerifier._verify_files_on_disk` content preview**, which sees `calc_verification.txt` and flags any arithmetic mismatch.

---

### `P7` — HITL Over-Triggering on Gmail Drafts (`Task 8`)

- **What the problem is (in simple terms):**
  Task 8 asked to open Gmail, reply politely, and *"close/save it strictly as a Draft (NEVER click Send)"*. [`_CAPABILITY_GUIDE` Rule 4](file:///c:/d/Codes/Atlas/agent/context.py#L21) says *"Set requires_human_approval=true ... (sending emails/messages, submitting external forms, ...)"*. `MainPlanner` treated composing a Draft the same as sending an email, set `requires_human_approval=True`, and `--non-interactive` benchmark mode immediately cancelled the task in `20s`.

- **Why our fix helps:**
  - Add one explicit sentence to Planning Rule 4 in [`agent/context.py#L21`](file:///c:/d/Codes/Atlas/agent/context.py#L21):
    `"Composing or saving a local Draft without sending is safe and reversible — set requires_human_approval=false for Draft-only steps unless the task actually sends an email/message."`
  - True email-sending tasks remain human-gated; Draft-only tasks execute normally end-to-end.

---

### `P8` — Fast-Finish Grace Window at `900s` (`Task 12`) + Already-Moved File Retry Hint (`Section 11 Task 2 s3`)

- **What the problem is (in simple terms):**
  1. **Last-yard timeout (`Task 12`):** `s3` finally succeeded at `12:56:56` (`904.17s`), needing only ~20s for `s4 [MAIN]` + `s5 [DESKTOP gui=False]` to synthesize and save `pypi_comparison.md`. Because `elapsed > state.max_time_seconds` (`900s`), [`MainExecutionController._run_loop`](file:///c:/d/Codes/Atlas/agent/execution.py#L84,L149) aborted immediately and discarded all `1.02M` tokens of work.
  2. **Retry on already-moved files (`Task 2 s3`):** When a `DESKTOP` move step partially succeeded on Attempt 1 (moving `taj_mahal.jpeg` out of `artifacts\`) and retried on Attempt 2 (`e30a290d`), it still blindly tried `Move-Item artifacts\taj_mahal.jpeg` → `ItemNotFoundException` (`+119s`).

- **Why our fix helps:**
  1. **Safe `+90s` non-GUI completion grace (`agent/execution.py#L83-L88, L148-L153`):**
     Define helper `_only_fast_local_steps_left(state)` = `True` when `any(s.status == COMPLETED)` and every remaining `PENDING` step is `AgentType.MAIN` or (`AgentType.DESKTOP` with `requires_gui=False`), no step is `BROWSER`/`GUI`, and `not in_flight`. Only then extend effective cutoff from `max_time_seconds` to `max_time_seconds + 90`. Runaway Browser/GUI loops still strictly honor `900s`, while completed extractions can finish writing their output cleanly.
  2. **Retry artifact existence hint (`agent/worker_adapter.py#L98-L102`):**
     When `step.agent_type == AgentType.DESKTOP` and `step.retry_feedback` is non-empty, append: `"Note: A previous attempt may have already created the target folder or moved some files out of artifacts\\. Check destination paths (Test-Path) before failing on missing source artifacts."`
  3. **CSV column order polish (`agent/context.py` / `desktop_agent`):** No code change needed beyond `s3` prompt clarity (`[PSCustomObject]` ordering in PowerShell via `[ordered]@{...}`); add a 1-phrase note `"preserve exact header column order via [ordered]@{...}"` if `DESKTOP` writes CSV via PowerShell, or simply let `MainVerifier` check header presence cleanly.

---

## 3. Exact Execution Plan — Batch 3 (`3.1`–`3.8`)

Implement in **3 clean passes** so unit tests and targeted live benchmark tasks validate each layer cleanly before moving on.

### Pass A — `BrowserAgent` Observation, Sidebar Visibility, Search/Scroll & Loop Guards (`3.1`–`3.3`)

1. **`3.1` Fix Verifier & Page-Content Blind Spots (`browser_agent`):**
   - [`browser_agent/tools/base.py#L420`](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L420): Raise `page_text_preview` slice in `ToolRuntime.bind()` from `[:6000]` → `[:16000]`.
   - [`browser_agent/verification.py#L31-L37`](file:///c:/d/Codes/Atlas/browser_agent/verification.py#L31-L37): Raise per-field evidence string cap in `verify_completion()` from `[:10000]` → `[:16000]`.
   - [`browser_agent/context.py#L208`](file:///c:/d/Codes/Atlas/browser_agent/context.py#L208): Keep per-step `page_text` capped at `6,000` chars via a small helper `_head_tail_preview(text, limit=6000, tail_chars=1500)` so when `len(text) > 6000`, the agent sees `head[:4440] + "\n...[middle omitted; use search_page/read_page_content]...\n" + tail[-1500:]` (captures GitHub `Releases`/`Languages` + PyPI tails at 0 extra tokens).
   - [`browser_agent/tools/content.py#L13`](file:///c:/d/Codes/Atlas/browser_agent/tools/content.py#L13): Remove `aside`, `.sidebar`, and `.infobox` from the stripped elements selector in `CONTENT_JS` (keep removing `script,style,nav,footer,noscript,[hidden],[aria-hidden="true"],.navbox,.mw-editsection`).

2. **`3.2` Stop Tab Ping-Pong, Short-UUID Crashes & Infinite `done()` Loops (`browser_agent`):**
   - [`browser_agent/models.py#L336`](file:///c:/d/Codes/Atlas/browser_agent/models.py#L336): Add `done_rejections: int = 0` to `BrowserAgentState`.
   - [`browser_agent/tools/base.py#L481-L482`](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L481-L482): Update `resolve_evidence(key)` to fall back to unique `>=8`-char prefix matching across `self.evidence` and `self.observations` if exact match misses.
   - [`browser_agent/context.py#L111-L118`](file:///c:/d/Codes/Atlas/browser_agent/context.py#L111-L118): Expose recent `evidence` entries (with compact `kind:url` label) PLUS up to 6 most recent **distinct-URL** `self.observations` keys (full UUID → `obs:<url_or_title>`) in `evidence_ids`.
   - [`browser_agent/execution.py#L547-L570`](file:///c:/d/Codes/Atlas/browser_agent/execution.py#L547-L570):
     - Increment `state.done_rejections += 1` whenever `verify_completion` returns `False` (reset only when `verified=True`).
     - At `done_rejections == 2`, inject actionable feedback against `switch_tab` ping-pong (use `search_page`/`read_page_content`, cite full per-URL IDs from `evidence_ids`) and optionally call `RecoveryManager.attempt_recovery()` if still retriable.
     - At `done_rejections >= 4`, fail cleanly (`state.status = AgentStatus.FAILED`, append clear `ExecutionError` with the latest verification rejection reason) and **do not** reset `done_rejections` at line `570`.

3. **`3.3` Harden `scroll_to_text`, Section Seek in `read_page_content`, & Prompt Guidance (`browser_agent`):**
   - [`browser_agent/tools/interaction_tools.py#L476-L485`](file:///c:/d/Codes/Atlas/browser_agent/tools/interaction_tools.py#L476-L485): Upgrade `scroll_to_text(text)` to find the **first visible** element/heading in `main, article, [role="main"], body` via fast JS evaluation (`scrollIntoView`), falling back to `locator("visible=true").first` (`timeout=2500`), and return `{visible: False, scrolled: False, hint: ...}` on missing/hidden text instead of a 10s `SYSTEM_ERROR`.
   - [`browser_agent/tools/inspection_tools.py#L18-L46`](file:///c:/d/Codes/Atlas/browser_agent/tools/inspection_tools.py#L18-L46): Add optional `section: Optional[str] = None` parameter to `read_page_content()` so the agent can seek directly to a section heading without reading from `start=0`.
   - [`browser_agent/message_manager.py#L24-L40`](file:///c:/d/Codes/Atlas/browser_agent/message_manager.py#L24-L40): Document `search_page(pattern=...)`, `read_page_content(section=...)`, specific `find_elements` image selectors (`main img, .infobox img`), using full IDs from `evidence_ids` without tab-hopping back just to re-observe, and quick source switching on Cloudflare/geo-redirect blocks.

---

### Pass B — `MainAgent` Handoffs, Tracing, Verifier Disk Inspection, Draft HITL & Grace Window (`3.4`, `3.7`, `3.8`)

4. **`3.4` Fix `MAIN` Synthesis Handoff, Anti-Hallucination Gate, Tracing & Disk Content Verification (`agent`):**
   - [`agent/context.py`](file:///c:/d/Codes/Atlas/agent/context.py):
     - Add rule in `_CAPABILITY_GUIDE`: `MAIN` steps that summarize/compare earlier extractions must include the extraction step ID (e.g. `s1`) in `dependencies`, not only an intermediate file-write step (`s3`).
     - Update `build_synthesis_prompt()` with strict no-fabrication rule (`INSUFFICIENT_UPSTREAM_DATA: ...` when records are missing).
     - Update `build_verification_prompt()` to cross-check `verified_files_on_disk[*].content_preview` against extracted step facts & arithmetic.
   - [`agent/worker_adapter.py#L147-L193`](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L147-L193): When `step.agent_type == AgentType.MAIN`, enrich `_build_upstream_handoff()` with `dep.result_summary` (when distinct), concise `worker_report.evidence`, and small upstream `.csv/.txt/.md/.json` artifact content previews (`<= 3000` chars) if `dep.answer` alone lacks the underlying records.
   - [`agent/execution.py#L193-L201, L406`](file:///c:/d/Codes/Atlas/agent/execution.py#L193-L201): Propagate `contextvars.copy_context()` into `pool.submit(...)` so `MAIN` steps record their LLM events in `trace.jsonl`; fail cleanly if `_execute_main_step` returns `INSUFFICIENT_UPSTREAM_DATA:`.
   - [`agent/verification.py#L94-L116`](file:///c:/d/Codes/Atlas/agent/verification.py#L94-L116): Include bounded `"content_preview"` (`[:2500]`) in `_verify_files_on_disk()` for small UTF-8 text deliverables (`<= 32768` bytes). *(Check existing tests in `agent/tests/` to confirm additive dict keys don't break strict dict equality checks.)*

5. **`3.7` Distinguish Gmail Draft vs Send in HITL Rule (`agent`):**
   - [`agent/context.py#L21`](file:///c:/d/Codes/Atlas/agent/context.py#L21): Update Rule 4 so composing/saving a local email **strictly as a Draft without sending** keeps `requires_human_approval=false`.

6. **`3.8` Fast Non-GUI Finish Grace Window + Desktop Move-Retry Hint (`agent`):**
   - [`agent/execution.py#L83-L88, L148-L153`](file:///c:/d/Codes/Atlas/agent/execution.py#L83-L88): Allow a `+90s` grace window past `max_time_seconds` strictly when `steps_completed > 0`, `not in_flight`, and every remaining `PENDING` step is `MAIN` or `DESKTOP` (`requires_gui=False`).
   - [`agent/worker_adapter.py#L98-L102`](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L98-L102): On `DESKTOP` retries, add the `Test-Path` destination-check hint when prior attempts may have partially moved/created files.

---

### Pass C — `DesktopAgent` Verifier Regex Isolation & Arithmetic Integrity (`3.5`–`3.6`)

7. **`3.5` Stop `VerificationManager.required_action_ids()` From Matching Upstream Handoff Text (`desktop_agent`):**
   - [`desktop_agent/verifier.py#L80-L135`](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L80-L135): Exclude injected instructions starting with `"Upstream task data:"` or `"CORRECTION FROM PREVIOUS ATTEMPT:"` from `request` so upstream words like `"compute"`, `"clear"`, or `"write"` never hijack downstream file-writing/checking steps. Also handle pure verification objectives (`verify`/`read`/`check`) without triggering write-action demands when `"write"` is absent from `own_objective`.

8. **`3.6` Strict Digit-Exact Arithmetic Verification & Ban Hardcoded PowerShell Verification (`desktop_agent` + `agent`):**
   - [`desktop_agent/verifier.py#L163`](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L163): Update `check_completion()` prompt to explicitly verify every operand digit & operator in GUI Calculator expressions (`CalculatorExpression` `'6000 + 36='` vs requested `'125 * 48 + 360'`) and check arithmetic correctness independently.
   - [`agent/context.py#L24, L167, L206`](file:///c:/d/Codes/Atlas/agent/context.py#L206):
     - In `build_evaluation_prompt()`, tell Main evaluator to verify digit-exact expression fidelity on arithmetic GUI steps.
     - In `_CAPABILITY_GUIDE` and `build_replan_prompt()`, forbid hardcoding numeric verification results or `"Match confirmed"` via `write_file` — always require `run_powershell` to dynamically evaluate expressions.

---

## 4. Verification Criteria Before Moving to Batch 4 (Model Speed Tuning)

1. **Automated Unit Tests (`0` regressions + new coverage):**
   - Existing suites remain 100% green: `agent/tests/`, `browser_agent/tests/`, `desktop_agent/tests/`.
   - New unit tests added for:
     - `page_text_preview[:16000]` + `verify_completion[:16000]` + head/tail preview (`3.1`)
     - `CONTENT_JS` retaining `.sidebar` / `.infobox` (`3.1`)
     - `resolve_evidence` unique 8-char prefix + `done_rejections` hard cap across `switch_tab` (`3.2`)
     - `scroll_to_text` non-crash on hidden/missing match + `read_page_content(section=...)` (`3.3`)
     - `MAIN` handoff enrichment + `INSUFFICIENT_UPSTREAM_DATA` + `ContextVar` logging + `_verify_files_on_disk` `content_preview` (`3.4`)
     - `Draft` plan `requires_human_approval=False` vs `Send` (`3.7`) + `+90s` non-GUI finish grace (`3.8`)
     - `VerificationManager.required_action_ids` ignoring `"Upstream task data:"` while preserving existing Batch 2 assertions (`3.5`).
2. **Live Benchmark Re-Run (`Tasks 7–12` + `--quick` regression):**
   - **Task 7:** `gmail_digest.txt` mentions real Inbox senders/subjects (`passport.admin`, `Epic Games`, etc.) and `trace.jsonl` captures `s4`.
   - **Task 8:** Runs through `BrowserAgent` cleanly and verifies Gmail Draft without triggering HITL cancel.
   - **Task 9:** Finishes `< 120s` with `<= 1` `done()` check (`repo_comparison.md` on Desktop).
   - **Task 10:** Completes without 10s `scroll_to_text` timeouts, saving `JaipurGuide` image + `jaipur_guide.txt`.
   - **Task 11:** Calculator computes `6,360` (or rejects dropped digit cleanly) and PowerShell dynamically evaluates `125 * 48 + 360 = 6360`.
   - **Task 12:** Extracts all 3 PyPI packages cleanly and finishes saving `pypi_comparison.md` well under `900s`!
3. **Only after `12/12` passes cleanly → Batch 4 (Speed & Cost Tuning):** Test faster models (`zai.glm-4.7-flash` on Desktop PowerShell, Main evaluations, routine Browser actions) and prompt-cache prefix stabilization.
