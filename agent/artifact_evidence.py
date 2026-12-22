"""Path and file evidence shared across MainAgent handoffs and verification."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable

EXTENSIONS = "txt|md|csv|json|log|xlsx|pdf|png|jpe?g|webp|zip"
PATH_PATTERN = re.compile(
    rf"[A-Za-z]:\\[^\r\n\"'<>|]*?\.(?:{EXTENSIONS})(?=$|[\s\"'<>|,;:)])",
    re.IGNORECASE,
)


def paths_in_text(text: str) -> list[str]:
    """Extract full Windows paths, including spaces, without assuming basename uniqueness."""
    return list(dict.fromkeys(m.group(0) for m in PATH_PATTERN.finditer(text or "")))


def file_evidence(raw_path: str, *, preview_chars: int = 2500) -> Dict[str, Any]:
    path = Path(raw_path)
    result: Dict[str, Any] = {"path": str(path), "exists": path.is_file()}
    if not result["exists"]:
        return result
    try:
        stat = path.stat()
        result["bytes"] = stat.st_size
        result["media_type"] = path.suffix.lower()
        result["identity"] = f"{stat.st_size}:{stat.st_mtime_ns}"
        if stat.st_size == 0:
            result["valid_format"] = False
            return result
        if path.suffix.lower() in {".txt", ".md", ".csv", ".json", ".log"}:
            with path.open("r", encoding="utf-8-sig") as stream:
                result["content_preview"] = stream.read(preview_chars)
            result["valid_format"] = bool(result["content_preview"].strip())
        return result
    except (OSError, UnicodeError) as exc:
        result["valid_format"] = False
        result["error"] = str(exc)
        return result


def register_artifacts(state: Any, step: Any, artifacts: Dict[str, str]) -> None:
    for alias, raw_path in artifacts.items():
        if not alias or not raw_path:
            continue
        state.artifact_registry[alias] = raw_path
        step.produced_artifacts[alias] = raw_path
        info = file_evidence(raw_path)
        info["producer_step"] = step.id
        info["role"] = "internal" if "handoff" in alias or "synthesis" in alias else "deliverable"
        state.artifact_metadata[alias] = info


def match_existing_paths(texts: Iterable[str]) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for text in texts:
        for raw_path in paths_in_text(text):
            path = Path(raw_path)
            if path.is_file():
                found[f"file:{path}"] = str(path)
    return found
