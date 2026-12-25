# Browser Tabular Extraction Skill

### [SKILL-001] Structured Page Search And Incremental Row Capture
Locate target tables using `search_page` or sectioned `read_page_content` before paginating from the top. Record exact column headers, units, dates, and row values incrementally via `write_file(file_name='scratch/notes.md', ..., append=True)` rather than keeping large tables only in volatile memory. Never round, normalize, or fabricate missing cells; mark unreadable or absent cells explicitly.

### [SKILL-002] Structured Table Deliverable Handoff
Write complete extracted tables or comparative summaries via `write_file(file_name='report.md', ...)` (or structured CSV/JSON artifact in the workspace) and finish with `done` citing observed `evidence_ids`, exact file paths, and matching row counts. Do not switch tabs solely to re-read pages whose `evidence_ids` were already captured.
