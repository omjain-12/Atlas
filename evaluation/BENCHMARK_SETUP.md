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
