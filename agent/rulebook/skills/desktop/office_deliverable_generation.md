# Desktop Office Deliverable Generation Skill

### [SKILL-005] Direct Scripted Workbook And PDF Generation
For `.xlsx` workbooks or `.pdf` reports, call `create_excel_workbook` or `create_pdf_from_html` directly instead of launching Excel or Word GUIs for cell-by-cell typing, and never create 0-byte placeholders. Write large HTML or markdown source incrementally via `write_file(..., append=false)` then `write_file(..., append=true)` and pass `source_html_path` to `create_pdf_from_html`. Specify UTF-8 or UTF-8-BOM encoding when writing CSV deliverables via PowerShell.

### [SKILL-006] Upstream Contract Fidelity And Deliverable Readback
Read the authorized upstream contract or staged input file before writing a deliverable, and copy source headers, names, IDs, dates, and numbers verbatim without silent modification or enrichment. Verify the generated artifact is non-empty and passes structural readback before reporting completion.
