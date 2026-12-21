# Investigation Report: Last MainAgent Run (`56060282`)

> **Date:** 19 December 2026
> **Run inspected:** [`56060282-7af4-4917-a410-55ce8ea229b9`](file:///c:/d/Codes/Atlas/data/main-runs/56060282-7af4-4917-a410-55ce8ea229b9/result.json)
> **Task:** Find 3 images of famous Indian tourist destinations, save them in a desktop folder named `India Tourist Places`, rename each image, and write a text file with names and locations. *(Hint from user: right-click an image and tap Save Image.)*
> **Result:** **FAILED** after **19 min 52 sec** (`1,192.3 s`). Only step `s1` of 4 completed (finding URLs). **0 images downloaded. 0 desktop folder created. 0 text file created.**

---

## Executive Summary (The Short Version)

You were right about every single concern — and looking closely at the trace and code turned up **concrete bugs** behind them.

The short version: **your LLM is not the main problem. The way the agents talk to it, feed it webpages, and handle errors is.**

Across 20 minutes, the system sent **3.82 million characters (~955k tokens)** in **51 LLM calls**.
- **83.2%** of the total time (`991.5 s`) was spent waiting for the LLM.
- **11.7%** (`139.7 s`) was spent reading big pages / taking screenshots / Python overhead.
- **4.6%** (`55.0 s`) was running browser tools — and `40 s` of that was just 4 timeouts. Actual useful browser work took **~15 seconds (1.3%)**.

Because the `MainAgent` only checked its 15-minute (`900 s`) clock *between* steps — and `WorkerAdapter` forgot to subtract elapsed time when giving each retry a 10-minute budget — the run blew past 15 minutes and stopped the moment `s1` finally passed on Attempt 3.

---

## 1. Where the Time and Prompt Size Actually Went

### Timeline of the run

```mermaid
flowchart LR
    P["MainAgent Plan (40.4s)"] --> A1["s1 Attempt 1: 6 steps (146.9s) - COMPLETED, no URLs"]
    A1 --> E1["Audit 1 (27.4s) - REJECTED: missing URLs"]
    E1 --> A2["s1 Attempt 2: 23 steps (601.2s) - FAILED: timeout"]
    A2 --> A3["s1 Attempt 3: 15 steps (359.8s) - COMPLETED with URLs"]
    A3 --> E3["Audit 3 (10.4s) - ACCEPTED"]
    E3 --> X["Time budget exceeded (1192s vs 900s limit) - s2, s3, s4 NEVER ran"]
```

### Exact numbers across the whole run

| Part | Wall Time | LLM Time | LLM Calls | Prompt Chars Sent | Real Tool Time | Overhead (DOM/screenshots) | Outcome |
|---|---:|---:|---:|---:|---:|---:|---|
| MainAgent (plan + 2 audits) | — | `78.2 s` | 3 | `30,716` | — | — | Ran over 900s limit |
| `s1` Attempt 1 ([trace](file:///c:/d/Codes/Atlas/data/browser-runs/41e03326df3f4fcaa8aabc1ed97c281c/trace.jsonl)) | `146.9 s` | `129.9 s` | 7 | `384,032` | `4.5 s` | `12.5 s` | Rejected (no image URLs) |
| `s1` Attempt 2 ([trace](file:///c:/d/Codes/Atlas/data/browser-runs/3a95e677054a4924b45756785a573481/trace.jsonl)) | `601.2 s` | `490.3 s` | 24 | `2,124,125` | `18.9 s` | `92.0 s` | Timeout at 600s |
| `s1` Attempt 3 ([trace](file:///c:/d/Codes/Atlas/data/browser-runs/0c0e1417f5134c3f8025a34c26d614af/trace.jsonl)) | `359.8 s` | `293.1 s` | 17 | `1,283,012` | `31.6 s` | `35.1 s` | Accepted (too late) |
| **Grand Total** | **`1,192.3 s`** | **`991.5 s` (83.2%)** | **51** | **`3,821,885`** | **`55.0 s` (4.6%)** | **`139.7 s` (11.7%)** | **FAILED (1/4 steps)** |

*(Note: Individual attempt wall times exclude ~6s of Python/browser disconnect gap between attempts.)*

### Where those 3.82 million characters came from

In the 44 main `BrowserAgent` step calls, **almost 80% of every prompt was repeated bloat**, not new information:

| Piece inside each prompt | Total Chars | Share | Why it's so big |
|---|---:|---:|---|
| `interactive_elements` (DOM) | `1,420,738` | **37.2%** | Sends full Python `ElementNode` JSON (~**567 chars per button/link**) and repeats fields (`href`, `type`, `role`, `label`, `placeholder`) **twice** — once at top level and once inside `attributes`, plus booleans that are always `true` ([observation.py](file:///c:/d/Codes/Atlas/browser_agent/observation.py#L182-L211), [context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L206-L208)). |
| `available_tools` (40 tools) | `882,508` | **23.1%** | All 40 tool definitions (**20,057 chars** every single step!) are stuffed inside the **user** JSON message ([context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L106)), even on `chrome://new-tab-page/` and even tools you never need there (`upload_file`, `drag`, `inspect_editor`). Putting changing data + tools in the user message also breaks prompt caching. |
| Conversation `history` | `677,387` | **17.7%** | Keeps up to 12 messages / **50,000 chars** ([message_manager.py](file:///c:/d/Codes/Atlas/browser_agent/message_manager.py#L7-L44)). Raw `read_page_content` dumps (`9k–11k` chars each) stay inside history across multiple turns, *and* `recent_actions` repeats the last 8 actions again inside the same prompt ([context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L67-L89)). |
| Everything else (`page_text`, system prompt, tabs, frames, `recent_actions`, etc.) | `810,536` | **21.2%** | Mostly normal, though `frames`, `editor_signals`, and `tabs` repeat every step even when unchanged. |
| MainAgent (3 calls) | `30,716` | **0.8%** | Call #3 spiked to **23,972 chars** (6,606 tokens) solely because raw duplicated Playwright `ElementHandle.click` timeout logs were dumped into `worker_report.errors` ([trace.jsonl](file:///c:/d/Codes/Atlas/data/main-runs/56060282-7af4-4917-a410-55ce8ea229b9/trace.jsonl#L19)). |

Even on a **blank New Tab page** (0 DOM elements!), Step 1 sent **26,966 chars** of user JSON + **2,129 chars** of system prompt. On Google Images, a single request reached **112,911 chars (~28k tokens)**.

### Three extra hidden time leaks found in the code

1. **No remaining-time check for workers:** [`WorkerAdapter._build_worker_budget`](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L40-L47) computes `min(600, state.max_time_seconds)` without subtracting `elapsed`. That's why Attempt 3 ran for 6 minutes when MainAgent was already near its 15-minute ceiling (`900 s`, [agent_state.py](file:///c:/d/Codes/Atlas/agent/agent_state.py#L195)).
2. **Fake parallel lock:** `s2` ("Create folder on desktop") had `dependencies: []` so it *should* have run in parallel with `s1`. It didn't, because both `s1` and `s2` had `requires_gui=True`, and [`_can_acquire_locks`](file:///c:/d/Codes/Atlas/agent/execution.py#L272-L279) blocks all GUI tasks when another GUI task is running. Creating a folder via PowerShell doesn't need the screen/mouse at all.
3. **Heavy PNG screenshots:** [`ToolRuntime.capture`](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L553-L565) saves lossless full-viewport PNGs (`page.screenshot(scale="css")`) and sends them base64-encoded. That bloats `trace.html` to **20.8 MB**, slows down the vision model, and caused one `10 s` timeout waiting for fonts to load in Attempt 2 Step 8.

*(Side note: browser tabs from Attempt 2 also stayed open and silently leaked into Attempt 3. That actually helped Attempt 3 find Mysore Palace and Golden Temple quickly — purely by accident.)*

---

## 2. MainAgent Planning Problems

Your instinct here is spot on. MainAgent made four clear planning mistakes in [`trace.jsonl`](file:///c:/d/Codes/Atlas/data/main-runs/56060282-7af4-4917-a410-55ce8ea229b9/trace.jsonl#L5):

1. **Instructions contradicted `expected_outcome` in `s1`:**
   - `s1.instructions` said: *"Note down the names and locations of each destination for later use"* — it **never asked for image URLs**.
   - `s1.expected_outcome` said: *"and their image URLs/locations on the webpage"*.
   - Attempt 1 followed `instructions`, succeeded cleanly, and got **rejected by MainAgent's own audit** — wasting **174 seconds** immediately!
2. **Unachievable `s3` plan (following the user's hint too literally):**
   - `s3` told `BrowserAgent`: *"Right-click on the image and select 'Save image as'"*.
   - **Atlas's `BrowserAgent` has no tool to click Chrome's native OS right-click menu or Windows' "Save As" dialog, and no `download` tool.** Even if `s1` had finished in 10 seconds, `s3` was set up to fail or flounder.
   - **Practical rule:** Treat user hints like *"right click and save image"* as **optional human-style fallback hints**, not rigid orders — when `DESKTOP` can download direct URLs (like `images.pexels.com/...`) via PowerShell (`Invoke-WebRequest` / `curl`) in under 1 second and verify the file isn't empty or an HTML error page. *(Keep browser download/right-click fallback only if a site blocks direct HTTP download with 403/cookies.)*
3. **Unnecessary 4-step split + fluff:**
   - `"Open Chrome browser"` is wasted text (`BrowserAgent` already owns Chrome).
   - `s2` ("create folder") didn't need to be its own GUI step. This task really wants a **2-step DAG**:
     - `s1` (`BROWSER`): Find 3 distinct famous Indian destinations with verified direct image URLs (`name`, `location`, `image_url`, `source_url`) saved to one JSON file.
     - `s2` (`DESKTOP`, non-GUI PowerShell): Create `Desktop\India Tourist Places`, download all 3 images, verify each is a real image file (>0 bytes, valid extension/header), write `Destinations_Info.txt`.
4. **No structured output requirement or smart retry diagnosis:**
   - `s1` didn't ask for exact fields (`name`, `location`, `image_url`, `source_url`).
   - When retrying, [`WorkerAdapter`](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L84-L87) pasted only `retry_feedback[-1]` — which on Attempt 3 was a raw multi-kilobyte timeout dump instead of a short diagnosis telling it what worked, what failed, and what tabs were already open.

---

## 3. Why BrowserAgent Wasted So Many Steps (and What "Smart" Looks Like)

The trace showed **four specific code bugs** that kept pushing `BrowserAgent` into pointless loops:

### Bug A: `find_elements('img')` strips `src` and `alt`!
In Attempt 2 Steps 5 and 13, `glm-5` had the **exact right idea**: inspect `<img>` elements directly to grab their URLs.
Unfortunately, [`find_elements`](file:///c:/d/Codes/Atlas/browser_agent/tools/inspection_tools.py#L108-L116) only returns `tag`, `text`, `label`, `role`, `element_ref`, `editable`, and `href`. **It throws away `src`, `srcset`, `currentSrc`, and `alt`.** So the tool returned useless empty entries.

### Bug B: `evaluate()` rejects standard multi-line JS and hides the real error!
In Attempt 2 Steps 6 and 14, `glm-5` tried the next smartest shortcut: run JavaScript to collect `{src, alt, width, height}` from all images on the page:
```js
const images = Array.from(document.querySelectorAll('img'))...;
return JSON.stringify(images, null, 2);
```
Look at [`evaluate()`](file:///c:/d/Codes/Atlas/browser_agent/tools/inspection_tools.py#L222-L240):
- It passes `code` straight to CDP `Runtime.evaluate` as an `expression` — which **throws a SyntaxError on top-level `return`**.
- On error, line 238 returns only `exceptionDetails.get("text")`, which is literally `"Uncaught"`, throwing away `exceptionDetails.exception.description` (`"SyntaxError: Illegal return statement"`).
- So the model got `"VALIDATION_ERROR: Uncaught"` twice with zero clue why, and went back to clicking thumbnails one by one.

### Bug C: Blind ping-pong loop between text model and vision model
Look at Attempt 3 Steps 4–10 on Pexels (a popup modal `ReactModalPortal` was open and blocking clicks behind it):
1. Step 4 (`glm-5`, **text-only**): clicks `element_ref 42` behind the modal → `10 s` timeout → sets `last_semantic_failed = True` ([execution.py](file:///c:/d/Codes/Atlas/browser_agent/execution.py#L429-L441)).
2. Step 5 (`qwen3-vl`, **vision**): gets the screenshot, clicks `(550, 700)` on the modal → `page.mouse.click` returns `success=True` **without checking if the page actually changed** → resets `last_semantic_failed = False` ([execution.py](file:///c:/d/Codes/Atlas/browser_agent/execution.py#L454)) and **clears `pending_image = None`** ([context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L40)).
3. Step 7 (`glm-5`, **blind again!**): clicks `element_ref 53` behind the *same* modal → `10 s` timeout!
4. Step 8 (`qwen3-vl`): clicks `(930, 460)` → modal still open → `success=True`!
5. Step 9 (`glm-5`, **blind again!**): clicks `element_ref 53` again → `10 s` timeout!
6. Step 10 (`qwen3-vl`): clicks `(930, 460)` again!
7. Step 11 (`glm-5`): *finally* presses `Escape` and finishes!

Attempt 2 had the same blindness problem: `glm-5` took a screenshot → `qwen3-vl` clicked `(580, 250)` → `glm-5` lost the screenshot next turn → took another screenshot → `qwen3-vl` clicked the **exact same `(580, 250)`** again!

### Bug D: `LoopGuard` missed half the loops and gave bad advice when it fired
In [`loop_guard.py`](file:///c:/d/Codes/Atlas/browser_agent/loop_guard.py#L16-L42):
- `same_action` compares raw `repr(arguments)`, which includes changing `observation_id` and `screenshot_id` UUIDs — so identical repeated clicks look "different".
- When `loop_warning` finally fired on Attempt 3 Steps 9 and 10, it told the model: *"Switch interaction level (accessibility, keyboard, or **screenshot**)."* That nudged it straight back into the screenshot loop instead of telling it a modal was intercepting pointer events (`Escape` or close button)!

### How a smart search should work (2–3 steps, not 44)
- **Bad target:** Google Images (350–380 noisy buttons like `Save ...`, base64 thumbnail blobs, dynamic side panel, slow screenshots).
- **Good general approach (not hardcoded to one website):**
  - Prefer direct image/media sources (e.g., Wikimedia Commons, Pexels, Unsplash) or query image metadata directly from the DOM (`img[src]`, `alt`, parent `<a href>`) via a working `evaluate` / `find_images` helper — **without clicking into 3 separate pages one by one**.
  - On Attempt 2's Pexels search results page, all 3 photo links and image URLs were already in the page DOM! One working JS extraction returns 10 candidates with dimensions and `alt` text in **<1 second**.
  - *(Longer-term option:)* If a task just needs public facts or stock image URLs and doesn't need logged-in browser interaction, a lightweight **search/HTTP tool** can do `s1` in 1–2 seconds without launching Chrome at all.

---

## 4. Do You Need a More Powerful LLM? (Honest Assessment)

**Short answer: Probably NOT for intelligence right now. First fix the bugs above, *then* test faster/unified models.**

### What you are actually running right now (from `.env` and traces)
- Endpoint: `https://bedrock-mantle.us-east-1.api.aws/v1` (AWS Bedrock Mantle, OpenAI-compatible)
- `PLANNING_MODELS` & `EXECUTION_MODELS_FULL`: `openai/zai.glm-5` (fallback `zai.glm-4.7`)
- `EXECUTION_MODELS_FAST`: `openai/zai.glm-4.7-flash` *(configured in `.env`, **not used** by MainAgent or BrowserAgent execution!)*
- `ATLAS_VISION_MODEL`: `openai/qwen.qwen3-vl-235b-a22b-instruct`

### Why upgrading to a "bigger brain" alone won't save you
`zai.glm-5` is already a large frontier-class MoE model (**744B total / 40B active parameters**, strong at coding, planning, and tool use — per [Z.ai / Hugging Face](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQGVj0fQzxfwgNVBsejOPLuqOQmrD130yL9QE6Jcq1Rdx1p9bcdeJl2bQ4cn6E23Xb6sXTt0ycN8AsY1TYmU0kEjoYqkwx0Ef_BiFyexwmFxaSiwvkvGDw4Cw==) and [AWS Bedrock docs](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQFp3bspsJ-xnrLqFc7OPtLFgkpN5S-XWRkPDAA-W-cAF7gu9SYmKTumDK78PYkbipyliltjAki2SJGZYEefQx9nyQ9J-2XZWpdLN8pfX_B80mb1aEVNSyAr_IahoMKLLL8i-RfWCnukOwl3uT14lUIrDJmPGbCiyoFAEOeL_vX-UG7SUbZUv9Yiyw==)). It did *not* fail because it wasn't smart enough — it actually tried the smartest moves (`find_elements('img')`, JS extraction, pressing `Escape`) and **got tripped by the harness every time**.

### What *is* concerning about the current model setup (measured!)

Look at the actual latency swings in this trace:

| Model | Calls | Min | Median | Max | Total |
|---|---:|---:|---:|---:|---:|
| `zai.glm-5` (Main + Browser) | 45 | `1.8 s` | `15.2 s` | `48.9 s` | **`824.6 s`** |
| `qwen.qwen3-vl-235b-a22b-instruct` | 6 | `15.2 s` | `17.2 s` | `66.8 s` | **`166.8 s`** |

Look how erratic `zai.glm-5` was on MainAgent:
- Planning (`654` prompt tok, `794` comp tok): **`40.4 s`** (`19.6 tok/s`)
- Audit 1 (`941` prompt tok, `145` comp tok): **`27.4 s`** (**`5.3 tok/s`**!)
- Audit 3 (`6,606` prompt tok, `208` comp tok): **`10.4 s`** (`20.0 tok/s` — *faster* despite 7× more input!)

**What I can and cannot prove about this (no bluffing):**
- **Proven:** There is big latency jitter / server queueing on `bedrock-mantle` (`us-east-1`) for both `zai.glm-5` and `qwen3-vl` (`66.8 s` barely stayed under the `75 s` hard timeout in [browser_agent/llm.py](file:///c:/d/Codes/Atlas/browser_agent/llm.py#L300)).
- **Unproven (needs measurement!):** I cannot tell from these traces whether hidden "thinking/reasoning" tokens contributed to slow `zai.glm-5` calls, because [`browser_agent/llm.py`](file:///c:/d/Codes/Atlas/browser_agent/llm.py#L351-L359) **does not log `usage` tokens at all**. MainAgent's `completion_tokens` roughly match visible JSON length (`3,439 chars ≈ 794 tok`), which points more toward endpoint queueing/jitter than massive hidden thinking — though newer GLM-5 variants on Bedrock do have configurable `reasoning_effort` (`low` / `medium` / `high` / `max`) that affects latency ([AWS Bedrock docs](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQFTAZ4Vl_OP4X71jaYOZAMdSF6f2s8K8aq-BcnhKa5VNUedGVG48PLCMiqXf69yJRLI7646tgBmFEJdoDREWGN3j2XZWpdLN8pfX_B80mb1aEVNSyAr_IahoMKLLL8i-RfWCnukOwl3uT14lUIrDJmPGbCiyoFAEOeL_vX-UG7SUbZUv9Yiyw==)). Logging `usage` + `reasoning_tokens` + Time-To-First-Token will settle this in one run.

### Two model changes actually worth testing *after* fixing the bugs
1. **Use a fast model for routine steps / audits / verification:** Put your existing `EXECUTION_MODELS_FAST` (`zai.glm-4.7-flash`) to work on simple browser actions, audits, and completion checks — save `zai.glm-5` for planning, tricky failures, and synthesis. (Measure accuracy on 5–8 test tasks first so you don't trade away reliability.)
2. **Test a single unified vision+text model (VLM) for BrowserAgent:** Splitting `glm-5` (blind) and `qwen3-vl` (sees screenshots only after failure) directly caused the ping-pong loop and extra `screenshot()` round-trips. Check which multimodal models are actually enabled in your Bedrock Mantle account (`GET /v1/models`) — e.g., Claude Sonnet/Haiku, Amazon Nova, or newer multimodal GLM-5.x if available on your endpoint — and benchmark a unified VLM against the split setup once prompts are slimmed down. *(Do **not** blindly assume a specific model ID is enabled in your account without checking first!)*

---

## 5. Quality of Handoffs Between Agents (Richer Info, Fewer Words)

You spotted something very important here. Currently, agents hand off **long, noisy, sometimes contradictory prose** instead of tight, structured packets:

### What went wrong in this run
- **MainAgent → `s1`:** Mixed fluff (`"Open Chrome browser"`, login-profile boilerplate on a public page) with a contradiction (instructions omitted URLs, `expected_outcome` required them).
- **`s1` → MainAgent (Audit):** Sent the **same 3 destinations three times** in one prompt (in `summary`, again under `"Saved report"` inside `summary`, and again in **two** almost-identical files: `indian_tourist_destinations.md` and `indian_tourist_destinations_final.md`), plus **17,000+ chars of raw duplicated Playwright click-timeout logs**.
- **MainAgent → `s1` (Retry):** Pasted the raw Playwright stack trace into `instructions` as `"CORRECTION FROM PREVIOUS ATTEMPT: ..."`. That wastes tokens and distracts the model from the real issue.

### Concrete Before vs After

**MainAgent → BrowserAgent (`s1`):**

*Before (~165 words, contradictory + fluff):*
> `instructions`: Open Chrome browser; Search for 'famous tourist destinations in India images'; Identify 3 different famous destinations...; Note down the names and locations...; Navigate to the target URL and inspect the loaded page before requesting login help...
> `expected_outcome`: List of 3 famous Indian tourist destinations identified with their names and locations, and their image URLs/locations on the webpage

*After (~50 words, unambiguous + structured):*
```json
{
  "goal": "Find 3 distinct famous Indian tourist destinations with direct downloadable image URLs.",
  "output_file": "destinations.json",
  "output_schema": [{"name": "str", "location": "City, State", "image_url": "direct https image URL", "source_url": "page URL"}],
  "done_when": "3 entries in destinations.json; each image_url is direct HTTP(S) (not data:/base64 or search thumbnail).",
  "hint": "Direct stock/open photo sites (e.g. Wikimedia, Pexels) are much faster than Google Images."
}
```

**Worker → MainAgent (Retry / Audit digest):**
- Strip Playwright call logs down to **1 line** (`"ElementHandle.click timed out: <img> in ReactModalPortal intercepted pointer events"` — ~90 chars instead of 17,000 chars!).
- Register **one canonical deliverable** (or overwrite `destinations.json` instead of emitting both `...md` and `...final.md`).
- Include `open_tabs: [{title, url}]` and a 1-line `state_note` on retries so the next attempt doesn't re-search blindly.

This follows the standard orchestrator-worker "handoff contract" pattern: strict schema, need-to-know state isolation, and concise failure digests instead of raw transcripts (see [context engineering best practices](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQEbCrFjsXEBlZ7BIyaeOvGTXb_rG12KEzPeYqGzI--e7OvqxZEnfSoD8gA-E-zOzzTT-IWXOUydZEfpbSww_cJktvaJ8qKTniTJKjROV3yQGq3nsvhkjR29OaRX2ABgh5q_mw5gFKvYdyuZvQ9awNGRqxwn3iJ0GJ-RmA==) and [multi-agent contract design](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQGyCchtbL_iXC_pBIwJZ5T4bK53MFrh6AcdBRjzAsj5fV4032tLXFq8UW1GNqHg4q9HCG1XUz57RBMWzqadlpCYhq-xy73pZxlQitze07VfuMLFvZbpUna9YV85hfEAVsTZpkB-)).

---

## 6. Action Plan (Only High-Confidence Changes First)

I grouped ideas by **how certain** I am that they will help. Try **Batch 1** first — they are small, surgical fixes to real bugs we saw in your code. Re-run the exact same task *after* Batch 1 before touching models.

### Batch 1 — High Certainty, Low Effort (Fix Real Bugs First)

Quick overview (full details for every item are right below):

| # | Change | Where | Expected Effect |
|---|---|---|---|
| 1 | **Fix `evaluate()` + show real JS errors** | [inspection_tools.py](file:///c:/d/Codes/Atlas/browser_agent/tools/inspection_tools.py#L222-L247) | Lets the agent extract 3 image URLs in 1 call instead of clicking through pages for 15 minutes. |
| 2 | **Return `src`, `alt`, and dimensions from `find_elements()`** | [inspection_tools.py](file:///c:/d/Codes/Atlas/browser_agent/tools/inspection_tools.py#L77-L136) | Fixes `find_elements('img')` returning blank/useless entries. |
| 3 | **Compact DOM serialization** | [context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L144-L208) | Cuts `interactive_elements` from ~567 chars/element down to ~60–90 chars (**~80–85% smaller**). |
| 4 | **Move `available_tools` out of the user JSON** | [context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L12-L106), [message_manager.py](file:///c:/d/Codes/Atlas/browser_agent/message_manager.py#L12-L50), [trace_viewer.py](file:///c:/d/Codes/Atlas/browser_agent/trace_viewer.py#L522) | Cuts ~880k chars of shifting prompt noise and sets up prompt caching. |
| 5 | **Log `usage` tokens + TTFT in `BrowserAgent`** | [browser_agent/llm.py](file:///c:/d/Codes/Atlas/browser_agent/llm.py#L338-L360) | Stops flying blind on token usage, cache hits, and possible hidden thinking tokens. |
| 6 | **Subtract elapsed time from worker budget + shorten raw errors** | [worker_adapter.py](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L40-L47), [worker_adapter.py](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L212-L227) | Prevents 20-min overruns on a 15-min budget and cuts Audit 3's 24k-char prompt down to ~3k chars. |
| 7 | **Fix `LoopGuard` + detect open modals + verify coordinate clicks** | [loop_guard.py](file:///c:/d/Codes/Atlas/browser_agent/loop_guard.py#L9-L44), [models.py](file:///c:/d/Codes/Atlas/browser_agent/models.py#L241-L272), [observation.py](file:///c:/d/Codes/Atlas/browser_agent/observation.py#L292-L314), [execution.py](file:///c:/d/Codes/Atlas/browser_agent/execution.py#L429-L519) | Eliminates the 7-step `glm-5 ↔ qwen3-vl` ping-pong loop behind overlays/modals. |

---

#### Batch 1.1 — Fix `evaluate()` and surface real JavaScript errors

- **What is the problem:**
  In Attempt 2 Steps 6 and 14, `glm-5` wrote completely normal JavaScript like:
  ```js
  const images = Array.from(document.querySelectorAll('img'))...;
  return JSON.stringify(images, null, 2);
  ```
  It failed **twice** with `VALIDATION_ERROR: Uncaught`. Two bugs in `InspectionTools.evaluate()` caused this:
  1. CDP's `Runtime.evaluate` runs `code` as a standalone **expression**, not a function body — so any top-level `return ...;` crashes with `SyntaxError: Illegal return statement`.
  2. Line 238 only reads `exceptionDetails.get("text")`, which Chrome sets to the generic word `"Uncaught"`, throwing away the real error message stored in `exceptionDetails.exception.description`.

- **What is the fix:**
  1. Update `evaluate()` so if `code` has a top-level `return`, it automatically wraps it in `(() => { <code> })()` (or falls back to wrapping if the first `Runtime.evaluate` hits `Illegal return statement`, which is even safer because it won't accidentally wrap valid expressions like `document.title`!).
  2. Read the real JS error message from `exceptionDetails.get("exception", {}).get("description")` before falling back to `exceptionDetails.get("text")`.
  3. Clarify the docstring slightly so the LLM knows expressions or `return` statements both work (and that small JSON-serializable results are preferred).

- **Specific things to change:**
  - File: [browser_agent/tools/inspection_tools.py](file:///c:/d/Codes/Atlas/browser_agent/tools/inspection_tools.py#L222-L247), function `InspectionTools.evaluate(self, code: str)`.
  - Lines `227–239`:
    ```python
    def _run_eval(expr: str):
        return cdp.send(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": False,
                "timeout": 5000,
            },
        )

    result = _run_eval(code)
    exc = result.get("exceptionDetails")
    if exc:
        desc = (exc.get("exception") or {}).get("description") or exc.get("text") or ""
        if "Illegal return statement" in desc:
            result = _run_eval(f"(() => {{\n{code}\n}})()")
            exc = result.get("exceptionDetails")
    if exc:
        msg = (exc.get("exception") or {}).get("description") or exc.get("text") or "JavaScript failed"
        raise ValueError(str(msg)[:500])
    ```
  - Also check lines `240–245`: leave the `promise` rejection as-is (keeps it synchronous and predictable).
  - *Gotcha:* If the LLM sends `const x = 1; return x;` twice or declares `const images = ...` at top level without `return`, `Runtime.evaluate` can throw `Identifier 'images' has already been declared` on a second call if it runs in the global scope! Wrapping code that contains `const`/`let`/`return` inside `(() => { ... })()` (or retrying on `SyntaxError: has already been declared`) avoids global variable clashes too. *Safer check:* if `code` fails with `"Illegal return statement"`, wrap and retry once; also note in the docstring `"Wrap statements in (() => { ... })() or use return."`

- **What will happen after the change:**
  - Multi-line extraction snippets (`const imgs = ...; return ...;`) work on the **first try**.
  - On pages like Pexels/Wikimedia/Unsplash, the agent can grab 3+ destination names, page links, and full image URLs in **1 single tool call (~0.2 s)** instead of clicking into 3 separate pages and going back.
  - Whenever JS genuinely has a typo (e.g., `document.querySelctor`), the model sees the real error (`TypeError: document.querySelctor is not a function`) and fixes it in 1 turn instead of guessing blindly.

---

#### Batch 1.2 — Return image & link metadata from `find_elements()`

- **What is the problem:**
  In Attempt 2 Steps 5 and 13, `glm-5` called `find_elements(selector='img', limit=30)` and `find_elements(selector="img[src*='.jpg']...", limit=20)`. Because `find_elements()` only serializes `tag`, `text`, `label`, `role`, `element_ref`, `editable`, and `href`, **every `<img>` came back without `src`, `currentSrc`, `alt`, or dimensions**! So the tool worked technically (`ok=True`), but gave the agent zero image URLs.

- **What is the fix:**
  Include useful lightweight fields **only when present** (so non-image calls stay compact!):
  - For `<img>` (or elements with `src`): `src` (prefer `currentSrc` or `src`, skip giant `data:image/...` base64 blobs — replace with `"[data-uri]"`!), `alt`, `width`, `height` (`naturalWidth`, `naturalHeight`), and nearest parent link `parent_href` (so on a photo grid, 1 call gives *both* the image URL and the photo page URL!).
  - Skip `data:` strings longer than ~80 chars so a Google Images call doesn't dump 50 KB of base64 into the prompt!
  - Optionally add a tiny `attrs` parameter? Actually you don't even need a new parameter for Batch 1 — auto-including `src`/`alt`/`size`/`parent_href` on `img` tags and `title` when `text` and `label` are empty works with the agent's existing habits!

- **Specific things to change:**
  - File: [browser_agent/tools/inspection_tools.py](file:///c:/d/Codes/Atlas/browser_agent/tools/inspection_tools.py#L108-L116), inside `InspectionTools.find_elements(self, selector: str, limit: int = 20)`.
  - Replace the returned object in `eval_on_selector_all` with:
    ```js
    const isImg = e.tagName === 'IMG';
    const rawSrc = isImg ? (e.currentSrc || e.getAttribute('src') || '') : (e.getAttribute('src') || '');
    const safeSrc = rawSrc.startsWith('data:') ? '[data-uri]' : rawSrc.slice(0, 500);
    const parentLink = isImg ? e.closest('a[href]') : null;
    const item = {
        tag: e.tagName.toLowerCase(),
        text: (e.getAttribute('type') === 'password' ? '' : (e.innerText || e.value || '')).slice(0, 300),
        label: e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.getAttribute('alt') || '',
        role: e.getAttribute('role') || '',
        element_ref: ref,
        editable: Boolean(e.isContentEditable || ['INPUT', 'TEXTAREA'].includes(e.tagName)),
        href: (e.getAttribute('href') || '').slice(0, 500)
    };
    if (isImg || safeSrc) {
        item.src = safeSrc;
        item.natural_size = isImg ? [e.naturalWidth || 0, e.naturalHeight || 0] : null;
        if (parentLink) item.parent_href = (parentLink.getAttribute('href') || '').slice(0, 500);
    }
    return item;
    ```
  - Also update the docstring on line `78` to mention: `"Includes src, natural_size, alt (as label), and parent_href for images."`
  - Existing tests to run after: [test_hybrid_agent.py](file:///c:/d/Codes/Atlas/browser_agent/tests/test_hybrid_agent.py#L796-L800) (`#dropdown [role='listitem']`) and [run_tools_smoke.py](file:///c:/d/Codes/Atlas/browser_agent/tests/run_tools_smoke.py#L54) — neither breaks because `src`/`natural_size`/`parent_href` are only added for images.

- **What will happen after the change:**
  - `find_elements('img', limit=20)` immediately returns clickable refs, descriptions (`alt`), dimensions (`[4000, 6000]` vs `[16, 16]` icons!), direct URLs (`https://images.pexels.com/...`), and parent page links — while hiding useless base64 thumbnails (`[data-uri]`).
  - The model stops wasting extra calls clicking into each photo page or trying `read_page_content()` to hunt for URLs.
  - Note: on Google Images specifically, thumbnails are still mostly `data:` or `encrypted-tbn0.gstatic.com`, so `[data-uri]` instantly teaches the model "no direct full-size URLs here — move to a direct photo site or open the image preview/source link."

---

#### Batch 1.3 — Compact DOM serialization (cut prompt size ~80–85% on elements)

- **What is the problem:**
  In this run, `interactive_elements` alone was **1,420,738 characters (37.2% of all prompts!)**. Right now [context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L206-L208) calls `element.model_dump()` on every `ElementNode`. One button looks like **~567 chars**:
  ```json
  {"element_ref":0,"tag_name":"div","text":"","role":"button","label":"Save Must visit...","placeholder":"","type":"","href":"","is_editable":false,"frame_id":"main","attributes":{"href":"","type":"","name":"","id":"","placeholder":"","aria_label":"Save Must visit...","role":"button"},"is_interactive":true,"is_visible":true,"in_viewport":true,"bounding_box":{"x":1229,"y":1097,"width":20,"height":20}}
  ```
  Half of it is empty strings (`""`), repeated fields (`href`, `type`, `role`, `label`, `placeholder` appear twice!), and booleans that are almost always the same (`is_interactive: true`, `is_visible: true`, `frame_id: "main"`).

- **What is the fix:**
  Keep `ElementNode` rich **internally** in Python (because `trace.jsonl`, re-resolution in [base.py](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L43-L120), and tests still use the full model!). Only **format it compactly when sending it to the LLM** inside `ContextManager._observation()` — one readable line per element (like `browser-use`), omitting empty fields, default flags, and raw coordinates (unless debugging/needed).
  Example of the *exact same* element after compacting (**~45–75 chars**, ~8–10× smaller!):
  ```text
  [0] div role=button label="Save Must visit..."
  [37] a "Beautiful Mysore Palace" href="/photo/beautiful-mysore-palace-4134644/"
  [12] input type=search editable placeholder="Search" offscreen
  ```

- **Specific things to change:**
  - File: [browser_agent/context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L170-L215).
  - Add a helper `_format_element_compact(el: ElementNode) -> str`:
    ```python
    @staticmethod
    def _format_element_compact(el) -> str:
        parts = [f"[{el.element_ref}]", el.tag_name]
        if el.role and el.role != el.tag_name:
            parts.append(f"role={el.role}")
        if el.type:
            parts.append(f"type={el.type}")
        if el.is_editable:
            parts.append("editable")
        if el.frame_id and el.frame_id != "main":
            parts.append(f"frame={el.frame_id}")
        if not el.in_viewport:
            parts.append("offscreen")
        text = (el.text or "").replace("\n", " ").strip()[:100]
        label = (el.label or "").replace("\n", " ").strip()[:100]
        if label and label != text:
            parts.append(f'label="{label}"')
        if text:
            parts.append(f'"{text}"')
        if el.placeholder and el.placeholder != label:
            parts.append(f'ph="{el.placeholder[:60]}"')
        if el.href:
            href = el.href[:120]
            if not href.startswith("javascript:"):
                parts.append(f'href="{href}"')
        return " ".join(parts)
    ```
  - In `_observation()` line `206`, replace `"interactive_elements": [element.model_dump() ...]` with:
    ```python
    "interactive_elements": [
        ContextManager._format_element_compact(element)
        for element in observation.dom_elements
    ],
    ```
    *(Keep the key name `"interactive_elements"` so `_bounded_serialize()` lines `150–155` and any prompt wording stay valid without breaking anything!)*
  - In `_bounded_serialize()` line `150`, truncation by halving the list still works identically because it's still a `list`!
  - In `ContextManager._observation()`, also **skip empty/unchanged fields** you don't need on every step (e.g., omit `browser_errors` if empty, omit `accessibility_nodes` if empty, omit `editor_signals` booleans that are `0`/`false`).
  - *Gotcha:* Make sure `MessageManager.system_message` mentions in 1 short sentence: `"interactive_elements lines use format [ref] tag ...; pass ref as element_ref."`
  - *Gotcha:* Check `trace.jsonl` — `observation_captured` still records the **full** `ElementNode` objects (from [execution.py](file:///c:/d/Codes/Atlas/browser_agent/execution.py#L258)), so you lose zero debugging detail! Also check `bounding_box`: removing `bounding_box` from text prompts is safe because the LLM should click by `element_ref` (DOM) or by screenshot image pixels (Vision), never by guessing numbers from JSON bounding boxes.
  - Existing test to check: [test_hybrid_agent.py](file:///c:/d/Codes/Atlas/browser_agent/tests/test_hybrid_agent.py#L185-L186) and `#L632-L633` — verify it doesn't assert dict keys inside serialized `interactive_elements`.

- **What will happen after the change:**
  - On Attempt 2's 250-element Google Images page, `interactive_elements` drops from **~44k–50k chars** down to roughly **~12k–18k chars** (and on normal 80–120 element pages like Pexels, from **~35k–50k chars** down to **~5k–9k chars**!).
  - Across a run like `56060282`, you save roughly **~1.0–1.1 million prompt chars** on DOM alone.
  - More importantly, **the LLM reads cleaner text with far less clutter** — it spots the exact `[37] a "Beautiful Mysore Palace" href="..."` link immediately instead of hunting through 15 lines of empty JSON noise. *(Bonus: the current `MAX_STATE_CHARS = 80000` limit almost never gets hit, so fewer elements get chopped off!)*

---

#### Batch 1.4 — Move `available_tools` out of the user JSON (and make it cache-friendly)

- **What is the problem:**
  Right now [context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L106) puts `"available_tools": registry.describe()` inside the **changing user message on every single step**.
  - All 40 tool schemas total **20,057 chars (~5,000 tokens)**.
  - Across 44 steps in the last run, that alone sent **882,508 chars (23.1% of everything)** — even on a blank New Tab page!
  - Because tool schemas sit *after* `memory`, `plan`, `browser_state`, and `recent_actions`, the prefix changes every single step. **Even if your LLM provider supports prompt caching, it can never cache those 5,000 tokens.**

- **What is the fix:**
  Two clean options — pick **Option A first** (zero API-compatibility risk on Bedrock Mantle!), then test Option B in Batch 3:
  - **Option A (recommended right now — 100% safe):**
    1. Remove `"available_tools"` from the user JSON in `ContextManager.build_state_prompt()`.
    2. Serialize a **compact, static tool reference** once (only tool name + 1-line description + compact arg signature like `click(element_ref?:int, observation_id?:str, x?:float, y?:float, screenshot_id?:str, button?:'left'|'right'|'middle', click_count?:int, normalized?:bool) — <short doc>`) instead of verbose Pydantic JSON Schema (`$defs`, `anyOf`, `type: "null"`, `default: null`, `title: ...`!). That alone shrinks `20,057` chars down to **~4,000–5,500 chars (~4× smaller!)**.
    3. Append that static tool block to `MessageManager.system_message` (at the very top of every call, **never changing mid-run**) — so providers with prefix/prompt caching can cache **both** the rules and the tool list on every step after Step 1!
  - **Option B (test later in Batch 3):** Switch to native OpenAI `tools=[...]` function calling on `bedrock-mantle` once you verify how `zai.glm-5` and `qwen3-vl` handle `tools=` + `response_format` together. *(Some OpenAI-compatible endpoints reject combining `tools` and `json_object` or behave differently across models, which is why Option A is safer for Batch 1.)*

- **Specific things to change:**
  1. File: [browser_agent/tools/registry.py](file:///c:/d/Codes/Atlas/browser_agent/tools/registry.py#L40-L49) and `#L101-L106`:
     - Add `describe_compact(self, name: str) -> str` on `ToolDefinition` that reads `parameter_model.model_fields` (field name, simplified type, `?` if optional/has default) + 1st line of docstring + `[ends_batch]` tag if true.
     - Add `describe_compact(self) -> str` on `BrowserToolRegistry` (note: pass `include_all=True` if you want the system prompt to stay **100% static** across page capability changes — and keep runtime `_allowed()` enforcement in `execute()`! Or check which tools actually use `domains`/`capabilities` filters first so you don't advertise disallowed tools misleadingly).
  2. File: [browser_agent/message_manager.py](file:///c:/d/Codes/Atlas/browser_agent/message_manager.py#L7-L36):
     - Add optional `tools_spec: str = ""` parameter to `MessageManager.__init__`.
     - Append `"\n\nRegistered tools:\n" + self.tools_spec` to `system_message["content"]` when non-empty.
  3. File: [browser_agent/task_manager.py](file:///c:/d/Codes/Atlas/browser_agent/task_manager.py#L57-L78):
     - Create `registry = BrowserToolRegistry(session_manager)` before `message_manager`, and pass `tools_spec=registry.describe_compact()` into `MessageManager(task, tools_spec=...)`.
  4. File: [browser_agent/context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L106):
     - Delete `"available_tools": registry.describe() if registry else [],` from `payload`.
  5. File: [browser_agent/trace_viewer.py](file:///c:/d/Codes/Atlas/browser_agent/trace_viewer.py#L522):
     - Update the `"Available Tools"` card in `trace.html` so it doesn't show `0` (either remove that panel from user JSON parsing or show tool count from the system prompt / a metadata field).
  - *Gotcha:* Remember `output_schema` ([context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L107-L123)) is also static on every call! Moving `output_schema` into `system_message` right beside the tools spec gives you another ~670 chars/step saved and makes the static prefix even cleaner.

- **What will happen after the change:**
  - `available_tools` drops from **~20,057 chars** (in changing user JSON) to **~4,500 chars** (in static system prompt) — saving **~680k chars** across a 44-step run even *before* prompt caching, and **~880k chars of uncached input** once Bedrock/provider caching kicks in!
  - Step 1 on a blank New Tab page shrinks from `~29k` chars down to `~7k–8k` chars.
  - Because tool docs never shift inside the prompt, the model pays cleaner attention to the current page state.

---

#### Batch 1.5 — Log `usage` tokens + Time-To-First-Token (TTFT) in `BrowserAgent`

- **What is the problem:**
  Right now [`MainAgent`](file:///c:/d/Codes/Atlas/agent/llm.py#L310-L315) logs `prompt_tokens`, `completion_tokens`, and `total_tokens` — **but [`BrowserAgent`](file:///c:/d/Codes/Atlas/browser_agent/llm.py#L348-L360) throws `response.usage` away completely!**
  That's why we had to estimate tokens from character counts and couldn't tell:
  - How many tokens were cached vs freshly billed (`prompt_tokens_details.cached_tokens`).
  - Whether `zai.glm-5` spent time generating hidden thinking tokens (`completion_tokens_details.reasoning_tokens`).
  - Whether slowness comes from model queueing before the first byte vs slow token generation.

- **What is the fix:**
  Extract `usage` (including optional `cached_tokens` and `reasoning_tokens`) from `litellm.completion()`'s response and record it on every `LLM:response_received` event in `trace.jsonl` (and optionally sum it onto `BrowserAgentState` / `ExecutionMetadata` so `result.json` shows total tokens too!).

- **Specific things to change:**
  - File: [browser_agent/llm.py](file:///c:/d/Codes/Atlas/browser_agent/llm.py#L348-L360).
  - Inside `_call_with_meta()`, right after `choice = response.choices[0]`:
    ```python
    usage_obj = getattr(response, "usage", None)
    prompt_details = getattr(usage_obj, "prompt_tokens_details", None) if usage_obj else None
    completion_details = getattr(usage_obj, "completion_tokens_details", None) if usage_obj else None
    usage = {
        "prompt_tokens": int(getattr(usage_obj, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(usage_obj, "completion_tokens", 0) or 0),
        "total_tokens": int(getattr(usage_obj, "total_tokens", 0) or 0),
        "cached_tokens": int(getattr(prompt_details, "cached_tokens", 0) or 0),
        "reasoning_tokens": int(getattr(completion_details, "reasoning_tokens", 0) or 0),
    } if usage_obj is not None else {}
    ```
  - Pass `usage=usage` into `_record_event("LLM", "response_received", ..., usage=usage)`.
  - Also check if `choice.message` has `reasoning_content` (some Mantle/GLM endpoints return it as a separate attribute!) and record `reasoning_chars=len(getattr(choice.message, "reasoning_content", "") or "")` — **tiny 1-line check**, zero extra cost, and instantly answers the hidden-thinking question!
  - *(Note on TTFT:)* Since `stream=False` is used right now (`line 313`), you won't get true TTFT until/unless you enable streaming or run a small standalone benchmark script. Don't force streaming into Batch 1 (it adds parsing complexity) — just log `usage`, `cached_tokens`, `reasoning_tokens`, `reasoning_chars`, and `duration_ms` first!

- **What will happen after the change:**
  - Zero behavior change for the agent itself (completely safe!).
  - After **one** test run, you'll know for certain: exact tokens per step, exact cost ratio between Batch 1.3/1.4 before vs after, whether Bedrock Mantle is giving you prompt-cache hits, and whether `zai.glm-5` is burning hidden thinking tokens.

---

#### Batch 1.6 — Subtract elapsed time from worker budget + shorten raw error logs

- **What is the problem:**
  Two separate bugs in `agent/worker_adapter.py`:
  1. **Runaway worker budget:** Line 41 does:
     ```python
     remaining = max(60, min(600, state.max_time_seconds))
     ```
     It never subtracts `elapsed`! So even when `MainAgent` had already spent `820 s` out of its `900 s` budget (`80 s` left!), it handed Attempt 3 a fresh **`600 s` (10 min)** budget — causing the run to overshoot to **`1,192 s` (19m 52s)**.
  2. **17,000+ chars of raw error logs:** Lines 214–221 copy Playwright's full multi-line `Call log:` timeout tracebacks straight into `WorkerReport.errors`. Those raw logs then get dumped into **both**:
     - `MainAgent`'s audit prompt (`Audit 3` jumped from ~3k chars to **23,972 chars** / 6,606 tokens!), and
     - Attempt 3's `CORRECTION FROM PREVIOUS ATTEMPT:` instruction!

- **What is the fix:**
  1. Compute true `remaining_seconds` from `state.start_time` inside `_build_worker_budget()`. If less than ~15–20 seconds are left, don't start a brand-new retry at all (fail cleanly in `MainExecutionController`).
  2. Add a tiny `_compact_error_message(msg: str, limit: int = 260) -> str` helper in `worker_adapter.py` that keeps the **useful headline + intercepting element** (e.g., strips repeated `retrying click action` / `waiting for element` Playwright call-log lines!) and caps each error at ~260 chars — AND deduplicates identical error strings (notice Attempt 3 had the *same* click timeout repeated 3 times!).
  - Full untrimmed errors stay saved in `browser-runs/<id>/trace.jsonl` so you never lose debugging data!

- **Specific things to change:**
  1. File: [agent/worker_adapter.py](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L40-L54):
     - Import `from datetime import datetime, timezone` at top.
     - Replace line `41` with:
       ```python
       elapsed = (datetime.now(timezone.utc) - state.start_time).total_seconds()
       remaining_total = max(0, int(state.max_time_seconds - elapsed))
       remaining = max(30, min(600, remaining_total))
       ```
     - *(Optional matching guard in [agent/execution.py](file:///c:/d/Codes/Atlas/agent/execution.py#L147-L150): if `state.max_time_seconds - elapsed < 20`, break with `"MainAgent exceeded time budget."` instead of dispatching a doomed 30s+ worker.)*
  2. File: [agent/worker_adapter.py](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L212-L227):
     - Add helper:
       ```python
       def _compact_error(msg: str, max_chars: int = 260) -> str:
           text = " ".join(msg.split())
           if "Call log:" in text:
               head, tail = text.split("Call log:", 1)
               # Grab first "intercepts pointer events" clue if present
               clue = ""
               if "intercepts pointer events" in tail:
                   snippet = tail.split("intercepts pointer events", 1)[0][-140:]
                   clue = f" | blocked by: ...{snippet} intercepts pointer events"
               text = (head.strip() + clue).strip()
           return text if len(text) <= max_chars else text[: max_chars - 3] + "..."
       ```
     - In `extract_report()` lines `217–221`, format `entry = f"{err_type}: {_compact_error(msg)}"` and only append if `entry not in errors` (deduplicate!).
  - *Extra win:* In [agent/execution.py](file:///c:/d/Codes/Atlas/agent/execution.py#L494-L497), `retry_feedback` automatically gets this clean 1-line digest instead of 10 KB of Playwright logs!
  - Existing tests to check: [test_main_agent.py](file:///c:/d/Codes/Atlas/agent/tests/test_main_agent.py) — check if any test expects an untruncated error message string longer than 260 chars or expects `budget.max_time_seconds >= 60` when `start_time` is mocked.

- **What will happen after the change:**
  - `MainAgent` actually respects its `900 s` (15-minute) cap instead of drifting to 20+ minutes.
  - Audit 3 shrinks from **23,972 chars** to roughly **~3,500 chars** (~85% smaller!).
  - When a retry happens, the next attempt immediately reads *"blocked by: ...PhotoZoom_image... from ReactModalPortal intercepts pointer events"* instead of drowning in 50 lines of `waiting 500ms`.

---

#### Batch 1.7 — Fix `LoopGuard` + detect blocking modals + stop blind click resets

- **What is the problem:**
  In Attempt 3 Steps 4–10, a Pexels popup modal (`ReactModalPortal`) blocked clicks on links behind it, causing a **7-step ping-pong loop (~2.5 minutes wasted)**:
  1. `glm-5` (text-only) clicked `element_ref 42`/`53` → timed out after `10 s` → switched to `qwen3-vl` (vision).
  2. `qwen3-vl` clicked coordinates `(550, 700)` or `(930, 460)` → Playwright's `page.mouse.click` returned `success=True` **even though nothing changed** → line 454 of [execution.py](file:///c:/d/Codes/Atlas/browser_agent/execution.py#L454) reset `last_semantic_failed = False` → next step dropped back to **blind `glm-5`**!
  3. [`LoopGuard`](file:///c:/d/Codes/Atlas/browser_agent/loop_guard.py#L16-L42) missed repeated identical clicks because `repr(record.tool_call.arguments)` includes changing UUIDs (`observation_id`, `screenshot_id`).
  4. When `LoopGuard` finally fired on Steps 9 and 10, its warning said *"Switch interaction level (accessibility, keyboard, or **screenshot**)"* — pushing the agent right back into the screenshot loop!

- **What is the fix:**
  Three small, coordinated changes:
  1. **Normalize actions inside `LoopGuard.detect_loop()`** by stripping volatile keys (`observation_id`, `screenshot_id`) before comparing — and detect **2-action ping-pong loops** (`A → B → A → B`) when the page hasn't changed, plus inspect recent errors for `"intercepts pointer events"` so the warning explicitly says *"An overlay or modal is blocking clicks — press `Escape` or click the modal's close button instead of retrying the same click or taking another screenshot."*
  2. **Detect open modals/overlays in `observation.py`** and surface a tiny `active_modal` flag (only when true, so 0 extra chars on normal pages!).
  3. **Don't blindly clear `last_semantic_failed` after a coordinate click until we see the page change:** Track `pending_coord_check_fp = state.current_observation.page_fingerprint` when a visual coordinate click succeeds; on the **next** loop iteration (right after the fresh `obs_manager.observe()`!), if `new_obs.page_fingerprint == pending_coord_check_fp`, keep `last_semantic_failed = True` (or feed a 1-line note: `"Coordinate click did not change page state."`)!

- **Specific things to change:**
  1. File: [browser_agent/loop_guard.py](file:///c:/d/Codes/Atlas/browser_agent/loop_guard.py#L7-L44):
     - Add helper `_action_key(record)`:
       ```python
       @staticmethod
       def _action_key(record: ActionRecord):
           args = {
               k: v for k, v in (record.tool_call.arguments or {}).items()
               if k not in {"observation_id", "screenshot_id"}
           }
           return (record.tool_call.tool_name, tuple(sorted(args.items())))
       ```
     - Use `_action_key` in `same_action` (line 18) instead of `repr(...)`.
     - Before the generic fallback warnings, check recent errors (last 3 records): if any error message contains `"intercepts pointer events"`, return:
       ```python
       "A modal or overlay is intercepting pointer clicks. Press Escape (send_keys 'Escape') or click its Close button before retrying underlying elements."
       ```
     - Check 4-step alternating ping-pong when `observation` fingerprint didn't change: if `len(history) >= 4` and last 4 fingerprints are identical (or max 2 unique) and `[k for k in map(_action_key, history[-4:])]` has only 2 alternating keys (`k[0] == k[2]` and `k[1] == k[3]`), return a targeted warning telling the agent to try `Escape`, a different tool (`evaluate` / `navigate`), or close the overlay — **do NOT mention `"screenshot"` when the last 4 steps already included a screenshot click!**
  2. File: [browser_agent/models.py](file:///c:/d/Codes/Atlas/browser_agent/models.py#L241-L272):
     - Add `has_blocking_overlay: bool = False` (or `overlay_hint: str = ""`) to `BrowserObservation` (default empty = backward-compatible).
  3. File: [browser_agent/observation.py](file:///c:/d/Codes/Atlas/browser_agent/observation.py#L292-L314) and `#L660-L685`:
     - In `BUILD_DOM_TREE_JS`, add a tiny check:
       ```js
       const modalEl = document.querySelector('[role="dialog"][aria-modal="true"], .ReactModal__Overlay, .ReactModalPortal [class*="modal" i]');
       const hasOverlay = Boolean(modalEl && visible(modalEl));
       ```
       Return `has_blocking_overlay: hasOverlay` and pass it into `BrowserObservation(...)`.
     - In [browser_agent/context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L173-L215), include `"overlay_warning": "Modal/dialog is open; press Escape or close it before clicking background links."` **only when `observation.has_blocking_overlay` is `True`** (0 extra chars on normal pages!).
     - *(Note: `ReactModal__Overlay` / `[aria-modal="true"]` covers thousands of React apps globally, not just Pexels. Keep the CSS selector generic — avoid site-specific names.)*
  4. File: [browser_agent/execution.py](file:///c:/d/Codes/Atlas/browser_agent/execution.py#L205-L260) and `#L454`:
     - Track `prev_coord_click_fp: Optional[str] = None` in `_run_loop()`.
     - When a tool call completes with `tool_call.tool_name in {"click", "double_click"}` and `result.metadata` / `result.output.get("visual_action")` is `True`, set `prev_coord_click_fp = state.current_observation.page_fingerprint` instead of blindly clearing `last_semantic_failed`.
     - Right after `state.current_observation = obs_manager.observe()` on line `245`, if `prev_coord_click_fp is not None`:
       - If `state.current_observation.page_fingerprint == prev_coord_click_fp`: add a short note via `message_manager.add("user", "Note: previous coordinate click did not visibly change the page state.")` (and keep `last_semantic_failed = True` **only once**, not forever, so it doesn't stay stuck on `qwen3-vl`!).
       - Clear `prev_coord_click_fp = None`.
  - *Gotcha:* Remember [execution.py](file:///c:/d/Codes/Atlas/browser_agent/execution.py#L515-L517) triggers `RecoveryManager.attempt_recovery()` when `loop_warnings >= 2`. Also run [test_hybrid_agent.py](file:///c:/d/Codes/Atlas/browser_agent/tests/test_hybrid_agent.py#L609-L611) to confirm the existing `LoopGuard.detect_loop` test still passes!
  - *Bonus small note on `page_fingerprint`:* In [observation.py](file:///c:/d/Codes/Atlas/browser_agent/observation.py#L639-L643), `fingerprint_source` hashes `url | len(elements) | capability | focused_tag | page_text[:3000]`. That's already good enough to notice a modal opening/closing on most sites because element count and `page_text` change. No need to touch the hash formula in Batch 1.

- **What will happen after the change:**
  - The very first time a modal intercepts a click (`"intercepts pointer events"`), the agent gets told directly to press `Escape` or close it — turning a **7-step / ~150-second loop** into a **1-step fix (~0.2 s)**.
  - Repeating the exact same click with a new `observation_id` or `screenshot_id` gets caught cleanly by `LoopGuard`.
  - When a coordinate click doesn't actually change the page, the next turn explicitly *knows* it didn't work instead of assuming it succeeded.

---

#### Suggested Order to Apply & Test Batch 1

Do them in two quick check-ins so if anything breaks, you immediately know which edit caused it:
1. **First (tiny, safest, biggest instant visibility):** `1.5` (log `usage`), `1.1` (`evaluate`), `1.2` (`find_elements`), `1.6` (budget + compact errors). Run existing unit tests (`pytest`).
2. **Second (prompt savings + loop fix):** `1.3` (compact DOM), `1.4` (move `available_tools` to static system prompt + `trace_viewer.py` check), `1.7` (`LoopGuard` + modal detection + coord-click check). Run `pytest`, then **re-run this exact same tourist-destinations task** and compare `wall_time`, `llm_calls`, `prompt_tokens`, `cached_tokens`, and `steps_completed` against run `56060282`!

---

### Batch 2 (3rd Iteration) — Orchestrator, Replan & Desktop Fixes

> **Note:** Batch 1 (`1.1`–`1.7`) and Iteration 2 (`1.8`–`1.12`) are **verified and kept in full**. **Batch 2 Pass A (`2.1`–`2.4`) is implemented & verified in Run [`a5750e93`](file:///c:/d/Codes/Atlas/docs/run_a5750e93_investigation_report.md)**: `BrowserAgent` dropped to **1 single run (`17` calls, `16/16` tools OK, `0` screenshots)** and all 3 images + folder + text files were created on Desktop by `10:33:22 AM`!
>
> Based on what still broke completion in Run [`a5750e93`](file:///c:/d/Codes/Atlas/docs/run_a5750e93_investigation_report.md) (`DesktopVerifier` rejecting `write_file` / `Set-Content` on `"write"` steps, stale-folder overwrite behavior in `s3`, unlogged Desktop tokens / `UI_TREE` bloat on `requires_gui=false`), **Pass B** below is updated with those exact Run 4 fixes (`2.5`–`2.6`) plus the remaining Browser polish (`2.7a`–`2.7c`).

Quick overview (full details for every item are right below):

| # | Pass / Status | Change | Where | Expected Effect |
|---|---|---|---|---|
| `2.1` | Pass A ✅ **Done** | **Fix `_parse_steps()` (`step_id`/`depends_on`/bool) + repeat schema in replan prompts** | [agent/planner.py](file:///c:/d/Codes/Atlas/agent/planner.py#L140-L220), [agent/context.py](file:///c:/d/Codes/Atlas/agent/context.py#L27-L170) | Verified in `a5750e93`: replans kept valid `"id"`, `"dependencies"`, and `"requires_gui": false`. |
| `2.2` | Pass A ✅ **Done** | **Freeze `MainAgent` execution clock during `WAITING_FOR_HUMAN`** | [agent/agent_state.py](file:///c:/d/Codes/Atlas/agent/agent_state.py#L193-L219), [agent/execution.py](file:///c:/d/Codes/Atlas/agent/execution.py#L83-L246), [agent/worker_adapter.py](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L53-L56) | Verified in `test_batch2_pass_a.py` (0 HITL needed in `a5750e93`). |
| `2.3` | Pass A ✅ **Done** | **Route web downloads to `BROWSER.download_url`, stop splitting N-item searches, avoid tiny thumbnails** | [agent/context.py](file:///c:/d/Codes/Atlas/agent/context.py#L12-L25), [browser_agent/message_manager.py](file:///c:/d/Codes/Atlas/browser_agent/message_manager.py#L39-L41) | Verified in `a5750e93`: 1 single `BROWSER` step downloaded 3 full-res Pexels JPEGs via `download_url`. |
| `2.4` | Pass A ✅ **Done** | **Actionable `DesktopAgent` invalid-`call_id` rejections + idempotent PowerShell guidance** | [desktop_agent/verifier.py](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L194-L207), [desktop_agent/prompts.py](file:///c:/d/Codes/Atlas/desktop_agent/prompts.py#L7-L20) | Verified in `a5750e93`: `s2` ran idempotent `Test-Path`/`New-Item -Force` on first try in `21.4 s`. |
| `2.5` | **Pass B — New Blocker** | **Fix `DesktopVerifier.required_action_ids()` rejecting `write_file`/`Set-Content` on `"write"` steps + pass `requires_gui` to `DesktopTask`** | [desktop_agent/verifier.py](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L78-L112), [agent/worker_adapter.py](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L118-L127) | Unblocks final text-file step (`s4`), eliminating 3 wasted replans (`~6.4 min` / `40` calls saved in `a5750e93`). |
| `2.6` | **Pass B — Desktop & Handoff** | **Log `DesktopAgent` tokens (`usage`/`duration`), skip `UI_TREE` when `requires_gui=false`, enforce `Move-Item -Force` on artifact handoffs** | [desktop_agent/llm.py](file:///c:/d/Codes/Atlas/desktop_agent/llm.py#L167-L186), [desktop_agent/observer.py](file:///c:/d/Codes/Atlas/desktop_agent/observer.py#L117-L120), [desktop_agent/agent.py](file:///c:/d/Codes/Atlas/desktop_agent/agent.py#L93-L95), [agent/context.py](file:///c:/d/Codes/Atlas/agent/context.py#L24-L25) | Exposes Desktop token cost (`836k` chars in Run 4), cuts up to `6k` chars/turn of VS Code UI trees on PowerShell steps, and ensures fresh artifacts overwrite old Desktop files. |
| `2.7` | **Pass B — Browser Polish** | **Trim `recent_actions` overlap, JPEG `quality=75` screenshots, and clean fresh tab on new `BROWSER` steps** | [browser_agent/context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L74-L96), [browser_agent/tools/base.py](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L553-L610), [browser_agent/task_manager.py](file:///c:/d/Codes/Atlas/browser_agent/task_manager.py#L58-L92) | Cuts `~45k+` redundant browser chars (`62,866` chars in Run 4), shrinks vision payloads, and prevents inheriting stale tabs. |

---

#### Batch 2.1 — Fix `MainPlanner._parse_steps()`, Replan/Continuation Schemas & `requires_gui` String Bug

- **What is the problem:**
  1. In [agent/context.py](file:///c:/d/Codes/Atlas/agent/context.py#L104), [`build_continuation_planning_prompt`](file:///c:/d/Codes/Atlas/agent/context.py#L79-L104) and [`build_replan_prompt`](file:///c:/d/Codes/Atlas/agent/context.py#L107-L150) end with `Output strictly JSON: {"steps": [...]}` **without repeating the step field schema**. So on both Replan #1 (`s3`) and Replan #2 (`s6`) in run `79bbbfc4`, `glm-5` guessed `"step_id"` and `"depends_on"` instead of `"id"` and `"dependencies"`.
  2. [`MainPlanner._parse_steps()`](file:///c:/d/Codes/Atlas/agent/planner.py#L140-L187) only checks `raw.get("id")` and `raw.get("dependencies")`, so `"depends_on"` was silently dropped to `dependencies=[]`. That starved download steps (`s3`, `s6`) of upstream URLs and ran `s6` in parallel with `s3`.
  3. Two hidden edge-case bugs in [`_parse_steps()`](file:///c:/d/Codes/Atlas/agent/planner.py#L157-L177):
     - `bool(raw.get("requires_gui", default_gui))` turns string `"false"` or `"0"` into Python `True` (forcing a `requires_gui="false"` step behind the GUI lock).
     - Single-pass parsing doesn't strip self-dependencies (`dep == step_id`) or hallucinated non-existent step IDs (`dep not in known_ids`), which can leave a step permanently stuck in `PENDING`.

- **What is the fix:**
  1. Share one canonical step JSON schema constant (`_STEP_JSON_SCHEMA`) across initial planning, continuation planning, and replanning prompts in `agent/context.py` so the model always sees `"id"`, `"dependencies"`, and `"requires_gui"` (`true`/`false`). *(Watch out for `{` / `}` inside Python f-strings — concatenate or keep schema out of `{...}` interpolation!)*
  2. Update `MainPlanner._parse_steps()` to:
     - Accept `"id"` or `"step_id"`, and `"dependencies"` or `"depends_on"` (using `is not None` check so explicit `[]` isn't overridden).
     - Parse `requires_gui` with a small `_parse_bool()` helper so `"false"`, `"0"`, `"no"` evaluate to `False`.
     - Parse in **two passes**: Pass 1 assigns unique `step_id`s (maintaining a local remap *only* for newly generated duplicate/blank IDs that were **not** already in `valid_external_ids`, so we never rewrite a reference to an already-completed preserved step like `"s2"`), and Pass 2 filters `dependencies` to `(valid_external_ids | new_ids) - {step.id}` while preserving order and deduplicating.

- **Specific things to change:**
  1. File: [agent/context.py](file:///c:/d/Codes/Atlas/agent/context.py#L53-L151):
     - Define plain constant `_STEP_JSON_SCHEMA` (exact fields: `"id"`, `"description"`, `"agent_type"`, `"dependencies"`, `"instructions"`, `"constraints"`, `"expected_outcome"`, `"requires_gui"`, `"requires_human_approval"`, `"approval_prompt"`).
     - Reuse it inside [`build_planning_prompt`](file:///c:/d/Codes/Atlas/agent/context.py#L53-L76), [`build_continuation_planning_prompt`](file:///c:/d/Codes/Atlas/agent/context.py#L103-L104), and [`build_replan_prompt`](file:///c:/d/Codes/Atlas/agent/context.py#L150) (`"Step schema:\n" + _STEP_JSON_SCHEMA + ...`). Tell replans to use fresh IDs after `preserved_ids` and list any required dependency IDs under `"dependencies"`.
  2. File: [agent/planner.py](file:///c:/d/Codes/Atlas/agent/planner.py#L140-L187):
     - Add small helpers `_parse_bool(value: Any, default: bool) -> bool` and `_parse_dependencies(raw: Dict[str, Any]) -> List[str]`.
     - Replace lines `157–186` with a clean two-pass parser:
       ```python
       used_ids = set(reserved_ids or ())
       external_ids = set(valid_external_ids or ())
       staged: List[tuple[TaskStep, List[str]]] = []
       new_id_remap: Dict[str, str] = {}

       for idx, raw in enumerate(raw_steps, 1):
           if not isinstance(raw, dict):
               continue
           desc = str(raw.get("description") or "").strip()
           if not desc:
               continue
           raw_id = str(raw.get("id") or raw.get("step_id") or "").strip()
           step_id = raw_id or f"s{idx}"
           suffix = len(used_ids) + 1
           while not step_id or step_id in used_ids:
               step_id = f"s{suffix}"
               suffix += 1
           used_ids.add(step_id)
           if raw_id and raw_id not in external_ids and raw_id != step_id:
               new_id_remap.setdefault(raw_id, step_id)

           # ... build TaskStep with requires_gui=_parse_bool(raw.get("requires_gui"), default_gui) ...
           staged.append((step, _parse_dependencies(raw)))

       known_ids = external_ids | {step.id for step, _ in staged}
       parsed: List[TaskStep] = []
       for step, raw_deps in staged:
           seen: set[str] = set()
           clean_deps: List[str] = []
           for dep in raw_deps:
               resolved = new_id_remap.get(dep, dep)
               if resolved in known_ids and resolved != step.id and resolved not in seen:
                   seen.add(resolved)
                   clean_deps.append(resolved)
           step.dependencies = clean_deps
           parsed.append(step)
       return parsed
       ```
  - *Existing tests & new tests:* Check [agent/tests/test_main_agent.py](file:///c:/d/Codes/Atlas/agent/tests/test_main_agent.py) and add unit tests covering `step_id` + `depends_on`, `requires_gui="false"`, dangling/self-dependency filtering, preserved step ID dependency keeping, and checking `"dependencies"` appears in `build_replan_prompt(...)` / `build_continuation_planning_prompt(...)`.

- **What will happen after the change:**
  - Replans stop losing `depends_on` relationships (`s3` waits for `s2`, `s6` waits for image collection to finish).
  - Even if the LLM still slips up and emits `"step_id"` / `"depends_on"` / `"false"`, the parser handles it without silent DAG corruption.

---

#### Batch 2.2 — Freeze `MainAgent` Execution Clock During `WAITING_FOR_HUMAN`

- **What is the problem:**
  [`MainExecutionController`](file:///c:/d/Codes/Atlas/agent/execution.py#L83) computes `elapsed = (datetime.now(timezone.utc) - state.start_time).total_seconds()` against `state.max_time_seconds` (`900 s`). In run `79bbbfc4`, waiting `~334.1 s` (`5.5 min`) for the user's reply burned over a third of `MainAgent`'s execution budget, leaving `s4` only `~30 s` before hitting `MainAgent exceeded time budget.`
  - *Why simply adding `timedelta` in `apply_human_decision` isn't enough:*
    1. Shifting `state.start_time` mutates the real run start timestamp used for wall-clock logs/metrics.
    2. `MainAgent` has **two** human-wait paths: blocking inline callback ([`_resolve_human_inline`](file:///c:/d/Codes/Atlas/agent/execution.py#L683-L714)) AND async pause/resume (`human_handler is None` at [`execution.py#L240-L242`](file:///c:/d/Codes/Atlas/agent/execution.py#L240-L242), resumed later via [`apply_human_decision`](file:///c:/d/Codes/Atlas/agent/execution.py#L717)).
    3. `WAITING_FOR_HUMAN` can be entered from **5 different places** (pre-plan clarification, pre-exec gate, worker escalation, replan exhausted, error recovery).

- **What is the fix:**
  Keep `state.start_time` untouched and track human pause time cleanly inside `AgentState`:
  1. Add `human_wait_started_at: Optional[datetime] = None`, `human_wait_seconds: float = 0.0`, and `active_elapsed_seconds() -> float` on `AgentState`.
  2. Stamp `state.human_wait_started_at` in the **single central funnel** `elif state.status == AgentStatus.WAITING_FOR_HUMAN:` ([`execution.py#L240`](file:///c:/d/Codes/Atlas/agent/execution.py#L240)) — which catches all 5 entry points AND both inline and async HITL paths!
  3. At the very top of [`apply_human_decision()`](file:///c:/d/Codes/Atlas/agent/execution.py#L717) (before the `CANCEL` early return), add elapsed wait to `state.human_wait_seconds` and clear `state.human_wait_started_at = None`.
  4. Replace raw `(now - state.start_time).total_seconds()` budget checks in `execution.py` and `worker_adapter.py` with `state.active_elapsed_seconds()`.

- **Specific things to change:**
  1. File: [agent/agent_state.py](file:///c:/d/Codes/Atlas/agent/agent_state.py#L174-L207):
     ```python
     human_wait_started_at: Optional[datetime] = None
     human_wait_seconds: float = 0.0

     def active_elapsed_seconds(self) -> float:
         now = datetime.now(timezone.utc)
         total = (now - self.start_time).total_seconds()
         ongoing = (
             max(0.0, (now - self.human_wait_started_at).total_seconds())
             if self.human_wait_started_at is not None
             else 0.0
         )
         return max(0.0, total - self.human_wait_seconds - ongoing)
     ```
  2. File: [agent/execution.py](file:///c:/d/Codes/Atlas/agent/execution.py#L83-L88), [#L148-L155](file:///c:/d/Codes/Atlas/agent/execution.py#L148-L155), [#L240-L243](file:///c:/d/Codes/Atlas/agent/execution.py#L240-L243), [#L717-L740](file:///c:/d/Codes/Atlas/agent/execution.py#L717-L740):
     - Lines `83` & `148`: use `elapsed = state.active_elapsed_seconds()` and `remaining_time = state.max_time_seconds - state.active_elapsed_seconds()`.
     - Line `240` (`elif state.status == AgentStatus.WAITING_FOR_HUMAN:`):
       ```python
       if state.pending_human_request is not None and state.human_wait_started_at is None:
           state.human_wait_started_at = datetime.now(timezone.utc)
       if human_handler is None or state.pending_human_request is None:
           break
       MainExecutionController._resolve_human_inline(state, human_handler)
       ```
     - Top of `apply_human_decision(state, decision)` (right at line `718`):
       ```python
       if state.human_wait_started_at is not None:
           waited = max(
               0.0,
               (datetime.now(timezone.utc) - state.human_wait_started_at).total_seconds(),
           )
           state.human_wait_seconds += waited
           state.human_wait_started_at = None
       ```
  3. File: [agent/worker_adapter.py](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L41):
     - Replace `elapsed = (datetime.now(timezone.utc) - state.start_time).total_seconds()` with `elapsed = state.active_elapsed_seconds()`.
  - *Compatibility & tests:* [test_batch1_fixes.py#L214](file:///c:/d/Codes/Atlas/browser_agent/tests/test_batch1_fixes.py#L214) sets `state.start_time = now - timedelta(seconds=820)` with default `human_wait_seconds=0.0`, so it keeps passing untouched. Add a new test verifying `330 s` `human_wait_seconds` + inline/async `WAITING_FOR_HUMAN` does not reduce worker time budget.

- **What will happen after the change:**
  - Any human pause (whether 30 seconds or 15 minutes) stops eating into `MainAgent`'s active `900 s` budget.
  - `state.start_time` stays accurate for audit/reporting, and resumed steps get their full remaining active budget.

---

#### Batch 2.3 — Route Web Downloads to `BROWSER.download_url`, Prevent Splitting N-Item Searches & Avoid Low-Res Thumbnails

- **What is the problem:**
  1. [`_CAPABILITY_GUIDE`](file:///c:/d/Codes/Atlas/agent/context.py#L12-L24) currently tells `MainPlanner` both `"Have BROWSER use download_url / site Download buttons or extract direct URLs"` AND `"use DESKTOP PowerShell ... for ... HTTP downloads"`. That caused `MainAgent` to give `s2` the constraint `"Do not attempt to download files - just extract the direct image URLs"` and delegate downloading to `DesktopAgent`. Without Chrome cookies/Referer/User-Agent, `Invoke-WebRequest` hit `403`/`400` errors on Wikimedia/Pixabay and `DesktopAgent` guessed URLs that failed `404`. Meanwhile, Batch 1 Iteration 2's [`download_url`](file:///c:/d/Codes/Atlas/browser_agent/tools/artifact_tools.py) was never exercised at all!
  2. On Replan #2, `MainAgent` split `"find/get 3 images"` into 3 separate sequential `BROWSER` steps (`s3`, `s4`, `s5`), multiplying browser startup and LLM turns.
  3. On image-search pages, `BrowserAgent` can pick tiny base64 or `encrypted-tbn0.gstatic.com` thumbnail URLs instead of full-resolution `img.src` / source image URLs.

- **What is the fix:**
  1. Update `_CAPABILITY_GUIDE` in [agent/context.py](file:///c:/d/Codes/Atlas/agent/context.py#L12-L24) so:
     - **Web downloads belong to `BROWSER`**: for images, PDFs, or files from websites, instruct `BROWSER` to download them via `download_url(url, filename)` (default `save_to_downloads=false` so the downloaded file registers in `artifact_registry` and hands off its local path to `DESKTOP`, or `save_to_downloads=true` / site Download buttons).
     - **`DESKTOP` (`requires_gui=false`) owns local filesystem work**: creating destination folders (`New-Item -ItemType Directory -Force`), moving/renaming/verifying the artifact paths passed from `BROWSER`, and writing local text/summary files — NOT scraping/downloading web pages via `Invoke-WebRequest` when a `BROWSER` step already handles web access.
     - **No N-way `BROWSER` step splitting**: explicitly forbid splitting *"find/download N similar web items or images"* (e.g., 3 tourist images) into N separate sequential `BROWSER` steps — combine them into **one** `BROWSER` step (`BrowserAgent` can gather/download all N in a single run or across tabs).
  2. Add 1 concise line in [`MessageManager.system_message`](file:///c:/d/Codes/Atlas/browser_agent/message_manager.py#L19-L48) reminding `BrowserAgent` to use `download_url` directly when downloading web files/images and to avoid low-res `data:image/` or `encrypted-tbn0.gstatic.com` thumbnails when a full-resolution `src` or source image URL is available.
  - *Gotcha to preserve tests:* [test_batch1_fixes.py#L359-L362](file:///c:/d/Codes/Atlas/browser_agent/tests/test_batch1_fixes.py#L359-L362) asserts `"CANNOT see or click Chrome native OS right-click"`, `"requires_gui=false"`, and `"download_url"` appear in `_CAPABILITY_GUIDE` — keep all three exact substrings intact! Also verify during implementation that `download_url` artifact paths populate `step.produced_artifacts` / `state.artifact_registry` cleanly when `MainAgent` runs `DESKTOP` downstream.

- **Specific things to change:**
  1. File: [agent/context.py](file:///c:/d/Codes/Atlas/agent/context.py#L13-L24):
     - In `DESKTOP` line (`line 14`): replace `HTTP downloads` with `moving/renaming/organizing local files, writing text files` (keeping `requires_gui=false`).
     - Add planning rule against splitting *"collect/download N web items or images"* into N separate `BROWSER` steps; combine them in one `BROWSER` step.
     - Update Rule 7 (`line 24`) to route web file/image downloads to `BROWSER` (`download_url` / site Download buttons, passing local artifact paths downstream) instead of forbidding `BROWSER` downloads and falling back to bare PowerShell `Invoke-WebRequest`.
  2. File: [browser_agent/message_manager.py](file:///c:/d/Codes/Atlas/browser_agent/message_manager.py#L36-L40):
     - Add: `"When asked to download web files or images, use download_url(url, filename) directly (prefer full-resolution image URLs; avoid data:image/ or encrypted-tbn0.gstatic.com thumbnails when the full source image URL is accessible)."`

- **What will happen after the change:**
  - `MainAgent` generates **one** `BROWSER` step (`find + download_url` for all 3 images) running in parallel with **one** `DESKTOP` folder-setup step (`New-Item -Force`), followed by **one** `DESKTOP` step to move/rename the 3 verified local files and write the details text file.
  - Zero PowerShell `403`/`400` scraping errors and zero fake/guessed URLs.

---

#### Batch 2.4 — Make `DesktopAgent` Invalid-`call_id` Completion Rejections Actionable + Idempotent PowerShell

- **What is the problem:**
  In run `79bbbfc4` step `s1`, the target Desktop folder already existed. `DesktopAgent` ran `New-Item` without `-Force`, which threw `ItemExists`, and then called `TASK_COMPLETE` **4 consecutive times** citing that **failed** `call_id`.
  [`DesktopVerifier.check_completion()`](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L190-L196) returned only `"Cite only successful or conclusive tool IDs and observation IDs from the supplied records."` — without saying *which* ID was rejected or telling the model to run a verification/idempotent command (`Test-Path`, `New-Item -Force`) to earn a fresh successful `call_id`. After 4 rejections (`verification_failures >= max_consecutive_failures`), `DesktopAgent` aborted and triggered Replan #1.

- **What is the fix:**
  1. In [`desktop_agent/verifier.py`](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L194-L196), list the exact invalid `action_ids` and `observation_ids` that caused rejection and instruct the model to run a quick check or idempotent command to obtain a valid `call_id` before completing. (Running 1 tool call also increments `len(state.action_history)`, resetting `verification_failures` cleanly at line `228`.)
  2. In [`desktop_agent/prompts.py`](file:///c:/d/Codes/Atlas/desktop_agent/prompts.py#L7-L17) `DEFAULT_INSTRUCTIONS`, tell `DesktopAgent` to make folder/file creation idempotent in PowerShell (use `-Force` or `Test-Path`), and verify pre-existing state instead of failing or retrying a failed creation command.

- **Specific things to change:**
  1. File: [desktop_agent/verifier.py](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L194-L196):
     - Replace line `196` with:
       ```python
       bad_actions = sorted(set(decision.action_ids) - valid_ids)
       bad_obs = sorted(set(decision.observation_ids) - observation_ids)
       details = []
       if bad_actions:
           details.append(f"rejected action_ids (failed/unknown): {bad_actions}")
       if bad_obs:
           details.append(f"rejected observation_ids (unknown): {bad_obs}")
       rejection = (
           "Cite only successful or conclusive tool IDs and observation IDs from the supplied records."
           + (f" ({'; '.join(details)})." if details else "")
           + " Run a verification or idempotent command (e.g. Test-Path, Get-Item, or New-Item -Force) "
           + "to get a fresh successful tool call_id before calling TASK_COMPLETE."
       )
       ```
  2. File: [desktop_agent/prompts.py](file:///c:/d/Codes/Atlas/desktop_agent/prompts.py#L7-L17):
     - Add one concise item to `DEFAULT_INSTRUCTIONS`:
       `"Use idempotent PowerShell commands when creating folders or verifying targets (e.g., New-Item -ItemType Directory -Force or Test-Path); if a command fails because an item already exists, verify it with Test-Path/Get-Item rather than citing the failed call_id."`
     *(Preserves [desktop_agent/prompts.py#L22-L24](file:///c:/d/Codes/Atlas/desktop_agent/prompts.py#L22-L24) default constraint not to blindly overwrite user files whose content wasn't meant to be replaced — `New-Item -ItemType Directory -Force` is safe for folders.)*

- **What will happen after the change:**
  - `s1` creates/verifies pre-existing folders cleanly on the **first** command (avoiding Replan #1 completely).
  - Even if any command fails because a target already existed, `DesktopAgent` gets a clear error naming the bad `call_id`, checks with `Test-Path`, and passes on the next turn instead of burning 4 rejections.

---

#### Batch 2.5 (New Blocker from Run `a5750e93`) — Fix `DesktopVerifier.required_action_ids()` Blocking `write_file` / PowerShell File Writes

- **What is the problem:**
  In Run [`a5750e93`](file:///c:/d/Codes/Atlas/docs/run_a5750e93_investigation_report.md), `s4`, `s5`, `s6`, and `s7` all created the destination text file cleanly in `< 0.7 s` (`write_file` in `s4`, `run_powershell` `Set-Content` in `s5`–`s7`), yet every step failed completion 4 times with `"Perform the requested operation in this run and cite its tool action ID. A desktop snapshot cannot prove the action."` — wasting **`~6.4 minutes` and 40 LLM calls**.
  - Root cause in [`VerificationManager.required_action_ids()`](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L104-L107):
    ```python
    if re.search(r"\bwrite\b|\btype\s+(?!of\b)", request):
        return {r.tool_call.call_id for r in successful if r.tool_call.tool_name in {
            "keyboard_type", "type_in_element",
        }}
    ```
    Because the step instructions contained the English word `"Write"` (*"Write the name and location..."*), the regex required GUI keyboard typing (`keyboard_type` or `type_in_element`) even though `requires_gui=false` and `Do NOT use GUI applications like Notepad` explicitly requested `write_file` or PowerShell `Set-Content`!
  - Meanwhile, [`WorkerAdapter.build_task_kwargs()`](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L118-L127) passes `context=state.shared_workspace` without telling `DesktopAgent` whether `step.requires_gui` is `False` vs `True`.

- **What is the fix:**
  1. Pass `"requires_gui": step.requires_gui` inside a shallow copy `{**state.shared_workspace, "requires_gui": step.requires_gui}` in `WorkerAdapter.build_task_kwargs` (so `state.shared_workspace` isn't mutated across parallel steps).
  2. Separate **GUI typing** from **file writing** inside `VerificationManager.required_action_ids()` — carefully preserving GUI-app typing enforcement (such as [`test_smoke.py`](file:///c:/d/Codes/Atlas/desktop_agent/tests/test_smoke.py#L83) `"Open notepad and write hello"` and `Type hello` in [`test_regression.py`](file:///c:/d/Codes/Atlas/desktop_agent/tests/test_regression.py#L374)):
     - Keep `r"\btype\s+(?!of\b)"` strictly requiring `{"keyboard_type", "type_in_element"}`.
     - For `r"\bwrite\b"`:
       - Require GUI typing **only** when the request explicitly asks to write inside a GUI app/control (e.g. `re.search(r"\b(?:open|use|in|into|using)\s+(?:notepad|word|wordpad|excel|editor|box|field|input)\b", request)` AND **not** negated by `"do not use ..."` / `"no gui"` AND `state.task.context.get("requires_gui") is not False`).
       - Otherwise (when `requires_gui is False`, or PowerShell/`write_file`/`.txt`/`.md`/`.csv`/`.json`/`.log` is targeted), accept `{"write_file", "run_powershell", "keyboard_type", "type_in_element"}`!
       - *(Extra subtle check spotted in Run `a5750e93` `s5`: constraints often contain `"Do NOT use GUI applications like Notepad"`. Do NOT match the word `notepad` blindly — requiring `"open/in/into/using notepad"` + checking `requires_gui is False` / `"do not use gui"` / `"powershell"` avoids false positives on negative constraints!)*

- **Specific things to change:**
  1. File: [agent/worker_adapter.py](file:///c:/d/Codes/Atlas/agent/worker_adapter.py#L118-L127):
     - Change `"context": state.shared_workspace` to:
       ```python
       task_context = dict(state.shared_workspace)
       task_context["requires_gui"] = step.requires_gui
       candidate_kwargs: Dict[str, Any] = {
           "instructions": instructions,
           "constraints": constraints,
           "expected_outcome": expected_outcome,
           "context": task_context,
       }
       ```
  2. File: [desktop_agent/verifier.py](file:///c:/d/Codes/Atlas/desktop_agent/verifier.py#L104-L108):
     - Replace lines `104–107` with:
       ```python
       if re.search(r"\btype\s+(?!of\b)", request):
           return {r.tool_call.call_id for r in successful if r.tool_call.tool_name in {
               "keyboard_type", "type_in_element",
           }}
       if re.search(r"\bwrite\b", request):
           requires_gui = state.task.context.get("requires_gui") if isinstance(state.task.context, dict) else None
           explicit_no_gui = (
               requires_gui is False
               or bool(re.search(
                   r"\b(?:do not use|do not open|don't use|don't open|never use|avoid|without)\s+(?:gui|notepad)\b|requires_gui\s*=\s*false",
                   request,
               ))
           )
           wants_gui_typing = (
               not explicit_no_gui
               and bool(re.search(
                   r"\b(?:open|use|in|into|using)\s+(?:the\s+|a\s+)?(?:\w+\s+){0,2}(?:notepad|word|wordpad|excel|editor|document|window|box|field|input)\b",
                   request,
               ))
           )
           allowed = (
               {"keyboard_type", "type_in_element"}
               if wants_gui_typing
               else {"write_file", "run_powershell", "keyboard_type", "type_in_element"}
           )
           return {r.tool_call.call_id for r in successful if r.tool_call.tool_name in allowed}
       ```
  - *Tests to add/check:* Run [`desktop_agent/tests/test_smoke.py`](file:///c:/d/Codes/Atlas/desktop_agent/tests/test_smoke.py) (`"Open notepad and write hello"` must still pass) and [`desktop_agent/tests/test_regression.py`](file:///c:/d/Codes/Atlas/desktop_agent/tests/test_regression.py). Add tests proving: (a) `"Write destinations_info.txt"` + `write_file` passes, (b) `"Do NOT use GUI applications like Notepad ... Write content with PowerShell Set-Content"` + `run_powershell` passes, and (c) `"Open Notepad and write hello"` with ONLY `write_file` is STILL rejected!

- **What will happen after the change:**
  - `s4` (`write_file` or PowerShell `Set-Content`) passes verification on Attempt 1 in `< 20 s` instead of looping `s4 → s5 → s6 → s7` for 6+ minutes.

---

#### Batch 2.6 (From Run `a5750e93`) — Log Desktop Tokens, Skip Unneeded `UI_TREE` on `requires_gui=false` & Force-Move Upstream Artifacts

- **What is the problem:**
  1. **Desktop token blind spot ([desktop_agent/llm.py](file:///c:/d/Codes/Atlas/desktop_agent/llm.py#L167-L186)):** In Run `a5750e93`, `DesktopAgent` ran **`55` LLM calls (`836,108` chars, `480.9 s`)**, yet `LLM.response_received` logged only `{model, raw}` — zero token `usage`, zero `duration_ms`, zero `prompt_chars`.
  2. **UI Accessibility Tree bloat on non-GUI steps ([desktop_agent/observer.py](file:///c:/d/Codes/Atlas/desktop_agent/observer.py#L117-L120), [desktop_agent/agent.py](file:///c:/d/Codes/Atlas/desktop_agent/agent.py#L93-L95)):** Every `requires_gui=false` PowerShell step (`s2`–`s7`) still crawled and sent the full VS Code + File Explorer UI Automation tree (up to `6,000` chars per LLM turn!), pushing `s4` alone to **`223,458` chars**.
  3. **Leftover destination file confusion (`s3` in Run `a5750e93`):** Because `Taj Mahal.jpg` and `Hawa Mahal.jpg` from Run 3 remained in `Desktop\India Tourist Places`, `s3` saw those filenames already present and left two of today's fresh Pexels downloads inside `artifacts/`.

- **What is the fix:**
  1. **Add safe token/latency logging in `desktop_agent/llm.py` (`2.6a`):** Record `prompt_chars`, `system_chars` on `request_started`, and `response_model`, `finish_reason`, `duration_ms`, `usage` (`prompt_tokens`, `cached_tokens`, `completion_tokens`, `reasoning_tokens`), `reasoning_chars` on `response_received` using `getattr(...)` so mocked `SimpleNamespace` responses in `test_regression.py` remain 100% compatible.
  2. **Use `ObservationScope.WINDOW_LIST` when `requires_gui=false` (`2.6b`):** In [`ObservationManager.determine_required_scope()`](file:///c:/d/Codes/Atlas/desktop_agent/observer.py#L117-L120), if `not (state.vision_active and ...)` and `state.task.context.get("requires_gui") is False`, return `ObservationScope.WINDOW_LIST` (active window + open window list, skipping the heavy UI Automation tree walk!). Update initial `observation_manager.acquire(observation_manager.determine_required_scope(state))` in [`desktop_agent/agent.py#L94`](file:///c:/d/Codes/Atlas/desktop_agent/agent.py#L94). Standalone calls (`context={}`) keep `ObservationScope.UI_TREE` unchanged!
  3. **Enforce moving exact upstream `Artifact paths:` with `-Force` (`2.6c`):** Add one concise clause in [`agent/context.py`](file:///c:/d/Codes/Atlas/agent/context.py#L24) Rule 7 telling `DESKTOP` when organizing/moving upstream files listed under `Artifact paths:` to move/overwrite directly from those exact source paths (`Move-Item -Force`) instead of trusting pre-existing same-named files at the destination. *(Keep all 3 assertions in `test_batch1_fixes.py#L360-L362` intact!)*

- **What will happen after the change:**
  - Desktop traces finally show exact `prompt_tokens` / `cached_tokens` / `completion_tokens` / `duration_ms`.
  - Non-GUI PowerShell steps drop `~3k–6k` chars/turn of UI tree noise and skip UIA traversal lag.
  - Downstream `DESKTOP` move steps always deliver the *current* run's downloaded images even if the destination folder existed from an earlier run.

---

#### Batch 2.7 (Browser Speed & Hygiene Polish — Kept After `a5750e93`)

##### Batch 2.7a — Trim `recent_actions` overlap in `BrowserAgent` state JSON
- **Problem:** Even in Run `a5750e93`'s fast 1-run `BrowserAgent` session (`570,500` total chars), `recent_actions` still consumed **`62,866` chars (`11.0%`)** because [`ContextManager._build_state_payload()`](file:///c:/d/Codes/Atlas/browser_agent/context.py#L74-L96) slices the last `8` actions with up to `1,200` chars each, duplicating [`MessageManager._history`](file:///c:/d/Codes/Atlas/browser_agent/message_manager.py#L56).
- **Fix:** Change `state.action_history[-8:]` → `state.action_history[-4:]` and cap both `output` and `error.message` at `[:300]` (`+ "..."` if truncated) in [browser_agent/context.py](file:///c:/d/Codes/Atlas/browser_agent/context.py#L89-L95).

##### Batch 2.7b — Compress screenshots to JPEG (`quality=75`) + magic-byte MIME safety
- **Problem:** [`ToolRuntime.capture()`](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L553-L610) captures lossless PNG (`300 KB – 1.5 MB` each), sending larger base64 payloads when vision (`qwen3-vl`) is triggered and bloating `trace.html`.
- **Fix:**
  1. In [`ToolRuntime.capture()`](file:///c:/d/Codes/Atlas/browser_agent/tools/base.py#L559-L575), pass `type="jpeg", quality=75` to `page.screenshot(...)` (keeping the existing `except TypeError:` fallback for test mocks) and `{"format": "jpeg", "quality": 75, "fromSurface": True}` to CDP `Page.captureScreenshot(...)`.
  2. **CRITICAL:** Match file extension and `data:` URI MIME type to the actual image bytes (`is_jpeg = bytes(data).startswith(b"\xff\xd8\xff")`) → `.jpg` + `data:image/jpeg;base64,` for JPEG vs `.png` + `data:image/png;base64,` if a fallback/mock returned PNG bytes!
  3. Update [test_batch1_fixes.py#L420](file:///c:/d/Codes/Atlas/browser_agent/tests/test_batch1_fixes.py#L420) assertion from `{"format": "png", ...}` to `{"format": "jpeg", "quality": 75, "fromSurface": True}`. *(Note: [test_main_agent.py#L769](file:///c:/d/Codes/Atlas/agent/tests/test_main_agent.py#L769) tests `trace_viewer` offline on `.png` fixture files and stays green; no Pillow dependency needed.)*

##### Batch 2.7c — Clean tab start across separate `MainAgent` `BROWSER` steps
- **Problem:** [`BrowserSessionManager.start()`](file:///c:/d/Codes/Atlas/browser_agent/session.py#L84-L85) connects over CDP to persistent Atlas Chrome and sets `self._active_page = pages[-1]`, so a later `BROWSER` step wakes up inside whatever tab the prior step left open. Closing arbitrary Chrome tabs could close user tabs.
- **Fix:** Add `BrowserSessionManager.new_tab()` ([browser_agent/session.py](file:///c:/d/Codes/Atlas/browser_agent/session.py#L199-L207)) and in [`BrowserTaskManager.run()`](file:///c:/d/Codes/Atlas/browser_agent/task_manager.py#L67-L82), when `owns_session` is `True`, no `CORRECTION FROM PREVIOUS ATTEMPT:` retry note is in `task.instructions`, and `task.context.get("start_fresh_tab", True)`, check `session_manager.get_pages()`: if the active page URL is already on a real webpage (`not in ("", "about:blank", "chrome://newtab/", "chrome://new-tab-page/", "edge://newtab/")`), call `session_manager.new_tab()` before `observation_manager` runs Step 1. *(User tabs stay untouched, retries keep inspecting the active tab, and brand-new steps start cleanly on `about:blank`.)*

---

#### Execution Status & Next Order for Batch 2 (3rd Iteration)

1. **Pass A (`2.1`–`2.4`) — DONE & Verified:** Implemented and tested via unit tests (`test_batch2_pass_a.py`) and Run [`a5750e93`](file:///c:/d/Codes/Atlas/docs/run_a5750e93_investigation_report.md).
2. **Pass B (`2.5`–`2.7`) — DONE & Verified:** Implemented (`2.5`, `2.6a`–`2.6c`, `2.7a`–`2.7c`) + added [`agent/benchmark_suite.py`](file:///c:/d/Codes/Atlas/agent/benchmark_suite.py) and [`test_batch2_pass_b.py`](file:///c:/d/Codes/Atlas/agent/tests/test_batch2_pass_b.py).
   - **Next (Live Benchmark Run):** Run `python agent/benchmark_suite.py --task 2 --clean` (clears `$HOME\Desktop\India Tourist Places` first) to verify **`COMPLETED (4/4 steps)`**, 0 replans, 0 failures, and inspect exact Desktop token metrics!

### Batch 3 — Model & Architecture Experiments (Only After Batch 2 Passes End-to-End)

8. **Run the 6-task benchmark suite ([`agent/benchmark_suite.py`](file:///c:/d/Codes/Atlas/agent/benchmark_suite.py)):** Tracks `success`, `wall_time_s`, `llm_calls`, `prompt_tokens`, `cached_tokens`, `completion_tokens`, `prompt_chars`, `replans`, and `retries` across all 6 tasks (Desktop PowerShell, Tourist Images, Gmail Summary, Gmail-to-Notepad GUI, Web Table CSV, Test Form).
9. **Test a unified Vision-Language Model (VLM) for `BrowserAgent`** (eliminates `glm-5 ↔ qwen3-vl` switching, fixes low `2.5%–7.8%` cache hits, and removes extra `screenshot()` round-trips like clicking cookie banners 3 times in `s2`).
10. **Test `zai.glm-4.7-flash` for routine `MainAgent` audits / simple browser steps** on your Bedrock Mantle endpoint (`GET /v1/models` first to verify exact available IDs).
11. **Optional fast-lane search/HTTP tool** for pure public research tasks that don't require browser interaction.

---

## 7. What NOT to Do

- **Do NOT undo Batch 1 or Iteration 2 (`1.1`–`1.12`).** None of Batch 1 caused a regression in `79bbbfc4`; Batch 1 fixed DOM bloat, `[x, y]` errors, `evaluate()`, `find_elements()`, parallel `requires_gui=false` dispatch, modal loops, and token observability.
- **Do not upgrade to a more expensive LLM to fix orchestration bugs.** Every failure in `79bbbfc4` was caused by `_parse_steps()` dropping `depends_on`, clock drift during human wait, `New-Item` without `-Force`, and banning `BROWSER` from using `download_url`.
- **Do not remove `verify_completion`.** In `79bbbfc4`, `verify_completion` caught `glm-5` hallucinating a wrong Unsplash photo ID (`RPCQYqLBoYE` vs `iWMfiInivp4`) in `B_s2` Step 21 and missing trail evidence in `B_s3` Step 11!
- **Do not rewrite the whole framework.** The `MainAgent` + `BrowserAgent` + `DesktopAgent` split ran `s1` and `s2` cleanly in parallel once `requires_gui=false` worked.

---

## 8. External References Used

- [AWS Bedrock documentation: GLM-5 endpoint support (`bedrock-runtime` and `bedrock-mantle`)](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQFp3bspsJ-xnrLqFc7OPtLFgkpN5S-XWRkPDAA-W-cAF7gu9SYmKTumDK78PYkbipyliltjAki2SJGZYEefQx9nyQ9J-2XZWpdLN8pfX_B80mb1aEVNSyAr_IahoMKLLL8i-RfWCnukOwl3uT14lUIrDJmPGbCiyoFAEOeL_vX-UG7SUbZUv9Yiyw==)
- [AWS Bedrock documentation: GLM-5 reasoning effort parameters](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQFTAZ4Vl_OP4X71jaYOZAMdSF6f2s8K8aq-BcnhKa5VNUedGVG48PLCMiqXf69yJRLI7646tgBmFEJdoDREWGN3j2XZWpdLN8pfX_B80mb1aEVNSyAr_IahoMKLLL8i-RfWCnukOwl3uT14lUIrDJmPGbCiyoFAEOeL_vX-UG7SUbZUv9Yiyw==)
- [Hugging Face model card: GLM-5 architecture (744B MoE / 40B active)](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQGVj0fQzxfwgNVBsejOPLuqOQmrD130yL9QE6Jcq1Rdx1p9bcdeJl2bQ4cn6E23Xb6sXTt0ycN8AsY1TYmU0kEjoYqkwx0Ef_BiFyexwmFxaSiwvkvGDw4Cw==)
- [Compact DOM serializer architecture (`browser-use` style)](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQEmwp5vlGzPPP44JToFsNOECssWx953kfaMNlg1cgDO3bm3U1FrD4vJaq6GZ6ShwbDW5Hk1e9wzu_vwfzacNHZVJR1nSC0X1UjC09gR56Wpjhu_MNK8A-gK4ZcGPMP-Xw51ck_-O9T0QqWNNKeODuCcrllaUxs=)
- [Context pruning, observation masking, and prompt-cache-friendly ordering](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQFj5vU_sshYX1o8JhjQ2_l9zUnH6dBDoa4HpbTN_gcl3DO37-hQYGsGHok8hcj08cXlQa9ry5pyNPaXvpUl07jQsEvL8MF0pWlRVBRmqUDs5yUp79ecz11SVZZzgW2V9K-vjc6FU1PmH8j1rUcfXVZ6g==)
- [Multi-agent handoff contract & concise context patterns](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQEbCrFjsXEBlZ7BIyaeOvGTXb_rG12KEzPeYqGzI--e7OvqxZEnfSoD8gA-E-zOzzTT-IWXOUydZEfpbSww_cJktvaJ8qKTniTJKjROV3yQGq3nsvhkjR29OaRX2ABgh5q_mw5gFKvYdyuZvQ9awNGRqxwn3iJ0GJ-RmA==)

---

## 9. Follow-Up Investigation: Post-Batch-1 Run (`79bbbfc4`)

**Run inspected:** [`79bbbfc4-97bc-4132-bd99-d607105f6016`](file:///c:/d/Codes/Atlas/data/main-runs/79bbbfc4-97bc-4132-bd99-d607105f6016/result.json) (20 Dec 2026, `13:17:26` → `13:32:41`, `3/7` steps completed, `FAILED` on time budget; `2` images actually landed on Desktop via guessed URLs).

### What Worked (Batch 1 + Iteration 2 Verification)

| Step | Result | Time | Tokens (`in / cached / out`) | Key Observation |
|---|---|---:|---|---|
| `s1` (`DESKTOP`, parallel!) | Failed → Replanned OK (`22.6 s`) | `39.5 s` | — | `requires_gui=false` ran **in parallel** with `s2`! Initial `s1` failed because folder already existed (`New-Item` without `-Force`). |
| `s2` (`BROWSER`, [`83c62e6a`](file:///c:/d/Codes/Atlas/data/browser-runs/83c62e6ad2b9471aa5f24fb690a935a5/trace.jsonl)) | **COMPLETED** (1st try!) | **`218.1 s`** | `222,799 / 17,472 / 5,106` | `glm-5` median **~4.2 s** (`2.7–9.1 s`); `LoopGuard` caught modal immediately at Step 3; `verify_completion` caught wrong ID in Step 21. |
| `s3` (`BROWSER`, [`faceca7d`](file:///c:/d/Codes/Atlas/data/browser-runs/faceca7d20454b01b8915510ede2415a/trace.jsonl)) | **COMPLETED** (1st try!) | **`174.0 s`** | `148,006 / 3,712 / 2,774` | `qwen3-vl` sent `x=[138, 450]` twice — Iteration 2's `[x, y]` unpacker handled it with **0 validation errors**! |
| `s4` (`BROWSER`, [`9648694b`](file:///c:/d/Codes/Atlas/data/browser-runs/9648694bb12549b8993d016e1de1a7cb/trace.jsonl)) | Timed out | `36.2 s` | `34,929 / 3,712 / 874` | Dispatched with only `30 s` left after `330 s` human wait consumed MainAgent's `900 s` budget. |

### The Exact Failure Chain in `79bbbfc4`

1. **`s1` failed needlessly (`13:17`):** Desktop folder already existed → `New-Item` errored → `DesktopAgent` tried `TASK_COMPLETE` 4 times citing the failed `call_id` → rejected (`desktop_agent/verifier.py#L196`) → triggered **Replan #1**.
2. **`MainPlanner._parse_steps()` dropped ALL replan dependencies (`13:21`):** Replan #1 output `"step_id"` and `"depends_on"` instead of `"id"` and `"dependencies"`. `_parse_steps()` silently discarded `"depends_on"` (`dependencies = []`), so `s3` (`Download images`) ran **with zero URLs from `s2`**!
3. **`DesktopAgent` hallucinated 3 Unsplash URLs (`13:21–13:23`):** All 3 returned `404` → `DesktopAgent` paused for human input (`WAITING_FOR_HUMAN`).
4. **Human pause burned 5.5 minutes of MainAgent's execution clock (`13:23–13:28`):** User replied with Google Images guidance (`MODIFY`), triggering **Replan #2** — with only **~200 s left** out of `900 s`!
5. **Replan #2 hit the exact same `_parse_steps()` bug (`13:29`):** `"depends_on": ["s3", "s4", "s5"]` became `dependencies = []` again! So `s6` (`Download all 3 images`) ran **at the same time as `s3`** with no URLs, hallucinated Wikimedia/Pixabay/Unsplash URLs (`2` happened to download to Desktop, others hit `403`/`400`), timed out `Start-Sleep -Seconds 30`, and `s4` ran out of time at `915 s`.
6. **Note on `download_url`:** `MainAgent` explicitly constrained `s2` (`"Do not attempt to download files - just extract the direct URLs"`), so Iteration 2's `download_url` tool has **not been exercised in a live run yet**.

---

## 10. Follow-Up Investigation: Post-Pass-A Run (`a5750e93`)

See the full dedicated report in [**run_a5750e93_investigation_report.md**](file:///c:/d/Codes/Atlas/docs/run_a5750e93_investigation_report.md):
- **Pass A results:** `BrowserAgent` dropped to **1 single run (`17` calls, `570,500` chars vs `3.79M` baseline, `16/16` tools `100%` OK, `0` screenshots)**; `download_url` pulled 3 full-res Pexels images; `s2` created the folder in `21.4 s`; `s3` verified the folder; `s4` wrote `destinations_info.txt` by `10:33:22 AM`.
- **New bug uncovered (`Batch 2.5`):** `DesktopVerifier.required_action_ids()` rejected `write_file` / PowerShell `Set-Content` whenever instructions said `"write"`, trapping `s4 → s5 → s6 → s7` in 4× rejection loops (`~6.4 min` / `40` LLM calls wasted). Fixed in the revised **Pass B** plan above!

---

## 11. Follow-Up Investigation: Full 6-Task Benchmark (`113244`) & Speedup Observations

> **Benchmark Run Inspected:** [`benchmark_results_20261221_113244.md`](file:///c:/d/Codes/Atlas/logs/benchmark_results_20261221_113244.md) ([JSON](file:///c:/d/Codes/Atlas/logs/benchmark_results_20261221_113244.json))
> **Timing Note:** `--all --clean` started at `11:11:46 AM` (before our `11:14–11:21` Task-1 speedup edits loaded), so Tasks 1–2 in `--all` still ran pre-speedup `system.py` / planning code. Standalone Task 1 after those speedups ([`cbe5dfd7`](file:///c:/d/Codes/Atlas/logs/benchmark_results_20261221_112149.md)) completed in **`70.48 s` (`1/1` step, `8` calls, `0` replans)**.

### Overall 6-Task Results (`6 / 6 PASSED`)

| # | Task | Status | Steps | Wall (s) | LLM Calls (`M / B / D`) | Prompt Tok (`Cached %`) | Out Tok | Replans / Retries | Key Observation |
|---|---|---|---:|---:|---|---|---:|---|---|
| `1` | `desktop_powershell_report` (`ee8d2511`) | `COMPLETED` | `2/2` | `180.30` | `24` (`5 / 0 / 19`) | `51,846` (`2.5%`) | `4,196` | `1 / 0` | Pre-`11:14` split into `s1`+`s2`; `s2` failed verification 4× (`63.6 s`) using `read_file` before replan `s3` (`16.7 s`) passed. Standalone post-speedup [`cbe5dfd7`](file:///c:/d/Codes/Atlas/logs/benchmark_results_20261221_112149.md): **`70.48 s`, `8` calls**. |
| `2` | `tourist_images` (`bef8c9fc`) | `COMPLETED` | `4/4` | `746.80` | `67` (`7 / 29 / 31`) | `415,341` (`3.5%`) | `12,910` | `0 / 1` | Downloaded **3 full-res Wikimedia images** (`4.64 MB`, `3.37 MB`, `1.90 MB`) + created `Destinations_Info.txt` (`194 B`). First ever `4/4 COMPLETED` end-to-end! |
| `3` | `gmail_summary` (`e905592a`) | `COMPLETED` | `2/2` | `95.83` | `6` (`3 / 3 / 0`) | `24,101` (`0.0%`) | `1,975` | `0 / 0` | Cleanest run: `BROWSER` needed only 2 actions (`navigate`, `done`); `MAIN` summarized top 5 Inbox emails; `0` screenshots / `0` errors. |
| `4` | `gmail_to_notepad` (`58795dd4`) | `COMPLETED` | `2/2` | `108.94` | `14` (`4 / 3 / 7`) | `48,289` (`5.2%`) | `2,174` | `0 / 0` | Reused Gmail in `23.6 s`; `DESKTOP` GUI step properly kept `UI_TREE` and executed `open_application` + `keyboard_type` into Notepad. |
| `5` | `web_table_to_csv` (`5424a4f1`) | `COMPLETED` | `3/3` | `98.52` | `19` (`5 / 5 / 9`) | `63,035` (`4.1%`) | `4,146` | `0 / 0` | Extracted Wikipedia India states area table and saved valid `top_states.csv` (`131 B`) inside `Desktop\AtlasBenchmark`. |
| `6` | `test_form_fill` (`424e1fc6`) | `COMPLETED` | `1/1` | `49.50` | `11` (`3 / 8 / 0`) | `41,763` (`0.0%`) | `2,090` | `0 / 0` | Filled all controls cleanly + submitted; triggered 1 JPEG vision screenshot ([`shot-196d59b60a.jpg`](file:///c:/d/Codes/Atlas/data/browser-runs/dd60173a116b411bbffcdfcc8ffb20d7/screenshots/shot-196d59b60a.jpg), only **`10.5 KB`**!). |
| — | **Total (`113244`)** | **`6/6`** | **`14/14`** | **`1,279.89`** | **`141`** | **`644,375`** | **`27,491`** | **`1 / 1`** | **Every benchmark goal succeeded.** |

### Specific Failures, Retries & Slowdowns Observed (Input for Next Improvement Plan)

1. **Task 1 `s2` (`40df80ae`, `63.6 s` failure) — `Upstream task data` keyword bleed into `required_action_ids()`:**
   - Even when `read_file` succeeded (`C:\Users\omjai\Desktop\AtlasBenchmark\system_info.txt`), `VerificationManager.required_action_ids()` inspects `" ".join((state.task.objective, *state.task.instructions))`, which includes `WorkerAdapter`'s `Upstream task data` summary (`...write system_info.txt...`). Because `"write"` appeared in upstream context and `read_file` was not in `allowed`, completion got rejected 4× with `"Perform the requested operation in this run and cite its tool action ID"`.
   - *Action needed for next plan:* Only scan the current task's objective + own instructions/constraints (exclude `"Upstream task data:"` handoff blocks!), or include `read_file` when the step objective is purely verification (`verify`/`read`/`check`).
2. **Task 2 `s3` retry trap (`165c5286` → `e30a290d`, `+119 s` & `2` tool fails):**
   - `s3` Attempt 1 moved all 3 files cleanly out of `09689dd9/artifacts`, but misnamed Hawa Mahal as `Jaipur_Palace.jpg` instead of `Hawa_Mahal.jpg`. `MainAgent` rightly caught it and queued a retry.
   - However, Attempt 2 (`e30a290d`) still received the original instruction to move from `artifacts\taj_mahal_agra_india.jpeg`, which **no longer existed** (`ItemNotFoundException`), and then hit a `30 s` PowerShell command timeout before recovering and fixing `Jaipur_Palace.jpg`.
   - *Action needed for next plan:* On retry after a partial move/eval rejection, `WorkerAdapter` / `Move-Item` instructions should check destination folder first before failing on already-moved `artifacts/` source files.
3. **Task 2 `BrowserAgent` `s1` (`09689dd9`, `512.9 s`, `29` LLM calls, `28` actions):**
   - Accounted for **~40%** of the entire 6-task benchmark runtime! Hit one `5 s` `wait_for(network_idle)` timeout on Wikimedia/Google, took `1` screenshot (`qwen3-vl` switch), and spent `28` actions hopping through search results + Commons pages to download 3 photos.
4. **Pre-`11:14` `read_file` `$env:USERPROFILE` error (`1c482a5d` in Task 2 `s4`):**
   - Fired once during `--all` because Python loaded `system.py` at `11:11`; already fixed in [`desktop_agent/tools/system.py`](file:///c:/d/Codes/Atlas/desktop_agent/tools/system.py#L99-L139).
5. **Low prompt cache hits (`0%–5.2%`) & slow serial `zai.glm-5` calls (`141` calls → `1,280 s`):**
   - Nearly all wall time is serial LLM latency on `zai.glm-5` (`~8–15 s` avg per call) with shifting prefixes (`browser_state`, `recent_actions`, dynamic prompts).
   - Ready to benchmark faster models (`zai.glm-4.7-flash` for Desktop / Main execution / verification) on the expanded **12-task complex benchmark suite** next!
