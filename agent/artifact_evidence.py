"""Path and artifact registration backed by immutable RunStorage parcels."""
from __future__ import annotations

import csv
import json
import re
import shutil
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Any, Dict, Iterable

from .run_storage import (
    AvailabilityStatus,
    EvidenceCompleteness,
    ExecutionStatus,
    RunStorage,
    sha256_file,
)

_MOJIBAKE_MARKERS = ("â‚¹", "â€“", "â€”", "â€˜", "â€™", "â€œ", "â€", "Ã©", "Ã¨", "Ã¼", "\ufffd")
_EXCEL_ERROR_TOKENS = {"#REF!", "#NAME?", "#VALUE!", "#DIV/0!", "#N/A", "#NUM!", "#NULL!"}
_FILE_INSPECTION_CACHE: Dict[str, Dict[str, Any]] = {}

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
        digest = str(result.get("sha256") or "")
        cached = _FILE_INSPECTION_CACHE.get(digest)
        if cached and cached.get("suffix") == path.suffix.lower():
            result.update({k: v for k, v in cached.items() if k != "suffix"})
            return result
        if path.suffix.lower() in {".txt", ".md", ".csv", ".json", ".log"}:
            result["encoding"] = "utf-8"
            with path.open("r", encoding="utf-8-sig") as stream:
                result["content_preview"] = stream.read(preview_chars)
            result["valid_format"] = bool(result["content_preview"].strip())
            if any(marker in result["content_preview"] for marker in _MOJIBAKE_MARKERS):
                result["mojibake_detected"] = True
                result["encoding_warning"] = "mojibake encoding artifacts detected"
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
        elif path.suffix.lower() == ".pdf":
            _inspect_pdf(path, result, preview_chars=preview_chars)
        elif path.suffix.lower() == ".xlsx":
            _inspect_xlsx(path, result)
        if digest:
            snapshot = {k: v for k, v in result.items() if k not in {"path", "exists", "bytes", "byte_length", "identity", "sha256", "availability"}}
            snapshot["suffix"] = path.suffix.lower()
            _FILE_INSPECTION_CACHE[digest] = snapshot
            if len(_FILE_INSPECTION_CACHE) > 128:
                _FILE_INSPECTION_CACHE.pop(next(iter(_FILE_INSPECTION_CACHE)), None)
        return result
    except (OSError, UnicodeError) as exc:
        result["valid_format"] = False
        result["availability"] = AvailabilityStatus.UNREADABLE.value
        result["error"] = str(exc)
        return result


_PDF_BT_BLOCK_RE = re.compile(rb"BT\b(.*?)\bET", re.DOTALL)
_PDF_STRING_TOKEN_RE = re.compile(rb"\((?:\\.|[^\\()])*\)")


