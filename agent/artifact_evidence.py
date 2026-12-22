"""Path and file evidence shared across MainAgent handoffs and verification."""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable

EXTENSIONS = "txt|md|csv|json|log|xlsx|pdf|png|jpe?g|webp|zip"
PATH_PATTERN = re.compile(
    rf"[A-Za-z]:\\[^\r\n\"'<>|]*?\.(?:{EXTENSIONS})(?=$|[\s\"'<>|,;:)])",
    re.IGNORECASE,
)
FILENAME_PATTERN = re.compile(
    rf"(?<![A-Za-z0-9_./\\])([A-Za-z0-9][A-Za-z0-9_-]*\.(?:{EXTENSIONS}))(?=$|[\s\"'<>|,;:)])",
    re.IGNORECASE,
)
QUOTED_FILENAME_PATTERN = re.compile(
    rf"[\"']([^\"'\r\n]+?\.(?:{EXTENSIONS}))[\"']",
    re.IGNORECASE,
)


def _is_plumbing_artifact(path_str: str) -> bool:
    path = Path(path_str)
    if path.name.lower() in {"observations.jsonl", "actions.jsonl", "trace.jsonl", "trace.html", "result.json"}:
        return True
    return path.name.lower().startswith("run_") and path.suffix.lower() == ".jsonl"


def paths_in_text(text: str) -> list[str]:
    """Extract full Windows paths, including spaces, without assuming basename uniqueness."""
    return list(dict.fromkeys(m.group(0) for m in PATH_PATTERN.finditer(text or "")))


def filenames_in_text(text: str) -> list[str]:
    names = []
    matches = list(FILENAME_PATTERN.finditer(text or "")) + list(QUOTED_FILENAME_PATTERN.finditer(text or ""))
    for match in matches:
        name = match.group(1).strip()
        for prefix in ("create ", "write ", "save ", "generate ", "the "):
            if name.lower().startswith(prefix):
                name = name[len(prefix):].strip()
        if name and name not in names:
            names.append(name)
    return names


def referenced_paths(texts: Iterable[str], fallback_dirs: Iterable[str] = ()) -> Dict[str, str]:
    combined = "\n".join(str(text or "") for text in texts)
    full_paths = paths_in_text(combined)
    directories = list(dict.fromkeys(str(Path(path).parent) for path in full_paths))
    if not directories:
        directories = [str(Path(path)) for path in fallback_dirs if path]

    found: Dict[str, str] = {}
    for raw_path in full_paths:
        found[f"detected:{raw_path}"] = raw_path

    for directory in directories:
        for filename in filenames_in_text(combined):
            candidate = str(Path(directory) / filename)
            found.setdefault(f"detected:{candidate}", candidate)
    return found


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
            if path.suffix.lower() == ".csv":
                with path.open("r", encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.reader(stream))
                headers = rows[0] if rows else []
                result["headers"] = headers
                result["row_count"] = max(0, len(rows) - 1)
                result["valid_format"] = bool(headers) and all(len(row) == len(headers) for row in rows[1:])
                if not result["valid_format"]:
                    result["error"] = "CSV rows do not have a consistent field count."
            elif path.suffix.lower() == ".json":
                try:
                    with path.open("r", encoding="utf-8-sig") as stream:
                        json.load(stream)
                    result["valid_format"] = True
                except json.JSONDecodeError as exc:
                    result["valid_format"] = False
                    result["error"] = f"Invalid JSON: {exc}"
        return result
    except (OSError, UnicodeError) as exc:
        result["valid_format"] = False
        result["error"] = str(exc)
        return result


def register_artifacts(
    state: Any,
    step: Any,
    artifacts: Dict[str, str],
    texts: Iterable[str] = (),
) -> None:
    for alias, raw_path in artifacts.items():
        if not alias or not raw_path:
            continue
        state.artifact_registry[alias] = raw_path
        step.produced_artifacts[alias] = raw_path
        info = file_evidence(raw_path)
        info["producer_step"] = step.id
        info["role"] = "internal" if "handoff" in alias or "synthesis" in alias else "deliverable"
        state.artifact_metadata[alias] = info

    for alias, raw_path in referenced_paths(texts).items():
        path = Path(raw_path)
        if not path.is_file() or _is_plumbing_artifact(raw_path):
            continue
        alias = f"{step.id}:{path.name}"
        if alias in state.artifact_registry:
            continue
        state.artifact_registry[alias] = str(path)
        step.produced_artifacts[alias] = str(path)
        info = file_evidence(str(path))
        info["producer_step"] = step.id
        info["role"] = "deliverable"
        state.artifact_metadata[alias] = info


def match_existing_paths(texts: Iterable[str]) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for text in texts:
        for raw_path in paths_in_text(text):
            path = Path(raw_path)
            if path.is_file():
                found[f"file:{path}"] = str(path)
    return found
