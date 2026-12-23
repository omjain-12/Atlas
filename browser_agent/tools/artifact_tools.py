import base64
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from ..models import InteractionMethod, VerificationLevel
from .base import action


class ArtifactTools:
    def __init__(self, runtime):
        self.runtime = runtime

    @action(mutating=False, interaction_method=InteractionMethod.ARTIFACT)
    def write_file(self, file_name: str, content: str, append: bool = False):
        """Save UTF-8 text inside this run's writable workspace (`scratch/...` or `<name>`). Use append to preserve existing content."""
        path = self.runtime.resolve_write(file_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a" if append else "w", encoding="utf-8") as stream:
            stream.write(content)
        self.runtime._register_artifact(path)
        rel_path = path.relative_to(self.runtime.directory).as_posix()
        evidence_id = self.runtime.remember_evidence(
            "artifact_write",
            {
                "file_name": rel_path,
                "path": str(path),
                "characters_written": len(content),
                "total_bytes": path.stat().st_size,
                "append": append,
            },
        )
        return {
            "path": str(path),
            "file_name": rel_path,
            "characters_written": len(content),
            "total_bytes": path.stat().st_size,
            "evidence_id": evidence_id,
        }

    @action(mutating=False, interaction_method=InteractionMethod.ARTIFACT)
    def read_file(self, file_name: str, start: int = 0, max_chars: int = 12000):
        """Read UTF-8 artifacts or granted read-only inputs with pagination."""
        text = self.runtime.resolve_read(file_name).read_text(encoding="utf-8")
        start = max(start, 0)
        end = min(start + min(max(max_chars, 1), 16000), len(text))
        return {
            "text": text[start:end],
            "next_start": end if end < len(text) else None,
            "truncated": end < len(text),
        }

    @action(mutating=False, interaction_method=InteractionMethod.ARTIFACT)
    def replace_file(self, file_name: str, old_text: str, new_text: str):
        """Replace one unambiguous occurrence in a writable UTF-8 scratch or artifact file."""
        path = self.runtime.resolve_write(file_name, must_exist=True)
        text = path.read_text(encoding="utf-8")
        if not old_text or text.count(old_text) != 1:
            raise ValueError("old_text must match exactly once.")
        path.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        self.runtime._register_artifact(path)
        rel_path = path.relative_to(self.runtime.directory).as_posix()
        evidence_id = self.runtime.remember_evidence(
            "artifact_replace",
            {
                "file_name": rel_path,
                "path": str(path),
                "total_bytes": path.stat().st_size,
            },
        )
        return {"path": str(path), "file_name": rel_path, "replaced": True, "evidence_id": evidence_id}

    @action(mutating=False, interaction_method=InteractionMethod.ARTIFACT)
    def save_as_pdf(self, file_name: str = "page.pdf"):
        """Save the current page as PDF through its existing CDP browser connection."""
        path = self.runtime.resolve_write(file_name)
        if path.suffix.lower() != ".pdf":
            raise ValueError("Use a .pdf filename.")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.runtime.session.get_active_page().pdf(
            path=str(path), print_background=True
        )
        self.runtime._register_artifact(path)
        return {"path": str(path), "bytes": path.stat().st_size}

    @staticmethod
    def _fetch_via_page(page, url: str, max_bytes: int) -> Optional[tuple[bytes, str]]:
        """Fallback in-page fetch for hosts returning 401/403/429 to raw APIRequestContext."""
        if not hasattr(page, "evaluate"):
            return None
        try:
            payload = page.evaluate(
                """async ({url, maxBytes}) => {
                    try {
                        const res = await fetch(url, {credentials: 'include'});
                        const ctype = (res.headers.get('content-type') || '').toLowerCase();
                        if (!res.ok) return {ok: false, status: res.status, contentType: ctype};
                        const buf = await res.arrayBuffer();
                        if (!buf || buf.byteLength === 0) return {ok: false, status: res.status, empty: true};
                        if (buf.byteLength > maxBytes) return {ok: false, status: res.status, tooLarge: buf.byteLength};
                        const bytes = new Uint8Array(buf);
                        let bin = '';
                        const chunk = 0x8000;
                        for (let i = 0; i < bytes.length; i += chunk) {
                            bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
                        }
                        return {ok: true, status: res.status, contentType: ctype, b64: btoa(bin)};
                    } catch (e) {
                        return {ok: false, error: String(e)};
                    }
                }""",
                {"url": url, "maxBytes": max_bytes},
            )
        except Exception:
            return None
        if not isinstance(payload, dict) or not payload.get("ok") or not isinstance(payload.get("b64"), str):
            return None
        try:
            raw = base64.b64decode(payload["b64"], validate=True)
            return raw, str(payload.get("contentType") or "")
        except Exception:
            return None

    @action(mutating=False, interaction_method=InteractionMethod.ARTIFACT)
    def download_url(
        self,
        url: str,
        file_name: str,
        save_to_downloads: bool = False,
    ):
        """Download a direct HTTP(S) resource (image, PDF, file) using the browser's authenticated session/cookies. Use instead of right-click Save As."""
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("download_url requires an http:// or https:// URL.")
        safe_name = Path(str(file_name or "")).name.strip()
        if not safe_name or safe_name in {".", ".."}:
            raise ValueError("Provide a valid file_name such as 'taj_mahal.jpg'.")

        page = self.runtime.session.get_active_page()
        ctx = getattr(page, "context", None)
        req = getattr(ctx, "request", None) if ctx is not None else None
        if req is None:
            raise RuntimeError("Browser context request client is unavailable.")

        max_bytes = 50 * 1024 * 1024
        page_url = str(getattr(page, "url", "") or "")
        req_headers = {
            "User-Agent": "AtlasBrowserAgent/1.0 (+https://localhost; research) Mozilla/5.0",
            "Accept": "*/*",
        }
        if page_url.startswith(("http://", "https://")):
            req_headers["Referer"] = page_url

        try:
            resp = req.get(url, headers=req_headers, timeout=15000)
        except TypeError:
            resp = req.get(url, timeout=15000)

        status = getattr(resp, "status", 0)
        ok = getattr(resp, "ok", 200 <= status < 400)
        data: Optional[bytes] = None
        content_type = ""

        if ok:
            raw_data = resp.body()
            if not isinstance(raw_data, (bytes, bytearray)) or len(raw_data) == 0:
                raise ValueError(f"Downloaded empty response from {url}")
            data = bytes(raw_data)
            headers = getattr(resp, "headers", {}) or {}
            content_type = str(
                headers.get("content-type", headers.get("Content-Type", ""))
            ).lower()
        else:
            if status in {401, 403, 429}:
                fallback = self._fetch_via_page(page, url, min(max_bytes, 15 * 1024 * 1024))
                if fallback is not None:
                    data, content_type = fallback
            if data is None:
                hint = (
                    " Do not retry the exact same URL with download_url — click the page's native "
                    "Download button or pick an alternate image URL/source."
                    if status in {401, 403, 429}
                    else ""
                )
                raise ValueError(f"Download failed with HTTP status {status} for {url}.{hint}")

        if len(data) > max_bytes:
            raise ValueError(f"Downloaded file exceeds 50 MB limit ({len(data)} bytes).")

        binary_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".svg", ".pdf", ".zip"}
        if Path(safe_name).suffix.lower() in binary_exts and "text/html" in content_type:
            raise ValueError(
                f"URL returned HTML ({content_type}) instead of a binary/image file; use the direct media URL or site Download button."
            )

        if save_to_downloads:
            step_dl = getattr(self.runtime.session, "_step_downloads_dir", None)
            if isinstance(step_dl, Path):
                dl_dir = step_dl
            elif getattr(self.runtime, "_has_attempt_dir", False):
                dl_dir = self.runtime.downloads_dir
            elif isinstance(getattr(self.runtime.session, "downloads_dir", None), Path):
                dl_dir = self.runtime.session.downloads_dir
            else:
                dl_dir = self.runtime.downloads_dir
            dl_dir.mkdir(parents=True, exist_ok=True)
            unique_fn = getattr(self.runtime.session, "_unique_download_path", None)
            if callable(unique_fn) and dl_dir == getattr(self.runtime.session, "downloads_dir", None):
                target = unique_fn(safe_name)
            else:
                target = dl_dir / safe_name
                if target.exists():
                    stem, suffix = target.stem, target.suffix
                    idx = 1
                    while (dl_dir / f"{stem} ({idx}){suffix}").exists():
                        idx += 1
                    target = dl_dir / f"{stem} ({idx}){suffix}"
        else:
            target = self.runtime.resolve_write(safe_name)
            target.parent.mkdir(parents=True, exist_ok=True)

        target.write_bytes(data)
        self.runtime._register_artifact(target)
        evidence_id = self.runtime.remember_evidence(
            "file_download",
            {
                "url": url,
                "file_name": safe_name,
                "path": str(target),
                "bytes": len(data),
                "content_type": content_type,
            },
            verification_level=VerificationLevel.OBSERVED,
        )
        return {
            "path": str(target),
            "file_name": safe_name,
            "bytes": len(data),
            "content_type": content_type,
            "evidence_id": evidence_id,
            "verification_level": VerificationLevel.OBSERVED.value,
        }

    @action(
        ends_batch=True,
        mutating=False,
        interaction_method=InteractionMethod.ARTIFACT,
    )
    def done(
        self,
        answer: str,
        evidence_ids: list[str],
        success: bool = True,
        report_file: Optional[str] = None,
    ):
        """Finish with an answer (and optional saved workspace report_file) plus observed evidence_ids. Writing tasks require verified insertion evidence."""
        if success and not evidence_ids:
            raise ValueError("Successful completion requires observed evidence IDs.")
        if len(evidence_ids) > 8:
            raise ValueError("Provide at most eight evidence IDs.")

        resolver = getattr(self.runtime, "resolve_evidence", None)
        resolved = {
            key: resolver(key) if resolver is not None else self.runtime.evidence.get(key)
            for key in evidence_ids
        }
        missing = [key for key, record in resolved.items() if record is None]
        if missing:
            hints = []
            known_evidence = list(self.runtime.evidence.keys())[-8:]
            if known_evidence:
                hints.append(f"valid evidence_ids={known_evidence}")
            current_obs = getattr(self.runtime.observation, "observation_id", None)
            observations = getattr(self.runtime, "observations", {})
            if current_obs and current_obs in observations:
                hints.append(f"current observation_id={current_obs}")
            suffix = f" ({'; '.join(hints)})" if hints else ""
            raise ValueError("Unknown evidence IDs: " + ", ".join(missing) + suffix)

        report_path: Optional[str] = None
        report_content: Optional[str] = None
        resolved_report_name: Optional[str] = None
        if report_file:
            target = self.runtime.resolve_read(report_file)
            if not target.is_file():
                raise ValueError(f"Report file does not exist: {report_file}")
            text = target.read_text(encoding="utf-8")
            if not text.strip():
                raise ValueError(f"Report file is empty: {report_file}")
            report_path = str(target)
            report_content = text
            try:
                resolved_report_name = target.relative_to(
                    self.runtime.directory
                ).as_posix()
            except ValueError:
                resolved_report_name = report_file

        if not answer.strip() and not report_content:
            raise ValueError(
                "Provide a nonempty answer or a valid report_file with at most eight evidence IDs."
            )

        evidence = [resolved[key] for key in evidence_ids]
        completion: Dict[str, Any] = {
            "answer": answer.strip(),
            "success": success,
            "evidence": evidence,
            "evidence_ids": list(evidence_ids),
            "report_file": resolved_report_name or report_file,
            "report_path": report_path,
            "report_content": report_content,
        }
        if getattr(self.runtime, "collection_set", None) and self.runtime.collection_set.insertion_order:
            req = list((getattr(self.runtime, "execution_contract", {}) or {}).get("required_fields") or [])
            completion["collection_coverage"] = self.runtime.collection_set.to_compact_report(req)
            completion["collection_state"] = self.runtime.collection_set.to_artifact_payload(req)
        self.runtime.completion = completion
        return self.runtime.completion
