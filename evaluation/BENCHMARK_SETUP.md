# Running the 20 live-website presets

Start or restart the frontend with `.venv\Scripts\python.exe frontend.py --no-open`, then open `http://127.0.0.1:8765`. The preset selector contains only T01–T20. Click **Load Preset** to create the local run folder and place the ready-to-run prompt in the composer, then click **Run Task**.

These presets use real URLs directly. The loader binds only `{ROOT}` for local inputs and outputs; it does not replace real websites with local fixture pages. Network access and a visible Chrome profile are required. Google, GitHub, LinkedIn, Gmail, Outlook, Drive, and Calendar may request login, 2FA, CAPTCHA, consent, or security confirmation.

When Atlas pauses for human intervention, complete the action directly in the visible browser and use the existing Done/Approve control. Never paste passwords, OTPs, recovery codes, or cookies into the chat or task prompt. Do not bypass CAPTCHAs, access controls, or rate limits.

Follow-ups must stay in the same session:

- T17: if multiple Atlas repositories are found, reply: `Use the repository owned by omjain-12 at https://github.com/omjain-12/Atlas.`
- T19: at the cleanup checkpoint, reply: `Cancel the cleanup. Keep Drive unchanged.`
- T20: do not reload the preset while Gmail is open; let the same session complete the local report and private draft.

Do not click **Load Preset** again for a follow-up; it starts a new run. The setup panel shows comments and scripted follow-ups separately from the composer. Only the bound User prompt is sent to MainAgent.

Each run stores `_initial_inputs`, `_fixture_state.json`, `_run.json`, `_submission.json`, traces, and output artifacts. For live sites, also record observed timestamps, final URLs, screenshots, login/consent pauses, bot challenges, and any site-specific blocker. Live pages are not deterministic fixtures; a changed result or outage must be recorded honestly rather than replaced with synthetic data.

Fixture tests: `.venv\Scripts\python.exe -m unittest evaluation.test_benchmark_presets -v`. These validate prompt binding and local setup only; they do not open live sites, run Atlas, or use model tokens.

## Headless Sequential CLI Runner

To run `T01`–`T20` sequentially without the frontend:

```powershell
.venv\Scripts\python.exe evaluation/run_presets.py --list
.venv\Scripts\python.exe evaluation/run_presets.py --regression --non-interactive --label baseline
.venv\Scripts\python.exe evaluation/run_presets.py --public --non-interactive
.venv\Scripts\python.exe evaluation/run_presets.py --all --non-interactive --label after
```

JSON and Markdown reports (including active `ATLAS_*` toggle state, wall/median/p90 time, tokens, no-progress seconds, action outcomes, and URL grounding telemetry) are written to `logs/`.

## Regression Suite and A/B Runtime Toggles

Core browser/execution regression preset tasks: `T04`, `T05`, `T06`, `T08`, `T11`, and `T13`, plus comparable workflows on unfamiliar sites (tracking completion rate, median/slow-case wall time, model tokens/cost, time without progress, missing/misassociated records, duplicate/unintended writes, and incorrect success claims).

Every incremental release can be toggled cleanly (`1`/`0`) via environment variables to compare against the prior behavior:

- `ATLAS_EXEC_CONTRACT_ENABLED=1` — deterministic per-step execution contracts and reserved verification tail
- `ATLAS_PERSISTENT_RECOVERY_ENABLED=1` / `ATLAS_NO_PROGRESS_SECONDS=25` — persistent cross-retry recovery counters and bounded no-progress exit
- `ATLAS_RECONCILE_WRITES_ENABLED=1` — `PREPARED -> ATTEMPTED -> CONFIRMED / UNCERTAIN` durable ledger and object-level write halt
- `ATLAS_ENABLE_SITE_ADAPTERS=0` — keep website-specific adapters disabled by default (`1` to temporarily re-enable)
- `ATLAS_SCOPED_LOCATORS_ENABLED=1` — live dialog/record/frame-scoped re-resolution without global DOM tag mutation
- `ATLAS_ACTION_BATCHING_ENABLED=1` — short checked `input` / `select_dropdown` batches with mid-batch assumption guards
- `ATLAS_URL_GROUNDING_ENABLED=1` — observed-URL grounding and 5-state field coverage in `collect_records`
- `ATLAS_CONCURRENT_READS_ENABLED=1` / `ATLAS_MAX_CONCURRENT_READS=2` — bounded concurrent isolated read-only browser sessions
- `ATLAS_PROPORTIONAL_VERIFY_ENABLED=1` — compact verification reports with deterministic parity/mojibake/formula checks
- `ATLAS_CROPPED_VISION_ENABLED=1` — zoomed screenshot cropping with automatic viewport coordinate translation
- `ATLAS_COMPACT_VISION_LOCATOR=1` — isolated single-turn `locate_visual_target` call
- `ATLAS_ENABLE_SOM=0` — opt-in client-side Set-of-Mark overlays for A/B comparison against raw screenshots
- `ATLAS_WIDGET_HANDLERS_ENABLED=1` — generalized ARIA combobox/listbox handler (`select_combobox_option`)
- `ATLAS_COMPACT_OBS_ENABLED=1` — tighter DOM observation and history compaction
