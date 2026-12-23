"""Path and artifact registration backed by immutable RunStorage parcels."""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable

from .run_storage import (
    AvailabilityStatus,
    EvidenceCompleteness,
    ExecutionStatus,
    RunStorage,
    sha256_file,
)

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
    if path.name.lower() in {"observations.jsonl", "actions.jsonl", "trace.jsonl", "trace.html", "result.json", "manifest.json"}:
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
        result["availability"] = AvailabilityStatus.MISSING.value
        return result
    try:
        stat = path.stat()
        result["bytes"] = stat.st_size
        result["byte_length"] = stat.st_size
        result["media_type"] = path.suffix.lower()
        result["identity"] = f"{stat.st_size}:{stat.st_mtime_ns}"
        result["sha256"] = sha256_file(path)
        result["availability"] = AvailabilityStatus.AVAILABLE.value
        if stat.st_size == 0:
            result["valid_format"] = False
            result["evidence_completeness"] = EvidenceCompleteness.INVALID.value
            return result
        if path.suffix.lower() in {".txt", ".md", ".csv", ".json", ".log"}:
            result["encoding"] = "utf-8"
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
                else:
                    missing_cols = [
                        col
                        for idx, col in enumerate(headers)
                        if any(idx >= len(r) or not str(r[idx]).strip() for r in rows[1:])
                    ]
                    if missing_cols:
                        result["missing_fields"] = missing_cols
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
        result["availability"] = AvailabilityStatus.UNREADABLE.value
        result["error"] = str(exc)
        return result


def get_run_storage(state: Any) -> RunStorage | None:
    raw_run_dir = str(getattr(state, "run_dir", "") or "").strip()
    if not raw_run_dir:
        return None
    storage = RunStorage(raw_run_dir, run_id=getattr(state, "session_id", None))
    state.run_manifest_path = str(storage.manifest_path)
    return storage


def _to_exec_status(value: str) -> ExecutionStatus:
    normalized = str(value or "completed").strip().lower()
    for item in ExecutionStatus:
        if item.value == normalized:
            return item
    return ExecutionStatus.FAILED


def register_artifacts(
    state: Any,
    step: Any,
    artifacts: Dict[str, str],
    texts: Iterable[str] = (),
    *,
    execution_status: str = "completed",
    is_active_attempt: bool = True,
    attempt: int | None = None,
    plan_generation: int | None = None,
) -> None:
    storage = get_run_storage(state)
    exec_status = _to_exec_status(execution_status)
    eff_attempt = attempt if attempt is not None else max(1, int(getattr(step, "attempt_id", 1) or 1))
    eff_gen = plan_generation if plan_generation is not None else int(getattr(step, "plan_generation", 0) or 0)

    def _record_entry(alias: str, raw_path: str, *, authority: str) -> None:
        info = file_evidence(raw_path)
        info["producer_step"] = step.id
        info["attempt"] = eff_attempt
        info["plan_generation"] = eff_gen
        info["execution_status"] = exec_status.value
        info["role"] = "internal" if "handoff" in alias or "synthesis" in alias else "deliverable"

        canonical_path = raw_path
        if storage is not None:
            record = storage.publish_file(
                raw_path,
                producer_step=step.id,
                attempt=eff_attempt,
                plan_generation=eff_gen,
                alias=alias,
                authority_source=authority,
                execution_status=exec_status,
                is_active_attempt=is_active_attempt,
            )
            state.artifact_versions[record.artifact_id] = record.model_dump(mode="json")
            info["artifact_id"] = record.artifact_id
            info["version"] = record.version
            info["sha256"] = record.sha256
            info["byte_length"] = record.byte_length
            info["availability"] = record.availability.value
            info["evidence_completeness"] = record.evidence_completeness.value
            info["active_deliverable"] = record.active_deliverable
            if record.table_meta is not None:
                info["table_meta"] = record.table_meta.model_dump(mode="json")
            if record.storage_path:
                info["storage_path"] = record.storage_path
                canonical_path = record.storage_path
            if record.artifact_id not in step.produced_artifact_ids:
                step.produced_artifact_ids.append(record.artifact_id)
            if not is_active_attempt or not record.active_deliverable:
                state.artifact_metadata[f"{record.artifact_id}:{alias}"] = info
                return

        if not is_active_attempt:
            return
        state.artifact_registry[alias] = canonical_path
        step.produced_artifacts[alias] = canonical_path
        if step.worker_report and alias in (step.worker_report.artifacts or {}):
            step.worker_report.artifacts[alias] = canonical_path
        state.artifact_metadata[alias] = info

    for alias, raw_path in (artifacts or {}).items():
        if not alias or not raw_path:
            continue
        _record_entry(alias, raw_path, authority="producer_assigned")

    for _, raw_path in referenced_paths(texts).items():
        path = Path(raw_path)
        if _is_plumbing_artifact(raw_path):
            continue
        if storage is not None:
            cand = storage.record_candidate(step.id, raw_path, "model_prose")
            cand_dict = cand.model_dump(mode="json")
            if cand_dict not in state.evidence_candidates:
                state.evidence_candidates.append(cand_dict)
        if not path.is_file():
            continue
        alias = f"{step.id}:{path.name}"
        if alias in state.artifact_registry:
            continue
        _record_entry(alias, str(path), authority="evidence_candidate")


def authorize_objective_sources(state: Any) -> None:
    """Register existing local file paths explicitly named in the user objective/requirements."""
    storage = get_run_storage(state)
    if storage is None:
        return
    texts = [
        getattr(getattr(state, "task", None), "objective", "") or "",
        *(getattr(getattr(state, "task", None), "requirements", []) or []),
    ]
    for raw_path in paths_in_text("\n".join(str(t) for t in texts)):
        if _is_plumbing_artifact(raw_path):
            continue
        rec = storage.authorize_user_source(raw_path, step_id="user")
        if rec is None:
            storage.record_candidate("user", raw_path, "model_prose")
            continue
        state.artifact_versions[rec.artifact_id] = rec.model_dump(mode="json")
        state.artifact_registry.setdefault(rec.alias, rec.storage_path)
        state.artifact_metadata.setdefault(rec.alias, file_evidence(rec.storage_path))


def match_existing_paths(texts: Iterable[str]) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for text in texts:
        for raw_path in paths_in_text(text):
            path = Path(raw_path)
            if path.is_file():
                found[f"file:{path}"] = str(path)
    return found
