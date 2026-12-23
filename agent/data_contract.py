"""Structured handoff and semantic checks for cross-agent data flows."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
_TEXT_EXTENSIONS = {".csv", ".json", ".xlsx"}
_TRANSFORM_TERMS = (
    "aggregate",
    "calculate",
    "clean",
    "compute",
    "derive",
    "filter",
    "join",
    "merge",
    "normalize",
    "redact",
    "summarize",
    "transform",
)


def _clean_cell(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _split_markdown_row(line: str) -> List[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [_clean_cell(cell) for cell in text.split("|")]


def extract_markdown_tables(text: str) -> List[Dict[str, Any]]:
    """Extract simple Markdown tables without interpreting non-table prose."""
    lines = (text or "").splitlines()
    tables: List[Dict[str, Any]] = []
    index = 0
    while index + 2 < len(lines):
        header = lines[index].strip()
        separator = lines[index + 1].strip()
        if "|" not in header or not _TABLE_SEPARATOR.match(separator):
            index += 1
            continue

        headers = _split_markdown_row(header)
        rows: List[Dict[str, str]] = []
        index += 2
        while index < len(lines) and "|" in lines[index] and lines[index].strip():
            values = _split_markdown_row(lines[index])
            if len(values) != len(headers):
                break
            rows.append(dict(zip(headers, values)))
            index += 1
        if headers and rows:
            tables.append({"headers": headers, "rows": rows})
        continue
    return tables


def _normalise_table(table: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(table, dict):
        return None
    raw_columns = table.get("columns") or table.get("headers")
    raw_rows = table.get("rows")
    if raw_rows is None:
        raw_rows = table.get("data")
    if not isinstance(raw_columns, list) or not raw_columns or not isinstance(raw_rows, list):
        return None
    columns = [_clean_cell(value) for value in raw_columns]
    rows: List[Dict[str, str]] = []
    for raw_row in raw_rows:
        if isinstance(raw_row, dict):
            rows.append({column: _clean_cell(raw_row.get(column, "")) for column in columns})
        elif isinstance(raw_row, (list, tuple)) and len(raw_row) == len(columns):
            rows.append(dict(zip(columns, [_clean_cell(value) for value in raw_row])))
        else:
            return None
    return {
        "name": str(table.get("name") or "table"),
        "columns": columns,
        "headers": columns,
        "rows": rows,
    }


def _normalise_tables(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, dict) and isinstance(payload.get("tables"), list):
        candidates = payload["tables"]
    elif isinstance(payload, list):
        candidates = [{"columns": list(payload[0].keys()), "rows": payload}] if payload and all(isinstance(row, dict) for row in payload) else []
    else:
        candidates = [payload]
    tables: List[Dict[str, Any]] = []
    for candidate in candidates:
        normalized = _normalise_table(candidate)
        if normalized:
            signature = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
            if not any(json.dumps(existing, ensure_ascii=False, sort_keys=True) == signature for existing in tables):
                tables.append(normalized)
    return tables


def _extract_json_tables(text: str) -> List[Dict[str, Any]]:
    text = text or ""
    candidates = [text]
    start = text.find("[")
    end = text.rfind("]")
    if start >= 0 and end > start:
        candidates.append(text[start:end + 1])
    tables: List[Dict[str, Any]] = []
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        tables.extend(_normalise_tables(payload))
    return tables


def build_browser_contract(step: Any, report: Any) -> Dict[str, Any]:
    summary = str(getattr(report, "summary", "") or "")
    answer = str(getattr(report, "answer", "") or "")
    evidence = [str(item) for item in (getattr(report, "evidence", []) or [])]
    source_text = "\n\n".join(part for part in [summary, answer, *evidence] if part)
    tables = extract_markdown_tables(source_text)
    tables.extend(_extract_json_tables(source_text))
    for name, content in (getattr(report, "deliverable_contents", {}) or {}).items():
        suffix = Path(str(name)).suffix.lower()
        if suffix == ".csv":
            try:
                rows = list(csv.reader(io.StringIO(str(content))))
                if rows and len(rows) > 1:
                    headers = [_clean_cell(item) for item in rows[0]]
                    table = _normalise_table({
                        "columns": headers,
                        "data": [row for row in rows[1:] if len(row) == len(headers)],
                    })
                    if table:
                        tables.append(table)
            except csv.Error:
                pass
        elif suffix == ".json":
            try:
                payload = json.loads(str(content))
                tables.extend(_normalise_tables(payload))
            except json.JSONDecodeError:
                pass

    unique_tables: List[Dict[str, Any]] = []
    for table in tables:
        normalized = _normalise_table(table)
        if normalized:
            missing_cols = [
                col
                for col in normalized.get("columns", [])
                if normalized.get("rows") and any(not str(r.get(col, "")).strip() for r in normalized["rows"])
            ]
            if missing_cols:
                normalized["missing_fields"] = missing_cols
            signature = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
            if not any(json.dumps(existing, ensure_ascii=False, sort_keys=True) == signature for existing in unique_tables):
                unique_tables.append(normalized)
    tables = unique_tables

    metadata = getattr(report, "metadata", None) or {}
    collection_state = metadata.get("collection_state") if isinstance(metadata, dict) else None
    coverage_summary = metadata.get("coverage_summary") if isinstance(metadata, dict) else None
    if isinstance(collection_state, dict) and isinstance(collection_state.get("records"), list):
        rec_rows = []
        col_names: List[str] = []
        for rec in collection_state["records"]:
            if not isinstance(rec, dict):
                continue
            fields = dict(rec.get("fields") or {})
            states = dict(rec.get("field_states") or {})
            if rec.get("url") is not None and "url" not in fields:
                fields["url"] = rec.get("url")
            row: Dict[str, Any] = {}
            for k, v in fields.items():
                if k not in col_names:
                    col_names.append(k)
                row[k] = "" if v is None else v
            if states:
                row["_field_states"] = states
            rec_rows.append(row)
        if rec_rows and col_names:
            collection_table = {
                "name": "collection_records",
                "columns": col_names,
                "headers": col_names,
                "rows": [{c: _clean_cell(r.get(c, "")) for c in col_names} for r in rec_rows],
                "field_states": [r.get("_field_states", {}) for r in rec_rows],
            }
            if not tables:
                tables.append(collection_table)

    return {
        "schema_version": 1,
        "contract_type": "atlas.browser.result",
        "source_step_id": str(getattr(step, "id", "")),
        "source_agent": "BROWSER",
        "status": str(getattr(report, "status", "")),
        "summary": summary,
        "answer": answer,
        "evidence": evidence,
        "artifacts": dict(getattr(report, "artifacts", {}) or {}),
        "deliverable_contents": dict(getattr(report, "deliverable_contents", {}) or {}),
        "tables": tables,
        "collection_state": collection_state or {},
        "coverage_summary": coverage_summary or {},
        "missing_fields": sorted(
            {field for t in tables for field in (t.get("missing_fields") or [])}
        ),
        "source_text": source_text,
    }


def verify_external_object_contract(
    requested_fields: Dict[str, Any],
    observed_fields: Dict[str, Any],
) -> List[str]:
    """Compare requested external object fields against read-back observed state."""
    errors: List[str] = []
    for key, expected in (requested_fields or {}).items():
        actual = (observed_fields or {}).get(key)
        if _clean_cell(actual) != _clean_cell(expected):
            errors.append(
                f"External object mismatch on '{key}': expected {_clean_cell(expected)!r}, observed {_clean_cell(actual)!r}."
            )
    return errors


def compact_browser_contract(content: str, max_chars: int = 10000) -> str:
    """Keep exact structured records while removing duplicated narrative from prompts."""
    try:
        payload = json.loads(content)
    except (TypeError, json.JSONDecodeError):
        return str(content or "")[:max_chars]
    if not isinstance(payload, dict) or payload.get("contract_type") != "atlas.browser.result":
        return str(content or "")[:max_chars]
    compact = {
        "schema_version": payload.get("schema_version"),
        "contract_type": payload.get("contract_type"),
        "source_step_id": payload.get("source_step_id"),
        "tables": payload.get("tables") or [],
    }
    if payload.get("coverage_summary"):
        compact["coverage_summary"] = payload["coverage_summary"]
    return json.dumps(compact, ensure_ascii=False, indent=2)[:max_chars]


def persist_browser_contract(state: Any, step: Any, report: Any) -> Optional[str]:
    """Persist an immutable, run-scoped Browser result for downstream workers."""
    raw_run_dir = str(getattr(state, "run_dir", "") or "").strip()
    if not raw_run_dir:
        return None
    run_dir = Path(raw_run_dir)
    target_dir = run_dir / "handoffs"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{step.id}_browser_result.json"
    payload = build_browser_contract(step, report)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(target)


def _normalise_headers(headers: Iterable[Any]) -> List[str]:
    return [_clean_cell(value).casefold() for value in headers]


def _normalise_rows(rows: Iterable[Dict[str, Any]], headers: Iterable[str]) -> List[List[str]]:
    return [[_clean_cell(row.get(header, "")) for header in headers] for row in rows]


def _read_records(path: Path) -> Optional[tuple[List[str], List[List[str]]]]:
    if not path.is_file() or path.suffix.lower() not in _TEXT_EXTENSIONS:
        return None
    try:
        if path.suffix.lower() == ".csv":
            with path.open("r", encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.reader(stream))
            if not rows:
                return None
            return [_clean_cell(item) for item in rows[0]], [
                [_clean_cell(item) for item in row] for row in rows[1:]
            ]

        if path.suffix.lower() == ".xlsx":
            try:
                import openpyxl

                wb = openpyxl.load_workbook(path, data_only=False)
                ws = wb.active
                rows = list(ws.iter_rows(values_only=True))
                wb.close()
                if not rows:
                    return None
                headers = [_clean_cell(item) for item in rows[0]]
                return headers, [[_clean_cell(item) for item in row] for row in rows[1:] if any(v is not None for v in row)]
            except Exception:
                return None

        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
            payload = payload["rows"]
        if not isinstance(payload, list) or not payload or not all(isinstance(row, dict) for row in payload):
            return None
        headers = list(payload[0].keys())
        return [_clean_cell(item) for item in headers], _normalise_rows(payload, headers)
    except (OSError, UnicodeError, json.JSONDecodeError, csv.Error):
        return None


def _source_tables(contract_path: Path) -> List[Dict[str, Any]]:
    try:
        payload = json.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    return _normalise_tables(payload)


def _browser_contract_paths(state: Any) -> List[Path]:
    paths: List[Path] = []
    registry = getattr(state, "artifact_registry", {}) or {}
    for alias, raw_path in registry.items():
        if "browser_result" in str(alias).casefold() or str(raw_path).endswith("_browser_result.json"):
            path = Path(raw_path)
            if path.is_file() and path not in paths:
                paths.append(path)
    return paths


def _requires_exact_handoff(state: Any, step: Any) -> bool:
    text_parts = [getattr(state.task, "objective", ""), getattr(step, "description", ""),
                  getattr(step, "expected_outcome", ""), *(getattr(step, "instructions", []) or [])]
    text = " ".join(str(part or "").casefold() for part in text_parts)
    return not any(re.search(rf"\b{re.escape(term)}\b", text) for term in _TRANSFORM_TERMS)


def _pinned_source_contracts(state: Any, step: Any) -> List[Path]:
    paths: List[Path] = []
    run_dir = str(getattr(state, "run_dir", "") or "").strip()
    consumed = list(getattr(step, "consumed_grants", []) or [])
    if run_dir and consumed:
        from .run_storage import RunStorage

        storage = RunStorage(run_dir, run_id=getattr(state, "session_id", None))
        for gid in consumed:
            grant = storage.manifest.grants.get(gid)
            if not grant:
                continue
            rec = storage.get_artifact(grant.artifact_id)
            if rec and rec.storage_path:
                p = Path(rec.storage_path)
                if p.is_file() and (
                    rec.display_name.endswith("_browser_result.json")
                    or "browser_result" in rec.alias.casefold()
                ):
                    if p not in paths:
                        paths.append(p)
    if paths:
        return paths
    return _browser_contract_paths(state)


def validate_downstream_records(state: Any, step: Any) -> List[str]:
    """Compare tabular Desktop outputs with pinned tabular Browser source records."""
    if getattr(step, "agent_type", None).value != "DESKTOP":
        return []
    if not _requires_exact_handoff(state, step):
        return []
    contracts = _pinned_source_contracts(state, step)
    if not contracts:
        return []

    source_tables: List[tuple[Path, Dict[str, Any]]] = []
    for contract in contracts:
        source_tables.extend((contract, table) for table in _source_tables(contract))
    if not source_tables:
        return []

    output_paths = list((getattr(step, "produced_artifacts", {}) or {}).values())
    report = getattr(step, "worker_report", None)
    if report is not None:
        output_paths.extend((getattr(report, "artifacts", {}) or {}).values())

    errors: List[str] = []
    for raw_path in dict.fromkeys(output_paths):
        output_path = Path(raw_path)
        parsed = _read_records(output_path)
        if parsed is None:
            continue
        output_headers, output_rows = parsed
        output_header_key = _normalise_headers(output_headers)
        for contract_path, table in source_tables:
            source_headers = [_clean_cell(item) for item in table.get("headers", [])]
            if _normalise_headers(source_headers) != output_header_key:
                continue
            source_rows = table.get("rows", [])
            expected = _normalise_rows(source_rows, source_headers)
            if output_rows == expected:
                continue
            if len(output_rows) != len(expected):
                errors.append(
                    f"Accuracy contract mismatch for {output_path.name}: expected {len(expected)} rows "
                    f"from {contract_path.name}, found {len(output_rows)}."
                )
            else:
                id_col = source_headers[0] if source_headers else "row"
                for row_number, (actual, wanted) in enumerate(zip(output_rows, expected), start=2):
                    if actual != wanted:
                        missing_id = wanted[0] if wanted and actual and actual[0] != wanted[0] else ""
                        detail = f" (record {id_col}={missing_id!r} changed or replaced)" if missing_id else ""
                        errors.append(
                            f"Accuracy contract mismatch for {output_path.name} row {row_number}{detail}: "
                            f"expected {wanted!r} from {contract_path.name}, found {actual!r}."
                        )
                        break
            break
    return errors


def verify_tabular_parity(source_path: Path, output_path: Path) -> List[str]:
    """Deterministically compare protected records/columns between source and exported tabular files."""
    if Path(source_path).suffix.lower() == ".json":
        try:
            payload = json.loads(Path(source_path).read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict) and payload.get("contract_type") == "atlas.browser.result":
            source_tables = _normalise_tables(payload)
            if not source_tables:
                return []
            out_parsed = _read_records(Path(output_path))
            if out_parsed is None:
                return [f"Could not parse exported tabular file {Path(output_path).name}."]
            out_headers, out_rows = out_parsed
            src = source_tables[0]
            src_headers = [_clean_cell(h) for h in src.get("headers", [])]
            if _normalise_headers(out_headers) != _normalise_headers(src_headers):
                return [f"Column mismatch: expected {src_headers}, found {out_headers}."]
            expected = _normalise_rows(src.get("rows", []), src_headers)
            if out_rows != expected:
                return [f"Row content mismatch between {Path(source_path).name} and {Path(output_path).name}."]
            return []

    src_parsed = _read_records(Path(source_path))
    out_parsed = _read_records(Path(output_path))
    if src_parsed is None or out_parsed is None:
        return [f"Could not parse source/output pair ({Path(source_path).name} vs {Path(output_path).name})."]
    src_headers, src_rows = src_parsed
    out_headers, out_rows = out_parsed
    errors: List[str] = []
    if _normalise_headers(src_headers) != _normalise_headers(out_headers):
        errors.append(f"Header mismatch in {Path(output_path).name}: expected {src_headers}, found {out_headers}.")
        return errors
    if len(src_rows) != len(out_rows):
        errors.append(f"Row count mismatch in {Path(output_path).name}: expected {len(src_rows)}, found {len(out_rows)}.")
        return errors
    for idx, (s_row, o_row) in enumerate(zip(src_rows, out_rows), start=2):
        if s_row != o_row:
            errors.append(f"Row {idx} mismatch in {Path(output_path).name}: expected {s_row!r}, found {o_row!r}.")
            break
    return errors


def semantic_contract_errors(state: Any) -> List[str]:
    errors: List[str] = []
    for step in getattr(state, "plan", []) or []:
        if getattr(step, "status", None).value in {"COMPLETED", "FAILED"}:
            errors.extend(validate_downstream_records(state, step))
            meta = getattr(getattr(step, "worker_report", None), "metadata", None) or {}
            cov = meta.get("coverage_summary") if isinstance(meta, dict) else None
            if isinstance(cov, dict):
                for warn in cov.get("duplicate_url_warnings") or []:
                    errors.append(str(warn))
    return list(dict.fromkeys(errors))
