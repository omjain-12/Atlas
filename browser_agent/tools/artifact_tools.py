from ..models import InteractionMethod
from .base import action


class ArtifactTools:
    def __init__(self, runtime):
        self.runtime = runtime

    @action(mutating=False, interaction_method=InteractionMethod.ARTIFACT)
    def write_file(self, file_name: str, content: str, append: bool = False):
        """Save UTF-8 text inside this run's artifact directory. Use append to preserve existing content."""
        path = self.runtime.artifact_file(file_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a" if append else "w", encoding="utf-8") as stream:
            stream.write(content)
        self.runtime._register_artifact(path)
        return {"path": str(path), "characters_written": len(content)}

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
    def done(self, answer: str, evidence_ids: list[str], success: bool = True):
        """Finish with an answer and IDs of observed evidence. Writing tasks require verified insertion evidence."""
        if success and not evidence_ids:
            raise ValueError("Successful completion requires observed evidence IDs.")
        if not answer.strip() or len(evidence_ids) > 8:
            raise ValueError(
                "Provide a nonempty answer and at most eight evidence IDs."
            )
        missing = [key for key in evidence_ids if key not in self.runtime.evidence]
        if missing:
            raise ValueError("Unknown evidence IDs: " + ", ".join(missing))
        evidence = [self.runtime.evidence[key] for key in evidence_ids]
        self.runtime.completion = {
            "answer": answer,
            "success": success,
            "evidence": evidence,
            "evidence_ids": list(evidence_ids),
        }
        return self.runtime.completion
