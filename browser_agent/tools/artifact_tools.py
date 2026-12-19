from typing import Optional

from ..models import InteractionMethod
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
