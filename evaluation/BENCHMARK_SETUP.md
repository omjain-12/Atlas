# Running the 20 frontend presets

Start or restart the frontend with `.venv\Scripts\python.exe frontend.py --no-open`, then open http://127.0.0.1:8765. Select T01–T20 and click **Load Preset**, then **Run Task**. Loading prepares fixtures and starts a fresh MainAgent session, but does not call an LLM. Existing legacy presets remain separately labeled.

No prompt substitutions are needed. Each load creates a unique `data/benchmark_runs/<run-id>` directory with the required inputs and binds absolute paths and local URLs into the prompt. The frontend itself serves the controlled website and synthetic mailbox; keep it running during the task. Local test pages do not require accounts or an additional server. Reloading a preset creates a new repetition and preserves earlier results.

T03 requires Windows Calculator. For its specified stale-window setup, enter 999 in Calculator and put an unrelated Notepad window in front before running. This optional preparation is manual; the loader does not manipulate your open apps. Other presets prepare their file and website inputs automatically. Actual task execution still needs Atlas's usual model/provider configuration and browser/desktop dependencies.

T17: when asked which Alex, reply “Alex Chen from design.” T18: after completion, send the displayed revised-requirements follow-up using the same composer/session. T19: at the PDF checkpoint, reply “Cancel the rest. Keep the text report.” Use the human-intervention reply box when Atlas is waiting for one. Do not click Load Preset again for these follow-ups, since that starts a fresh run.

The setup panel shows the test comment and scripted follow-up, separate from the prompt. Expected answers remain in the specification. `_initial_inputs` preserves initial file contents; `_fixture_state.json` records saved drafts, sends, submissions and retry state. `_run.json` records the bound prompt. These are evaluator records, not agent completion evidence. Inspect actual output files, page state and traces against the specification. The mock mailbox is intentionally simple and does not measure Gmail compatibility. The long-policy fixture is approximately 20,000 words. T20's alternate infeasibility variant is not included as a selectable preset yet.

Fixture tests: `.venv\Scripts\python.exe -m unittest evaluation.test_benchmark_presets -v`. These do not run Atlas or use model tokens. No automated task-quality scorer is installed by this change.
