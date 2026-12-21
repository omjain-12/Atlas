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
        """Save UTF-8 text inside this run's workspace (`scratch/...` for working notes, or `<name>` for final artifacts). Use append to preserve existing content."""
        path = self.runtime.artifact_file(file_name)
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
        """Read UTF-8 artifacts with pagination. Retained content IDs are stored as <id>.json."""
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
        """Replace one unambiguous occurrence in a UTF-8 artifact."""
        path = self.runtime.resolve_read(file_name)
        text = path.read_text(encoding="utf-8")
        if not old_text or text.count(old_text) != 1:
            raise ValueError("old_text must match exactly once.")
        path.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        return {"path": str(path), "replaced": True}

    @action(mutating=False, interaction_method=InteractionMethod.ARTIFACT)
    def save_as_pdf(self, file_name: str = "page.pdf"):
        """Save the current page as PDF through its existing CDP browser connection."""
        path = self.runtime.artifact_file(file_name)
        if path.suffix.lower() != ".pdf":
            raise ValueError("Use a .pdf filename.")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.runtime.session.get_active_page().pdf(
            path=str(path), print_background=True
        )
        self.runtime._register_artifact(path)
        return {"path": str(path), "bytes": path.stat().st_size}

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

        resp = req.get(url, timeout=15000)
        status = getattr(resp, "status", 0)
        ok = getattr(resp, "ok", 200 <= status < 400)
        if not ok:
            raise ValueError(f"Download failed with HTTP status {status} for {url}")

        data = resp.body()
        if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
            raise ValueError(f"Downloaded empty response from {url}")
        max_bytes = 50 * 1024 * 1024
        if len(data) > max_bytes:
            raise ValueError(f"Downloaded file exceeds 50 MB limit ({len(data)} bytes).")

        headers = getattr(resp, "headers", {}) or {}
        content_type = str(
            headers.get("content-type", headers.get("Content-Type", ""))
        ).lower()
        binary_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".svg", ".pdf", ".zip"}
        if Path(safe_name).suffix.lower() in binary_exts and "text/html" in content_type:
            raise ValueError(
                f"URL returned HTML ({content_type}) instead of a binary/image file; use the direct media URL or site Download button."
            )

        if save_to_downloads and isinstance(getattr(self.runtime.session, "downloads_dir", None), Path):
            dl_dir = self.runtime.session.downloads_dir
            dl_dir.mkdir(parents=True, exist_ok=True)
            unique_fn = getattr(self.runtime.session, "_unique_download_path", None)
            target = unique_fn(safe_name) if callable(unique_fn) else (dl_dir / safe_name)
        else:
            target = self.runtime.artifact_file(safe_name)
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
        self.runtime.completion = {
            "answer": answer.strip(),
            "success": success,
            "evidence": evidence,
            "evidence_ids": list(evidence_ids),
            "report_file": resolved_report_name or report_file,
            "report_path": report_path,
            "report_content": report_content,
        }
        return self.runtime.completion