def _decode_pdf_literal_token(token: bytes) -> str:
    body = token[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == 92 and i + 1 < len(body):  # backslash
            nxt = body[i + 1]
            escape_map = {110: 10, 114: 13, 116: 9, 98: 8, 102: 12, 40: 40, 41: 41, 92: 92}
            if nxt in escape_map:
                out.append(escape_map[nxt])
                i += 2
                continue
            if 48 <= nxt <= 55:
                oct_digits = body[i + 1 : i + 4]
                m = re.match(rb"[0-7]{1,3}", oct_digits)
                if m:
                    out.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                    continue
        out.append(ch)
        i += 1
    return out.decode("latin-1", errors="replace")


def _fallback_extract_pdf_text(path: Path) -> str:
    """Minimal stdlib PDF text extractor for uncompressed/FlateDecode literal text streams."""
    raw = path.read_bytes()
    if not raw.startswith(b"%PDF-"):
        return ""
    chunks: list[str] = []
    stream_segments = [raw]
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
        payload = m.group(1)
        try:
            stream_segments.append(zlib.decompress(payload))
        except Exception:
            pass
    for seg in stream_segments:
        for blk in _PDF_BT_BLOCK_RE.findall(seg):
            tokens = [_decode_pdf_literal_token(t) for t in _PDF_STRING_TOKEN_RE.findall(blk)]
            joined = "".join(tokens).strip()
            if joined:
                chunks.append(joined)
    return "\n".join(chunks).strip()


def extract_pdf_text(path: Path, *, max_chars: int = 0) -> str:
    """Extract UTF-8 text from a local PDF using pypdf, PyMuPDF, pdftotext, or stdlib fallback."""
    resolved = Path(path)
    if not resolved.is_file():
        return ""

    text = ""
    try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(str(resolved))
        text = "\n".join((page.extract_text() or "") for page in reader.pages).strip()
    except ImportError:
        pass
    except Exception:
        text = ""

    if not text:
        try:
            import fitz  # type: ignore

            with fitz.open(str(resolved)) as doc:
                text = "\n".join(doc[i].get_text() for i in range(doc.page_count)).strip()
        except ImportError:
            pass
        except Exception:
            text = ""

    if not text:
        pdftotext_bin = shutil.which("pdftotext")
        if pdftotext_bin:
            try:
                proc = subprocess.run(
                    [pdftotext_bin, "-layout", "-enc", "UTF-8", str(resolved), "-"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    text = proc.stdout.strip()
            except Exception:
                pass

    if not text:
        try:
            text = _fallback_extract_pdf_text(resolved)
        except Exception:
            text = ""

    if max_chars > 0:
        return text[:max_chars]
    return text


def _inspect_pdf(path: Path, result: Dict[str, Any], *, preview_chars: int = 2500) -> None:
    try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(str(path))
        pages = len(reader.pages)
        preview = "\n".join((reader.pages[i].extract_text() or "") for i in range(min(pages, 3))).strip()
        result["page_count"] = pages
        result["content_preview"] = preview[:preview_chars]
        result["valid_format"] = pages > 0
        if any(m in result["content_preview"] for m in _MOJIBAKE_MARKERS):
            result["mojibake_detected"] = True
        return
    except ImportError:
        pass
    except Exception as exc:
        result["valid_format"] = False
        result["error"] = f"Invalid PDF: {exc}"
        return

    try:
        import fitz  # type: ignore

        with fitz.open(str(path)) as doc:
            pages = doc.page_count
            preview = "\n".join(doc[i].get_text() for i in range(min(pages, 3))).strip()
        result["page_count"] = pages
        result["content_preview"] = preview[:preview_chars]
        result["valid_format"] = pages > 0
        if any(m in result["content_preview"] for m in _MOJIBAKE_MARKERS):
            result["mojibake_detected"] = True
        return
    except ImportError:
        preview = extract_pdf_text(path, max_chars=preview_chars)
        if preview:
            result["content_preview"] = preview
            if any(m in preview for m in _MOJIBAKE_MARKERS):
                result["mojibake_detected"] = True
        result["valid_format"] = True
    except Exception as exc:
        result["valid_format"] = False
        result["error"] = f"Invalid PDF: {exc}"


def _inspect_xlsx(path: Path, result: Dict[str, Any]) -> None:
    try:
        import openpyxl  # type: ignore
    except ImportError:
        result["valid_format"] = True
        return
    try:
        wb_f = openpyxl.load_workbook(path, data_only=False)
        wb_v = openpyxl.load_workbook(path, data_only=True)
        sheets = list(wb_f.sheetnames)
        total_rows = 0
        formula_count = 0
        formula_errors: list[str] = []
        mojibake = False
        for sname in sheets:
            ws_f = wb_f[sname]
            ws_v = wb_v[sname]
            total_rows += max(0, int(ws_f.max_row or 0))
            for r_idx, row in enumerate(ws_f.iter_rows(values_only=True), start=1):
                for c_idx, val in enumerate(row, start=1):
                    if isinstance(val, str):
                        if val.startswith("="):
                            formula_count += 1
                            cached = ws_v.cell(row=r_idx, column=c_idx).value
                            if isinstance(cached, str) and cached.strip() in _EXCEL_ERROR_TOKENS:
                                formula_errors.append(f"{sname}!R{r_idx}C{c_idx}:{cached.strip()}")
                        if any(m in val for m in _MOJIBAKE_MARKERS):
                            mojibake = True
        wb_f.close()
        wb_v.close()
        result["sheet_names"] = sheets
        result["row_count"] = max(0, total_rows - len(sheets))
        result["formula_count"] = formula_count
        if mojibake:
            result["mojibake_detected"] = True
        if formula_errors:
            result["formula_errors"] = formula_errors[:10]
            result["valid_format"] = False
            result["error"] = f"Spreadsheet formula errors: {', '.join(formula_errors[:5])}"
        else:
            result["valid_format"] = len(sheets) > 0 and total_rows > 0

        soffice = shutil.which("soffice")
        if formula_count > 0 and soffice and not formula_errors:
            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_copy = Path(tmp_dir) / path.name
                shutil.copy2(path, tmp_copy)
                conv = subprocess.run(
                    [soffice, "--headless", "--convert-to", "xlsx", "--outdir", tmp_dir, str(tmp_copy)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                recalc_path = Path(tmp_dir) / path.name
                if conv.returncode == 0 and recalc_path.is_file():
                    wb_recalc = openpyxl.load_workbook(recalc_path, data_only=True)
                    for sname in wb_recalc.sheetnames:
                        for row in wb_recalc[sname].iter_rows(values_only=True):
                            for val in row:
                                if isinstance(val, str) and val.strip() in _EXCEL_ERROR_TOKENS:
                                    formula_errors.append(val.strip())
                    wb_recalc.close()
                    if formula_errors:
                        result["formula_errors"] = formula_errors[:10]
                        result["valid_format"] = False
                        result["error"] = f"Recalculated spreadsheet errors: {', '.join(formula_errors[:5])}"
    except Exception as exc:
        result["valid_format"] = False
        result["error"] = f"Invalid XLSX: {exc}"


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
