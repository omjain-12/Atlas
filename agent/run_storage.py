from __future__ import annotations

import csv
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import stat
import threading
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, Field

MAX_INLINE_TEXT_BYTES = 16384
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_MD_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")


class ArtifactKind(str, Enum):
    TEXT = "text"
    RECORDS = "records"
    FILE = "file"
    EXTERNAL_OBJECT = "external_object"


class ExecutionStatus(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    WAITING_FOR_HUMAN = "waiting_for_human"
    CANCELLED = "cancelled"


class AvailabilityStatus(str, Enum):
    AVAILABLE = "available"
    MISSING = "missing"
    UNREADABLE = "unreadable"


class EvidenceCompleteness(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    INVALID = "invalid"
    UNVERIFIED = "unverified"


class TableMetadata(BaseModel):
    columns: List[str] = Field(default_factory=list)
    observed_rows: int = 0
    missing_fields: List[str] = Field(default_factory=list)
    record_ids: List[str] = Field(default_factory=list)


class ExternalObjectState(BaseModel):
    observed_identity: str = ""
    requested_state: Dict[str, Any] = Field(default_factory=dict)
    last_verified_state: Dict[str, Any] = Field(default_factory=dict)
    mismatched_fields: List[str] = Field(default_factory=list)


class ArtifactRecord(BaseModel):
    artifact_id: str
    version: int
    run_id: str
    producer_step: str
    attempt: int = 1
    plan_generation: int = 0
    alias: str = ""
    display_name: str
    kind: ArtifactKind
    byte_length: int = 0
    sha256: str = ""
    media_type: str = "application/octet-stream"
    encoding: Optional[str] = None
    storage_path: str = ""
    source_refs: List[str] = Field(default_factory=list)
    authority_source: str = "producer_assigned"
    table_meta: Optional[TableMetadata] = None
    external_object: Optional[ExternalObjectState] = None
    execution_status: ExecutionStatus = ExecutionStatus.COMPLETED
    availability: AvailabilityStatus = AvailabilityStatus.AVAILABLE
    evidence_completeness: EvidenceCompleteness = EvidenceCompleteness.UNVERIFIED
    active_deliverable: bool = True
    validated_sha256: Optional[str] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class InputGrant(BaseModel):
    grant_id: str
    consumer_step: str
    consumer_agent: str
    artifact_id: str
    pinned_sha256: str
    delivery_mode: Literal["inline_text", "bounded_records", "staged_readonly_file", "upload_handle"]
    allowed_operations: List[Literal["read_local", "insert_text", "upload_to_origin"]] = Field(
        default_factory=lambda: ["read_local"]
    )
    display_name: str
    media_type: str = "application/octet-stream"
    staged_rel_path: Optional[str] = None
    staged_path: Optional[str] = None
    inline_text: Optional[str] = None
    target_origin: Optional[str] = None
    target_account: Optional[str] = None
    target_destination: Optional[str] = None
    released: bool = False


class EvidenceCandidate(BaseModel):
    candidate_id: str = Field(default_factory=lambda: f"cand_{uuid.uuid4().hex[:8]}")
    step_id: str
    raw_path: str
    source: Literal["page_text", "model_prose", "dir_scan"]
    promoted_artifact_id: Optional[str] = None


class RunManifest(BaseModel):
    run_id: str
    version_counter: int = 0
    artifacts: Dict[str, ArtifactRecord] = Field(default_factory=dict)
    grants: Dict[str, InputGrant] = Field(default_factory=dict)
    evidence_candidates: List[EvidenceCandidate] = Field(default_factory=list)
    active_by_alias: Dict[str, str] = Field(default_factory=dict)


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if os.name == "nt" and path.exists():
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)
    except OSError:
        return True
    return False


def canonical_path_within(base: Path, name: str, *, allow_base: bool = False) -> Path:
    """Resolve `name` under `base`, blocking path traversal, symlinks, and Windows junctions."""
    raw = str(name or "").strip()
    if not raw:
        raise ValueError("Path cannot be empty.")
    candidate_raw = Path(raw)
    if candidate_raw.is_absolute():
        raise ValueError("Absolute paths are not allowed inside isolated storage.")

    base_real = Path(os.path.realpath(str(base)))
    combined = base / candidate_raw
    probe = base
    for part in candidate_raw.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError("Path cannot traverse parent directories.")
        probe = probe / part
        if probe.exists() and _is_reparse_or_symlink(probe):
            raise ValueError("Symlinks and junctions are not allowed inside run storage.")

    resolved = Path(os.path.realpath(str(combined)))
    if not allow_base and resolved == base_real:
        raise ValueError("Target must be inside the directory, not the directory itself.")
    try:
        if os.path.commonpath([str(base_real), str(resolved)]) != str(base_real):
            raise ValueError("Path escapes the allowed workspace directory.")
    except ValueError as exc:
        raise ValueError("Path escapes the allowed workspace directory.") from exc
    return resolved


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _atomic_copy_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with source.open("rb") as src_stream, tmp.open("wb") as dst_stream:
            shutil.copyfileobj(src_stream, dst_stream, 65536)
            dst_stream.flush()
            os.fsync(dst_stream.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _safe_filename(name: str, fallback: str = "artifact.bin") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", Path(str(name or fallback)).name).strip(" .")
    return cleaned or fallback


def _guess_media_type(name: str, kind: ArtifactKind) -> tuple[str, Optional[str]]:
    ext = Path(name).suffix.lower()
    if ext == ".csv":
        return "text/csv", "utf-8"
    if ext == ".json":
        return "application/json", "utf-8"
    if ext in {".md", ".markdown"}:
        return "text/markdown", "utf-8"
    if ext in {".txt", ".log"}:
        return "text/plain", "utf-8"
    if kind == ArtifactKind.TEXT:
        return "text/plain", "utf-8"
    if kind == ArtifactKind.RECORDS:
        return "application/json", "utf-8"
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream", None


def _extract_md_tables(text: str) -> List[tuple[List[str], List[Dict[str, str]]]]:
    lines = text.splitlines()
    tables: List[tuple[List[str], List[Dict[str, str]]]] = []
    i = 0
    while i + 2 < len(lines):
        head = lines[i].strip()
        sep = lines[i + 1].strip()
        if "|" not in head or not _MD_SEP_RE.match(sep):
            i += 1
            continue
        headers = [c.strip() for c in head.strip("|").split("|")]
        rows: List[Dict[str, str]] = []
        i += 2
        while i < len(lines) and "|" in lines[i] and lines[i].strip():
            vals = [c.strip() for c in lines[i].strip().strip("|").split("|")]
            if len(vals) != len(headers):
                break
            rows.append(dict(zip(headers, vals)))
            i += 1
        if headers and rows:
            tables.append((headers, rows))
    return tables


def _parse_records_from_bytes(
    data: bytes, filename: str
) -> Optional[tuple[List[str], List[Dict[str, str]], bool]]:
    """Return (columns, rows, valid_structure) or None if not tabular."""
    ext = Path(filename).suffix.lower()
    if ext not in {".csv", ".json", ".md", ".markdown", ".txt"}:
        return None
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None

    if ext == ".csv":
        try:
            raw_rows = list(csv.reader(io.StringIO(text)))
        except csv.Error:
            return [], [], False
        if not raw_rows:
            return [], [], False
        cols = [str(c).strip() for c in raw_rows[0]]
        if not cols or any(len(r) != len(cols) for r in raw_rows[1:]):
            return cols, [], False
        records = [dict(zip(cols, [str(v).strip() for v in r])) for r in raw_rows[1:]]
        return cols, records, True

    if ext == ".json":
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return [], [], False
        if isinstance(payload, dict) and isinstance(payload.get("tables"), list) and payload["tables"]:
            first = payload["tables"][0]
            cols = [str(c).strip() for c in (first.get("columns") or first.get("headers") or [])]
            raw = first.get("rows") or first.get("data") or []
            if cols and isinstance(raw, list):
                rows = [
                    {c: str(r.get(c, "")).strip() for c in cols}
                    if isinstance(r, dict)
                    else dict(zip(cols, [str(v).strip() for v in r]))
                    for r in raw
                    if isinstance(r, dict) or (isinstance(r, list) and len(r) == len(cols))
                ]
                return cols, rows, len(rows) == len(raw)
        if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
            payload = payload["rows"]
        if isinstance(payload, list) and payload and all(isinstance(r, dict) for r in payload):
            cols = [str(k).strip() for k in payload[0].keys()]
            rows = [{c: str(r.get(c, "")).strip() for c in cols} for r in payload]
            return cols, rows, True
        return None

    md_tables = _extract_md_tables(text)
    if md_tables:
        cols, rows = md_tables[0]
        return cols, rows, True
    return None


def _compute_table_meta(
    columns: List[str],
    rows: List[Dict[str, str]],
    required_fields: Optional[Iterable[str]] = None,
) -> TableMetadata:
    missing: List[str] = []
    col_set = {c.casefold(): c for c in columns}
    for req in required_fields or ():
        if req.casefold() not in col_set:
            missing.append(req)
    for col in columns:
        if rows and any(not str(row.get(col, "")).strip() for row in rows):
            if col not in missing:
                missing.append(col)
    id_col = columns[0] if columns else None
    record_ids = [str(r.get(id_col, "")).strip() for r in rows if id_col and str(r.get(id_col, "")).strip()]
    return TableMetadata(
        columns=list(columns),
        observed_rows=len(rows),
        missing_fields=missing,
        record_ids=record_ids,
    )


def _normalize_origin(url: Optional[str]) -> str:
    if not url:
        return ""
    parsed = urlparse(str(url).strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


class RunStorage:
    """Run-scoped immutable parcel store, manifest, and grant coordinator."""

    def __init__(self, run_dir: str | Path, run_id: Optional[str] = None) -> None:
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.store_dir = self.run_dir / "store"
        self.workers_dir = self.run_dir / "workers"
        self.manifest_path = self.run_dir / "manifest.json"
        self._lock = threading.Lock()
        self.run_id = run_id or self.run_dir.name
        self._manifest = self._load_or_init_manifest()

    def _load_or_init_manifest(self) -> RunManifest:
        if self.manifest_path.is_file():
            try:
                data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                return RunManifest.model_validate(data)
            except Exception:
                pass
        manifest = RunManifest(run_id=self.run_id)
        self._save_manifest(manifest)
        return manifest

    def _save_manifest(self, manifest: Optional[RunManifest] = None) -> None:
        target = manifest or self._manifest
        payload = target.model_dump_json(indent=2).encode("utf-8")
        _atomic_write_bytes(self.manifest_path, payload)

    @property
    def manifest(self) -> RunManifest:
        return self._manifest

    def prepare_attempt_dir(self, agent_type: str, step_id: str, attempt: int) -> Path:
        safe_agent = re.sub(r"[^a-z0-9_-]+", "_", agent_type.lower()).strip("_") or "worker"
        safe_step = re.sub(r"[^a-zA-Z0-9_-]+", "_", step_id).strip("_") or "step"
        attempt_dir = self.workers_dir / safe_agent / f"{safe_step}_attempt_{max(1, int(attempt))}"
        for sub in ("inputs", "scratch", "outputs", "downloads"):
            (attempt_dir / sub).mkdir(parents=True, exist_ok=True)
        return attempt_dir

    def _allocate_artifact_id(self, producer_step: str, attempt: int) -> tuple[str, int]:
        self._manifest.version_counter += 1
        version = self._manifest.version_counter
        safe_step = re.sub(r"[^a-zA-Z0-9_-]+", "_", producer_step).strip("_") or "step"
        return f"art_{safe_step}_a{attempt}_v{version}", version

    def publish_file(
        self,
        source_path: str | Path,
        *,
        producer_step: str,
        attempt: int = 1,
        plan_generation: int = 0,
        alias: str = "",
        display_name: Optional[str] = None,
        source_refs: Optional[List[str]] = None,
        authority_source: str = "producer_assigned",
        execution_status: ExecutionStatus = ExecutionStatus.COMPLETED,
        is_active_attempt: bool = True,
        required_fields: Optional[Iterable[str]] = None,
    ) -> ArtifactRecord:
        src = Path(source_path)
        name = _safe_filename(display_name or src.name or "file.bin")
        with self._lock:
            artifact_id, version = self._allocate_artifact_id(producer_step, attempt)
            if not src.is_file():
                record = ArtifactRecord(
                    artifact_id=artifact_id,
                    version=version,
                    run_id=self._manifest.run_id,
                    producer_step=producer_step,
                    attempt=attempt,
                    plan_generation=plan_generation,
                    alias=alias or f"{producer_step}:{name}",
                    display_name=name,
                    kind=ArtifactKind.FILE,
                    source_refs=list(source_refs or []),
                    authority_source=authority_source,
                    execution_status=execution_status,
                    availability=AvailabilityStatus.MISSING,
                    evidence_completeness=EvidenceCompleteness.INVALID,
                    active_deliverable=False,
                )
                self._manifest.artifacts[artifact_id] = record
                self._save_manifest()
                return record

            raw_bytes = src.read_bytes()
            digest = sha256_bytes(raw_bytes)
            dest = self.store_dir / artifact_id / name
            _atomic_copy_file(src, dest)
            parsed = _parse_records_from_bytes(raw_bytes, name)
            kind = ArtifactKind.RECORDS if parsed is not None else ArtifactKind.FILE
            media_type, encoding = _guess_media_type(name, kind)

            table_meta: Optional[TableMetadata] = None
            completeness = EvidenceCompleteness.COMPLETE if len(raw_bytes) > 0 else EvidenceCompleteness.INVALID
            if parsed is not None:
                cols, rows, valid_struct = parsed
                table_meta = _compute_table_meta(cols, rows, required_fields=required_fields)
                if not valid_struct or not cols:
                    completeness = EvidenceCompleteness.INVALID
                elif table_meta.missing_fields or table_meta.observed_rows == 0:
                    completeness = EvidenceCompleteness.PARTIAL
                else:
                    completeness = EvidenceCompleteness.COMPLETE
            elif execution_status != ExecutionStatus.COMPLETED and len(raw_bytes) > 0:
                completeness = EvidenceCompleteness.PARTIAL

            can_deliver = (
                is_active_attempt
                and execution_status == ExecutionStatus.COMPLETED
                and completeness != EvidenceCompleteness.INVALID
            )
            record = ArtifactRecord(
                artifact_id=artifact_id,
                version=version,
                run_id=self._manifest.run_id,
                producer_step=producer_step,
                attempt=attempt,
                plan_generation=plan_generation,
                alias=alias or f"{producer_step}:{name}",
                display_name=name,
                kind=kind,
                byte_length=len(raw_bytes),
                sha256=digest,
                media_type=media_type,
                encoding=encoding,
                storage_path=str(dest),
                source_refs=list(source_refs or []),
                authority_source=authority_source,
                table_meta=table_meta,
                execution_status=execution_status,
                availability=AvailabilityStatus.AVAILABLE,
                evidence_completeness=completeness,
                active_deliverable=can_deliver,
                validated_sha256=digest if completeness == EvidenceCompleteness.COMPLETE else None,
            )
            self._manifest.artifacts[artifact_id] = record
            if can_deliver and record.alias:
                self._manifest.active_by_alias[record.alias] = artifact_id
            self._save_manifest()
            return record

    def publish_text(
        self,
        text: str,
        *,
        producer_step: str,
        attempt: int = 1,
        plan_generation: int = 0,
        alias: str = "",
        display_name: str = "text.txt",
        source_refs: Optional[List[str]] = None,
        execution_status: ExecutionStatus = ExecutionStatus.COMPLETED,
        is_active_attempt: bool = True,
    ) -> ArtifactRecord:
        name = _safe_filename(display_name, "text.txt")
        data = (text or "").encode("utf-8")
        digest = sha256_bytes(data)
        with self._lock:
            artifact_id, version = self._allocate_artifact_id(producer_step, attempt)
            dest = self.store_dir / artifact_id / name
            _atomic_write_bytes(dest, data)
            completeness = EvidenceCompleteness.COMPLETE if data else EvidenceCompleteness.INVALID
            can_deliver = is_active_attempt and execution_status == ExecutionStatus.COMPLETED and bool(data)
            record = ArtifactRecord(
                artifact_id=artifact_id,
                version=version,
                run_id=self._manifest.run_id,
                producer_step=producer_step,
                attempt=attempt,
                plan_generation=plan_generation,
                alias=alias or f"{producer_step}:{name}",
                display_name=name,
                kind=ArtifactKind.TEXT,
                byte_length=len(data),
                sha256=digest,
                media_type="text/plain",
                encoding="utf-8",
                storage_path=str(dest),
                source_refs=list(source_refs or []),
                execution_status=execution_status,
                availability=AvailabilityStatus.AVAILABLE,
                evidence_completeness=completeness,
                active_deliverable=can_deliver,
                validated_sha256=digest if completeness == EvidenceCompleteness.COMPLETE else None,
            )
            self._manifest.artifacts[artifact_id] = record
            if can_deliver and record.alias:
                self._manifest.active_by_alias[record.alias] = artifact_id
            self._save_manifest()
            return record

    def publish_records(
        self,
        columns: List[str],
        rows: List[Dict[str, Any]],
        *,
        producer_step: str,
        attempt: int = 1,
        plan_generation: int = 0,
        alias: str = "",
        display_name: str = "records.json",
        source_refs: Optional[List[str]] = None,
        authority_source: str = "producer_assigned",
        execution_status: ExecutionStatus = ExecutionStatus.COMPLETED,
        is_active_attempt: bool = True,
        required_fields: Optional[Iterable[str]] = None,
    ) -> ArtifactRecord:
        name = _safe_filename(display_name, "records.json")
        clean_cols = [str(c).strip() for c in columns]
        clean_rows = [{c: str(r.get(c, "") if isinstance(r, dict) else "").strip() for c in clean_cols} for r in rows]
        payload = {"columns": clean_cols, "rows": clean_rows}
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        digest = sha256_bytes(data)
        table_meta = _compute_table_meta(clean_cols, clean_rows, required_fields=required_fields)
        if not clean_cols:
            completeness = EvidenceCompleteness.INVALID
        elif table_meta.missing_fields or table_meta.observed_rows == 0:
            completeness = EvidenceCompleteness.PARTIAL
        else:
            completeness = EvidenceCompleteness.COMPLETE

        with self._lock:
            artifact_id, version = self._allocate_artifact_id(producer_step, attempt)
            dest = self.store_dir / artifact_id / name
            _atomic_write_bytes(dest, data)
            can_deliver = (
                is_active_attempt
                and execution_status == ExecutionStatus.COMPLETED
                and completeness != EvidenceCompleteness.INVALID
            )
            record = ArtifactRecord(
                artifact_id=artifact_id,
                version=version,
                run_id=self._manifest.run_id,
                producer_step=producer_step,
                attempt=attempt,
                plan_generation=plan_generation,
                alias=alias or f"{producer_step}:{name}",
                display_name=name,
                kind=ArtifactKind.RECORDS,
                byte_length=len(data),
                sha256=digest,
                media_type="application/json",
                encoding="utf-8",
                storage_path=str(dest),
                source_refs=list(source_refs or []),
                authority_source=authority_source,
                table_meta=table_meta,
                execution_status=execution_status,
                availability=AvailabilityStatus.AVAILABLE,
                evidence_completeness=completeness,
                active_deliverable=can_deliver,
                validated_sha256=digest if completeness == EvidenceCompleteness.COMPLETE else None,
            )
            self._manifest.artifacts[artifact_id] = record
            if can_deliver and record.alias:
                self._manifest.active_by_alias[record.alias] = artifact_id
            self._save_manifest()
            return record

    def publish_external_object(
        self,
        *,
        producer_step: str,
        observed_identity: str,
        requested_state: Dict[str, Any],
        last_verified_state: Dict[str, Any],
        attempt: int = 1,
        plan_generation: int = 0,
        alias: str = "",
        source_refs: Optional[List[str]] = None,
        execution_status: ExecutionStatus = ExecutionStatus.COMPLETED,
        is_active_attempt: bool = True,
    ) -> ArtifactRecord:
        mismatches = [
            key
            for key, expected in requested_state.items()
            if str(last_verified_state.get(key, "")).strip() != str(expected).strip()
        ]
        ext = ExternalObjectState(
            observed_identity=observed_identity,
            requested_state=dict(requested_state),
            last_verified_state=dict(last_verified_state),
            mismatched_fields=mismatches,
        )
        data = json.dumps(ext.model_dump(mode="json"), ensure_ascii=False, indent=2).encode("utf-8")
        digest = sha256_bytes(data)
        completeness = (
            EvidenceCompleteness.COMPLETE
            if observed_identity and not mismatches
            else EvidenceCompleteness.PARTIAL
            if observed_identity
            else EvidenceCompleteness.INVALID
        )
        with self._lock:
            artifact_id, version = self._allocate_artifact_id(producer_step, attempt)
            dest = self.store_dir / artifact_id / "external_object.json"
            _atomic_write_bytes(dest, data)
            can_deliver = (
                is_active_attempt
                and execution_status == ExecutionStatus.COMPLETED
                and completeness == EvidenceCompleteness.COMPLETE
            )
            record = ArtifactRecord(
                artifact_id=artifact_id,
                version=version,
                run_id=self._manifest.run_id,
                producer_step=producer_step,
                attempt=attempt,
                plan_generation=plan_generation,
                alias=alias or f"{producer_step}:external_object",
                display_name="external_object.json",
                kind=ArtifactKind.EXTERNAL_OBJECT,
                byte_length=len(data),
                sha256=digest,
                media_type="application/json",
                encoding="utf-8",
                storage_path=str(dest),
                source_refs=list(source_refs or []),
                external_object=ext,
                execution_status=execution_status,
                availability=AvailabilityStatus.AVAILABLE,
                evidence_completeness=completeness,
                active_deliverable=can_deliver,
                validated_sha256=digest if completeness == EvidenceCompleteness.COMPLETE else None,
            )
            self._manifest.artifacts[artifact_id] = record
            if can_deliver and record.alias:
                self._manifest.active_by_alias[record.alias] = artifact_id
            self._save_manifest()
            return record

    def get_artifact(self, artifact_id: str) -> Optional[ArtifactRecord]:
        return self._manifest.artifacts.get(artifact_id)

    def resolve_active_artifact(self, alias: str) -> Optional[ArtifactRecord]:
        art_id = self._manifest.active_by_alias.get(alias)
        return self._manifest.artifacts.get(art_id) if art_id else None

    def is_validation_current(self, artifact_id: str) -> bool:
        rec = self._manifest.artifacts.get(artifact_id)
        if not rec or not rec.storage_path:
            return False
        path = Path(rec.storage_path)
        if not path.is_file():
            return False
        current_sha = sha256_file(path)
        return current_sha == rec.sha256 and rec.validated_sha256 == current_sha

    def read_text_value(self, artifact_id: str) -> str:
        rec = self._manifest.artifacts.get(artifact_id)
        if not rec or not rec.storage_path:
            raise ValueError(f"Unknown artifact_id: {artifact_id}")
        path = Path(rec.storage_path)
        if not path.is_file():
            raise ValueError(f"Artifact file missing for {artifact_id}")
        if sha256_file(path) != rec.sha256:
            raise ValueError(f"Artifact hash mismatch for {artifact_id}")
        return path.read_text(encoding=rec.encoding or "utf-8")

    def read_records(self, artifact_id: str) -> tuple[List[str], List[Dict[str, str]]]:
        rec = self._manifest.artifacts.get(artifact_id)
        if not rec or not rec.storage_path:
            raise ValueError(f"Unknown artifact_id: {artifact_id}")
        path = Path(rec.storage_path)
        if not path.is_file():
            raise ValueError(f"Artifact file missing for {artifact_id}")
        data = path.read_bytes()
        if sha256_bytes(data) != rec.sha256:
            raise ValueError(f"Artifact hash mismatch for {artifact_id}")
        parsed = _parse_records_from_bytes(data, rec.display_name)
        if parsed is None:
            raise ValueError(f"Artifact {artifact_id} is not tabular records.")
        cols, rows, _ = parsed
        return cols, rows

    def bounded_records_view(
        self,
        artifact_id: str,
        *,
        max_rows: int = 20,
        fields: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        rec = self._manifest.artifacts.get(artifact_id)
        if not rec:
            raise ValueError(f"Unknown artifact_id: {artifact_id}")
        cols, rows = self.read_records(artifact_id)
        selected_cols = [c for c in cols if not fields or c in fields]
        total = len(rows)
        limit = max(1, max_rows)
        sliced = [
            {c: row.get(c, "") for c in selected_cols}
            for row in rows[:limit]
        ]
        truncated = total > limit or len(selected_cols) < len(cols)
        return {
            "artifact_id": artifact_id,
            "sha256": rec.sha256,
            "columns": selected_cols,
            "rows": sliced,
            "returned_rows": len(sliced),
            "total_rows": total,
            "truncated": truncated,
            "export_allowed": not truncated,
        }

    def merge_partial_records(
        self,
        artifact_ids: List[str],
        *,
        key_column: str,
        producer_step: str,
        attempt: int = 1,
        plan_generation: int = 0,
        alias: str = "",
    ) -> ArtifactRecord:
        """Combine compatible partial record sets by key identity without inventing values."""
        merged_cols: List[str] = []
        by_key: Dict[str, Dict[str, str]] = {}
        key_order: List[str] = []
        for art_id in artifact_ids:
            cols, rows = self.read_records(art_id)
            for col in cols:
                if col not in merged_cols:
                    merged_cols.append(col)
            if key_column not in cols:
                raise ValueError(f"Artifact {art_id} lacks merge key {key_column!r}")
            for row in rows:
                key = str(row.get(key_column, "")).strip()
                if not key:
                    continue
                if key not in by_key:
                    by_key[key] = {}
                    key_order.append(key)
                target_row = by_key[key]
                for col, val in row.items():
                    if str(val).strip() and not str(target_row.get(col, "")).strip():
                        target_row[col] = str(val).strip()
        rows_out = [
            {col: by_key[key].get(col, "") for col in merged_cols}
            for key in key_order
        ]
        return self.publish_records(
            merged_cols,
            rows_out,
            producer_step=producer_step,
            attempt=attempt,
            plan_generation=plan_generation,
            alias=alias or f"{producer_step}:merged",
            display_name="merged_records.json",
            source_refs=list(artifact_ids),
            authority_source="merged_replan",
        )

    def record_candidate(
        self,
        step_id: str,
        raw_path: str,
        source: Literal["page_text", "model_prose", "dir_scan"],
    ) -> EvidenceCandidate:
        with self._lock:
            for existing in self._manifest.evidence_candidates:
                if existing.step_id == step_id and existing.raw_path == raw_path and existing.source == source:
                    return existing
            cand = EvidenceCandidate(step_id=step_id, raw_path=raw_path, source=source)
            self._manifest.evidence_candidates.append(cand)
            self._save_manifest()
            return cand

    def authorize_user_source(self, raw_path: str, *, step_id: str = "user") -> Optional[ArtifactRecord]:
        path = Path(raw_path)
        if not path.is_file():
            return None
        return self.publish_file(
            path,
            producer_step=step_id,
            attempt=1,
            alias=f"{step_id}:{path.name}",
            authority_source="user_named",
            source_refs=[str(path)],
        )

    def issue_grant(
        self,
        *,
        consumer_step: str,
        consumer_agent: str,
        artifact_id: str,
        delivery_mode: Literal["inline_text", "bounded_records", "staged_readonly_file", "upload_handle"],
        allowed_operations: Optional[List[Literal["read_local", "insert_text", "upload_to_origin"]]] = None,
        target_origin: Optional[str] = None,
        target_account: Optional[str] = None,
        target_destination: Optional[str] = None,
    ) -> InputGrant:
        rec = self._manifest.artifacts.get(artifact_id)
        if rec is None:
            raise ValueError(f"Cannot grant unknown artifact: {artifact_id}")
        if rec.availability != AvailabilityStatus.AVAILABLE:
            raise ValueError(f"Cannot grant unavailable artifact: {artifact_id}")

        ops = list(allowed_operations or ["read_local"])
        if "upload_to_origin" in ops and not _normalize_origin(target_origin):
            raise ValueError("Upload authorization requires an explicit target_origin URL.")

        inline_text: Optional[str] = None
        staged_rel: Optional[str] = None
        if delivery_mode == "inline_text":
            if rec.byte_length > MAX_INLINE_TEXT_BYTES:
                raise ValueError(f"Artifact {artifact_id} exceeds inline text limit ({MAX_INLINE_TEXT_BYTES} bytes).")
            inline_text = self.read_text_value(artifact_id)
            if "insert_text" not in ops:
                ops.append("insert_text")
        elif delivery_mode in {"staged_readonly_file", "upload_handle"}:
            safe_step = re.sub(r"[^a-zA-Z0-9_-]+", "_", rec.producer_step).strip("_") or "step"
            staged_rel = f"inputs/{safe_step}_v{rec.version}_{rec.display_name}"

        grant = InputGrant(
            grant_id=f"grant_{uuid.uuid4().hex[:10]}",
            consumer_step=consumer_step,
            consumer_agent=consumer_agent,
            artifact_id=artifact_id,
            pinned_sha256=rec.sha256,
            delivery_mode=delivery_mode,
            allowed_operations=ops,
            display_name=rec.display_name,
            media_type=rec.media_type,
            staged_rel_path=staged_rel,
            inline_text=inline_text,
            target_origin=_normalize_origin(target_origin) or None,
            target_account=target_account,
            target_destination=target_destination,
        )
        with self._lock:
            self._manifest.grants[grant.grant_id] = grant
            self._save_manifest()
        return grant

    def materialize_grants(self, consumer_step: str, attempt_dir: str | Path) -> List[InputGrant]:
        root = Path(attempt_dir)
        inputs_dir = root / "inputs"
        inputs_dir.mkdir(parents=True, exist_ok=True)
        materialized: List[InputGrant] = []
        with self._lock:
            for grant in self._manifest.grants.values():
                if grant.consumer_step != consumer_step or grant.released:
                    continue
                if grant.staged_rel_path:
                    rec = self._manifest.artifacts.get(grant.artifact_id)
                    if not rec or not rec.storage_path:
                        raise ValueError(f"Missing stored artifact for grant {grant.grant_id}")
                    src = Path(rec.storage_path)
                    if not src.is_file() or sha256_file(src) != grant.pinned_sha256:
                        raise ValueError(f"Artifact integrity check failed for grant {grant.grant_id}")
                    target = canonical_path_within(root, grant.staged_rel_path)
                    _atomic_copy_file(src, target)
                    grant.staged_path = str(target)
                materialized.append(grant)
            self._save_manifest()
        return materialized

    def authorize_upload(
        self,
        grant_id: str,
        current_url: str,
        *,
        current_account: Optional[str] = None,
    ) -> InputGrant:
        grant = self._manifest.grants.get(grant_id)
        if not grant or grant.released:
            raise ValueError(f"Upload grant not active: {grant_id}")
        if "upload_to_origin" not in grant.allowed_operations:
            raise ValueError(f"Grant {grant_id} authorizes local read only, not website upload.")
        expected_origin = _normalize_origin(grant.target_origin)
        actual_origin = _normalize_origin(current_url)
        if not expected_origin or actual_origin != expected_origin:
            raise ValueError(
                f"Upload origin mismatch: authorized {expected_origin or 'none'}, current page is {actual_origin or 'unknown'}."
            )
        if grant.target_account and current_account and grant.target_account.strip() != current_account.strip():
            raise ValueError(
                f"Upload account mismatch: authorized {grant.target_account}, current is {current_account}."
            )
        if grant.staged_path:
            staged = Path(grant.staged_path)
            if not staged.is_file() or sha256_file(staged) != grant.pinned_sha256:
                raise ValueError(f"Staged upload bytes no longer match pinned hash for {grant_id}.")
        return grant

    def release_grants(self, consumer_step: str) -> None:
        with self._lock:
            changed = False
            for grant in self._manifest.grants.values():
                if grant.consumer_step == consumer_step and not grant.released:
                    if grant.staged_path:
                        p = Path(grant.staged_path)
                        if p.is_file():
                            p.unlink(missing_ok=True)
                    grant.released = True
                    changed = True
            if changed:
                self._save_manifest()

    def export_verified_artifact(
        self,
        artifact_id: str,
        destination_path: str | Path,
        *,
        overwrite: bool = True,
    ) -> Dict[str, Any]:
        """Deterministic zero-LLM copy from immutable run storage to a destination path."""
        rec = self._manifest.artifacts.get(artifact_id)
        if not rec or not rec.storage_path:
            raise ValueError(f"Unknown artifact_id: {artifact_id}")
        if rec.availability != AvailabilityStatus.AVAILABLE:
            raise ValueError(f"Artifact {artifact_id} is unavailable.")
        if rec.evidence_completeness == EvidenceCompleteness.INVALID:
            raise ValueError(f"Refusing to export invalid artifact {artifact_id}.")
        src = Path(rec.storage_path)
        if not src.is_file() or sha256_file(src) != rec.sha256:
            raise ValueError(f"Source artifact integrity check failed for {artifact_id}.")

        dst = Path(destination_path)
        if dst.exists() and not overwrite:
            raise ValueError(f"Destination already exists: {dst}")
        _atomic_copy_file(src, dst)
        copied_sha = sha256_file(dst)
        if copied_sha != rec.sha256:
            raise ValueError(f"Copied destination hash mismatch for {dst}")
        return {
            "artifact_id": artifact_id,
            "destination": str(dst),
            "bytes": dst.stat().st_size,
            "sha256": copied_sha,
        }
