# Browser File Download Handoff Skill

### [SKILL-003] Direct Asset Download And HTTP Retry Hygiene
When fetching requested documents, datasets, or images, prefer direct `download_url(url, filename)` on the verified full-source URL rather than saving low-resolution thumbnails or `data:image/` previews. If `download_url` fails with HTTP 401, 403, or 429, stop retrying the identical URL and click the page's native Download control or switch to an alternate clean source.

### [SKILL-004] Non-Zero Byte Download Verification
Confirm that the expected filename exists with non-zero bytes in `recent_downloads` or `workspace_files` before ending search or declaring completion. Once verified, stop searching extra mirror sites and return `done` with the confirmed artifact path and observed `evidence_ids`.
