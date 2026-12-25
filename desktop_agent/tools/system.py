import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import psutil
import re
import time
import uuid
from typing import Any, Dict, Iterator, List, Optional

from capabilities.cancellation import get_cancel_event, is_cancelled

from ..models import ErrorType, ExecutionError, ToolResult, ToolStatus

_DESKTOP_ATTEMPT_CTX: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "desktop_attempt_context", default=None
)


@contextmanager
def bind_desktop_attempt_context(context: Optional[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
    payload: Dict[str, Any] = {
        "attempt_dir": None,
        "inputs_dir": None,
        "outputs_dir": None,
        "expected_hashes": {},
        "produced_files": [],
    }
    if isinstance(context, dict):
        attempt_dir = context.get("attempt_dir")
        if attempt_dir:
            root = Path(str(attempt_dir))
            (root / "inputs").mkdir(parents=True, exist_ok=True)
            (root / "outputs").mkdir(parents=True, exist_ok=True)
            payload["attempt_dir"] = root
            payload["inputs_dir"] = root / "inputs"
            payload["outputs_dir"] = root / "outputs"
        for grant in context.get("input_grants") or []:
            if not isinstance(grant, dict):
                continue
            staged = grant.get("staged_path")
            sha = grant.get("pinned_sha256")
            if staged and sha:
                payload["expected_hashes"][os.path.realpath(str(staged))] = str(sha)
        if callable(context.get("memory_grant_recheck")):
            payload["memory_grant_recheck"] = context["memory_grant_recheck"]

    token = _DESKTOP_ATTEMPT_CTX.set(payload)
    try:
        yield payload
    finally:
        _DESKTOP_ATTEMPT_CTX.reset(token)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_under_dir(path: Path, parent: Optional[Path]) -> bool:
    if parent is None:
        return False
    try:
        return os.path.commonpath([os.path.realpath(str(parent)), os.path.realpath(str(path))]) == os.path.realpath(str(parent))
    except ValueError:
        return False


def _record_produced(path: Path) -> None:
    ctx = _DESKTOP_ATTEMPT_CTX.get()
    if ctx is not None:
        text = str(path)
        if text not in ctx["produced_files"]:
            ctx["produced_files"].append(text)


def is_read_only_powershell(command: str) -> bool:
    if re.search(
        r"\b(?:Set|New|Remove|Add|Clear|Move|Copy|Rename|Start|Stop|Restart|Invoke|Enable|Disable|Register|Unregister)-\w+"
        r"|\b(?:Out-File|Set-Content|Add-Content|Clear-Content|Export-Csv)\b"
        r"|SystemParametersInfo|RUNDLL32|\bAdd-Type\b",
        command,
        re.IGNORECASE,
    ):
        return False
    return bool(
        re.search(
            r"\b(?:Get|Test|Select|Where|Measure|Format|Compare|Resolve|Find|Group|Sort|ForEach)-\w+"
            r"|\[Environment\]::Get\w+|\$env:\w+",
            command,
            re.IGNORECASE,
        )
    )


class SystemTools:
    # These must pass through a security/policy layer before execution
    @staticmethod
    def _check_memory_grant(operation: str) -> None:
        ctx = _DESKTOP_ATTEMPT_CTX.get()
        if isinstance(ctx, dict) and callable(ctx.get("memory_grant_recheck")):
            ctx["memory_grant_recheck"](operation=operation)

    def run_powershell(self, command: str) -> ToolResult:
        """Run a PowerShell command and return stdout, stderr, exit code, and status."""
        try:
            self._check_memory_grant("run_powershell")
            cancel_event = get_cancel_event()
            utf8_prefix = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "$OutputEncoding = [System.Text.Encoding]::UTF8; "
                "$PSDefaultParameterValues['*:Encoding'] = 'utf8'; "
                "$ErrorActionPreference = 'Stop'; "
            )
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                utf8_prefix + command,
            ]
            if cancel_event is None:
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                stdout_text = result.stdout
                stderr_text = result.stderr
                returncode = result.returncode
            else:
                if cancel_event.is_set():
                    return ToolResult(
                        success=False,
                        status=ToolStatus.FAILED,
                        output="",
                        error=ExecutionError(
                            type=ErrorType.SYSTEM_ERROR,
                            message="PowerShell command cancelled by user.",
                        ),
                        execution_method="powershell",
                        metadata={"cancelled": True},
                    )
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                deadline = time.monotonic() + 30.0
                while True:
                    if is_cancelled():
                        proc.kill()
                        try:
                            out, err = proc.communicate(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            out, err = "", ""
                        return ToolResult(
                            success=False,
                            status=ToolStatus.FAILED,
                            output=(out or "").strip(),
                            error=ExecutionError(
                                type=ErrorType.SYSTEM_ERROR,
                                message="PowerShell command cancelled by user.",
                            ),
                            execution_method="powershell",
                            metadata={"cancelled": True, "stderr": (err or "").strip()},
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        proc.kill()
                        out, err = proc.communicate()
                        raise subprocess.TimeoutExpired(cmd=cmd, timeout=30, output=out, stderr=err)
                    try:
                        stdout_text, stderr_text = proc.communicate(timeout=min(0.2, remaining))
                        returncode = proc.returncode
                        break
                    except subprocess.TimeoutExpired:
                        continue
            output = stdout_text.strip()
            error_output = stderr_text.strip()
            if error_output:
                output = "\n".join(part for part in (output, error_output) if part)
            if returncode != 0:
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    output=output,
                    error=ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message=error_output or output or f"PowerShell exited with code {returncode}.",
                    ),
                    execution_method="powershell",
                    metadata={"returncode": returncode, "stderr": error_output},
                )
            return ToolResult(
                success=True,
                status=ToolStatus.SUCCEEDED,
                output=output,
                execution_method="powershell",
                metadata={"returncode": returncode, "stderr": error_output},
            )
        except subprocess.TimeoutExpired as error:
            output = (error.stdout or error.stderr or "PowerShell command timed out.")
            return ToolResult(
                success=False,
                status=ToolStatus.TIMED_OUT,
                output=output,
                error=ExecutionError(
                    type=ErrorType.SYSTEM_ERROR,
                    message="PowerShell command timed out after 30 seconds.",
                ),
                execution_method="powershell",
            )
        except subprocess.CalledProcessError as e:
            message = e.stderr.strip() or str(e)
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                output=e.stdout.strip() if e.stdout else None,
                error=ExecutionError(type=ErrorType.SYSTEM_ERROR, message=message),
                execution_method="powershell",
            )
        except Exception as e:
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                error=ExecutionError(type=ErrorType.SYSTEM_ERROR, message=str(e)),
                execution_method="powershell",
            )

    @staticmethod
    def _resolve_user_path(path: str) -> str:
        """Expand Windows env vars (%VAR%, $env:VAR), $HOME, ~, and staged inputs/ outputs/ paths."""
        if not isinstance(path, str) or not path:
            return path
        ctx = _DESKTOP_ATTEMPT_CTX.get()
        clean = path.strip()
        if ctx is not None:
            if clean.startswith(("inputs/", "inputs\\")) and ctx.get("inputs_dir") is not None:
                rel = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
                base_real = os.path.realpath(str(ctx["inputs_dir"]))
                cand_real = os.path.realpath(str(Path(ctx["inputs_dir"]) / rel))
                if os.path.commonpath([base_real, cand_real]) != base_real:
                    raise ValueError("Input path escapes staged inputs directory.")
                return cand_real
            if clean.startswith(("outputs/", "outputs\\")) and ctx.get("outputs_dir") is not None:
                rel = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
                base_real = os.path.realpath(str(ctx["outputs_dir"]))
                cand_real = os.path.realpath(str(Path(ctx["outputs_dir"]) / rel))
                if os.path.commonpath([base_real, cand_real]) != base_real:
                    raise ValueError("Output path escapes outputs directory.")
                return cand_real

        resolved = path
        if "$HOME" in resolved:
            resolved = resolved.replace("$HOME", str(Path.home()))
        env_ci = {k.upper(): v for k, v in os.environ.items()}
        resolved = re.sub(
            r"\$\{?env:([A-Za-z_][A-Za-z0-9_]*)\}?",
            lambda m: env_ci.get(m.group(1).upper(), m.group(0)),
            resolved,
            flags=re.IGNORECASE,
        )
        resolved = os.path.expandvars(os.path.expanduser(resolved))
        return resolved

    @staticmethod
    def _ensure_writable_target(resolved_path: Path) -> None:
        ctx = _DESKTOP_ATTEMPT_CTX.get()
        if ctx is not None and _is_under_dir(resolved_path, ctx.get("inputs_dir")):
            raise ValueError("Cannot modify read-only staged inputs directory.")

    def read_file(self, path: str, offset: int = 0, limit: int = -1) -> str:
        """Read UTF-8 text (or extracted PDF text for .pdf files) from a zero-based character offset."""
        try:
            if offset < 0 or limit < -1:
                raise ValueError("Invalid offset or limit")
            resolved_path = self._resolve_user_path(path)
            ctx = _DESKTOP_ATTEMPT_CTX.get()
            if ctx is not None:
                expected_sha = ctx["expected_hashes"].get(os.path.realpath(resolved_path))
                if expected_sha and _sha256_file(Path(resolved_path)) != expected_sha:
                    raise ValueError("Staged input file hash mismatch.")
            target = Path(resolved_path)
            if target.suffix.lower() == ".pdf":
                from agent.artifact_evidence import extract_pdf_text

                with target.open("rb") as fb:
                    header = fb.read(5)
                if header != b"%PDF-":
                    return "Error reading file: Invalid PDF header."
                text = extract_pdf_text(target)
                if not text:
                    return "Extracted PDF contains no embedded text (0 characters; may be scanned/image-only)."
                return text[offset:] if limit == -1 else text[offset : offset + limit]
            with open(resolved_path, "r", encoding="utf-8") as f:
                if offset:
                    f.read(offset)
                return f.read(limit)
        except Exception as e:
            return f"Error reading file: {str(e)}"

    def write_file(self, path: str, content: str, append: bool = False) -> bool:
        """Write UTF-8 text, creating/replacing the file or appending when append=True."""
        try:
            self._check_memory_grant("write_file")
            resolved_path = Path(self._resolve_user_path(path))
            self._ensure_writable_target(resolved_path)
            resolved_path.parent.mkdir(parents=True, exist_ok=True)
            mode = "a" if append else "w"
            with open(resolved_path, mode, encoding="utf-8") as f:
                f.write(content)
            _record_produced(resolved_path)
            return True
        except Exception as e:
            print(f"Error writing file: {str(e)}")
            return False

    def copy_verified_artifact(
        self,
        source_path: str,
        destination_path: str,
        overwrite: bool = True,
    ) -> ToolResult:
        """Copy an approved file to destination_path atomically with SHA-256 verification."""
        try:
            src = Path(self._resolve_user_path(source_path))
            dst = Path(self._resolve_user_path(destination_path))
            self._ensure_writable_target(dst)
            if not src.is_file():
                return ToolResult(
                    success=False,
                    status=ToolStatus.NOT_FOUND,
                    error=ExecutionError(
                        type=ErrorType.VALIDATION_ERROR,
                        message=f"Source artifact not found: {src}",
                    ),
                )
            src_sha = _sha256_file(src)
            ctx = _DESKTOP_ATTEMPT_CTX.get()
            if ctx is not None:
                expected_sha = ctx["expected_hashes"].get(os.path.realpath(str(src)))
                if expected_sha and src_sha != expected_sha:
                    return ToolResult(
                        success=False,
                        status=ToolStatus.FAILED,
                        error=ExecutionError(
                            type=ErrorType.VALIDATION_ERROR,
                            message="Source artifact hash does not match pinned input grant.",
                        ),
                    )
            if dst.exists() and not overwrite:
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    error=ExecutionError(
                        type=ErrorType.VALIDATION_ERROR,
                        message=f"Destination already exists: {dst}",
                    ),
                )
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                with src.open("rb") as src_f, tmp.open("wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f, 65536)
                    dst_f.flush()
                    os.fsync(dst_f.fileno())
                os.replace(tmp, dst)
            finally:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)

            dst_sha = _sha256_file(dst)
            if dst_sha != src_sha:
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    error=ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message="Copied file failed SHA-256 verification.",
                    ),
                )
            _record_produced(dst)
            return ToolResult(
                success=True,
                status=ToolStatus.SUCCEEDED,
                output={
                    "source": str(src),
                    "path": str(dst),
                    "bytes": dst.stat().st_size,
                    "sha256": dst_sha,
                },
                execution_method="copy_verified_artifact",
            )
        except Exception as exc:
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                error=ExecutionError(
                    type=ErrorType.SYSTEM_ERROR,
                    message=f"Failed to copy verified artifact: {exc}",
                ),
            )

    def create_excel_workbook(
        self,
        path: str,
        sheets: List[Dict[str, Any]],
    ) -> ToolResult:
        """Create formatted multi-sheet .xlsx with Excel formulas; sheets=[{name,title,columns,rows,formulas,number_formats}].

        Each entry in `sheets` supports:
        - `name`: sheet tab name (up to 31 chars)
        - `title`: optional banner title on row 1
        - `columns`: list of column header strings
        - `rows`: list of row lists (or dicts keyed by column name); strings starting with '=' become live formulas
        - `formulas`: optional dict {'E10': '=SUM(E3:E9)'} or list [{'cell': 'E10', 'formula': '=SUM(E3:E9)'}]
        - `number_formats`: optional dict mapping column letter ('D') or cell ('E10') to format (e.g. '₹#,##0')
        - `column_widths`: optional dict mapping column letter ('A') to width number
        """
        try:
            if not path or not isinstance(sheets, list) or not sheets:
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    error=ExecutionError(
                        type=ErrorType.VALIDATION_ERROR,
                        message="Provide a target .xlsx path and a non-empty list of sheet definitions.",
                    ),
                )
            resolved_path = Path(self._resolve_user_path(path))
            self._ensure_writable_target(resolved_path)
            if resolved_path.suffix.lower() != ".xlsx":
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    error=ExecutionError(
                        type=ErrorType.VALIDATION_ERROR,
                        message=f"Target path must end with .xlsx (got {resolved_path.name}).",
                    ),
                )

            import openpyxl
            from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
            from openpyxl.utils import get_column_letter

            resolved_path.parent.mkdir(parents=True, exist_ok=True)
            wb = openpyxl.Workbook()
            default_ws = wb.active

            title_font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
            title_fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
            header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
            header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
            body_font = Font(name="Calibri", size=10, color="111827")
            bold_font = Font(name="Calibri", size=10, bold=True, color="111827")
            zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
            thin_side = Side(style="thin", color="CBD5E1")
            cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

            total_rows = 0
            formula_cells = 0
            used_names: set[str] = set()

            for idx, spec in enumerate(sheets):
                if not isinstance(spec, dict):
                    continue
                raw_name = re.sub(r"[:\\/?*\[\]]", "-", str(spec.get("name") or f"Sheet{idx + 1}")).strip() or f"Sheet{idx + 1}"
                sheet_name = raw_name[:31]
                suffix = 2
                while sheet_name in used_names:
                    tag = f" ({suffix})"
                    sheet_name = raw_name[: 31 - len(tag)] + tag
                    suffix += 1
                used_names.add(sheet_name)

                ws = wb.create_sheet(title=sheet_name)
                columns = list(spec.get("columns") or spec.get("headers") or [])
                raw_rows = list(spec.get("rows") or [])
                if not columns and raw_rows and isinstance(raw_rows[0], dict):
                    columns = list(raw_rows[0].keys())

                col_count = max(len(columns), max((len(r) for r in raw_rows if isinstance(r, (list, tuple, dict))), default=1))
                row_cursor = 1

                title_text = str(spec.get("title") or "").strip()
                if title_text:
                    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(col_count, 1))
                    tcell = ws.cell(row=1, column=1, value=title_text)
                    tcell.font = title_font
                    tcell.fill = title_fill
                    tcell.alignment = Alignment(horizontal="left", vertical="center")
                    ws.row_dimensions[1].height = 26
                    row_cursor = 2

                header_row = None
                if columns:
                    header_row = row_cursor
                    for c_idx, col_name in enumerate(columns, start=1):
                        cell = ws.cell(row=row_cursor, column=c_idx, value=str(col_name))
                        cell.font = header_font
                        cell.fill = header_fill
                        cell.border = cell_border
                        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                    ws.row_dimensions[row_cursor].height = 22
                    ws.freeze_panes = ws.cell(row=row_cursor + 1, column=1)
                    row_cursor += 1

                for r_offset, row_item in enumerate(raw_rows):
                    if isinstance(row_item, dict):
                        values = [row_item.get(col, "") for col in columns] if columns else list(row_item.values())
                    elif isinstance(row_item, (list, tuple)):
                        values = list(row_item)
                    else:
                        values = [row_item]

                    row_is_total = any(isinstance(v, str) and v.strip().lower().startswith("total") for v in values[:2])
                    for c_idx, val in enumerate(values, start=1):
                        cell = ws.cell(row=row_cursor, column=c_idx, value=val)
                        cell.font = bold_font if row_is_total else body_font
                        if r_offset % 2 == 1 and not row_is_total:
                            cell.fill = zebra_fill
                        cell.border = cell_border
                        cell.alignment = Alignment(vertical="top", wrap_text=True)
                        if isinstance(val, str) and val.startswith("="):
                            formula_cells += 1
                    row_cursor += 1
                    total_rows += 1

                formulas = spec.get("formulas")
                formula_items: List[tuple[str, str]] = []
                if isinstance(formulas, dict):
                    formula_items = [(str(k), str(v)) for k, v in formulas.items()]
                elif isinstance(formulas, list):
                    for item in formulas:
                        if isinstance(item, dict) and item.get("cell") and item.get("formula"):
                            formula_items.append((str(item["cell"]), str(item["formula"])))

                for cell_ref, formula_expr in formula_items:
                    expr = formula_expr if formula_expr.startswith("=") else f"={formula_expr}"
                    fcell = ws[cell_ref]
                    fcell.value = expr
                    fcell.font = bold_font
                    fcell.border = cell_border
                    formula_cells += 1

                num_formats = spec.get("number_formats") or {}
                if isinstance(num_formats, dict):
                    for target_key, fmt in num_formats.items():
                        key = str(target_key).strip().upper()
                        if re.fullmatch(r"[A-Z]{1,3}", key):
                            start_r = (header_row + 1) if header_row else 1
                            for r in range(start_r, max(ws.max_row + 1, start_r)):
                                ws[f"{key}{r}"].number_format = str(fmt)
                        elif ":" in key and not any(ch.isdigit() for ch in key):
                            c1, c2 = key.split(":", 1)
                            start_r = (header_row + 1) if header_row else 1
                            for col_idx in range(openpyxl.utils.column_index_from_string(c1), openpyxl.utils.column_index_from_string(c2) + 1):
                                col_let = get_column_letter(col_idx)
                                for r in range(start_r, max(ws.max_row + 1, start_r)):
                                    ws[f"{col_let}{r}"].number_format = str(fmt)
                        else:
                            ws[key].number_format = str(fmt)

                explicit_widths = spec.get("column_widths") or {}
                for c_idx in range(1, max(ws.max_column, 1) + 1):
                    col_letter = get_column_letter(c_idx)
                    if isinstance(explicit_widths, dict) and col_letter in explicit_widths:
                        ws.column_dimensions[col_letter].width = float(explicit_widths[col_letter])
                        continue
                    max_len = 10
                    for r_idx in range(1 if not title_text else 2, ws.max_row + 1):
                        val = ws.cell(row=r_idx, column=c_idx).value
                        if val is None or (isinstance(val, str) and val.startswith("=")):
                            continue
                        for line in str(val).splitlines():
                            max_len = max(max_len, len(line))
                    ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 54)

            if len(wb.sheetnames) > 1 and default_ws in wb.worksheets:
                wb.remove(default_ws)

            wb.save(str(resolved_path))
            size = resolved_path.stat().st_size
            wb_check = openpyxl.load_workbook(str(resolved_path), read_only=True, data_only=False)
            try:
                verified_sheets = list(wb_check.sheetnames)
            finally:
                wb_check.close()

            if size <= 0 or not verified_sheets:
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    error=ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message="Generated workbook failed non-empty readback verification.",
                    ),
                )

            _record_produced(resolved_path)
            return ToolResult(
                success=True,
                status=ToolStatus.SUCCEEDED,
                output={
                    "path": str(resolved_path),
                    "bytes": size,
                    "sheets": verified_sheets,
                    "rows_written": total_rows,
                    "formula_cells": formula_cells,
                },
                execution_method="openpyxl",
            )
        except Exception as exc:
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                error=ExecutionError(
                    type=ErrorType.SYSTEM_ERROR,
                    message=f"Failed to create Excel workbook: {exc}",
                ),
                execution_method="openpyxl",
            )

    def create_pdf_from_html(
        self,
        path: str,
        html: str = "",
        source_html_path: str = "",
        page_format: str = "A4",
        landscape: bool = False,
    ) -> ToolResult:
        """Render an HTML document or snippet into a clean, print-formatted PDF file using headless Chromium."""
        try:
            resolved_path = Path(self._resolve_user_path(path))
            self._ensure_writable_target(resolved_path)
            if resolved_path.suffix.lower() != ".pdf":
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    error=ExecutionError(
                        type=ErrorType.VALIDATION_ERROR,
                        message=f"Target path must end with .pdf (got {resolved_path.name}).",
                    ),
                )

            content_html = (html or "").strip()
            if not content_html and source_html_path:
                src = Path(self._resolve_user_path(source_html_path))
                if not src.is_file():
                    return ToolResult(
                        success=False,
                        status=ToolStatus.FAILED,
                        error=ExecutionError(
                            type=ErrorType.VALIDATION_ERROR,
                            message=f"source_html_path does not exist: {src}",
                        ),
                    )
                content_html = src.read_text(encoding="utf-8", errors="replace").strip()

            if not content_html:
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    error=ExecutionError(
                        type=ErrorType.VALIDATION_ERROR,
                        message="Provide non-empty `html` content or `source_html_path`.",
                    ),
                )

            if "<html" not in content_html.lower():
                content_html = (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
                    "<style>body{font-family:Segoe UI,Arial,sans-serif;font-size:12px;color:#111827;line-height:1.45;}"
                    "h1{font-size:20px;color:#1e3a5f;margin-bottom:6px;}h2{font-size:15px;color:#1d4ed8;margin-top:16px;}"
                    "table{width:100%;border-collapse:collapse;margin:10px 0;}th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left;}"
                    "th{background:#f1f5f9;}</style></head><body>"
                    f"{content_html}</body></html>"
                )
            elif "charset" not in content_html.lower():
                content_html = re.sub(
                    r"(?i)(<head[^>]*>)",
                    r"\1<meta charset='utf-8'>",
                    content_html,
                    count=1,
                )

            resolved_path.parent.mkdir(parents=True, exist_ok=True)

            def _render_sync() -> None:
                from playwright.sync_api import sync_playwright

                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    try:
                        page = browser.new_page()
                        page.set_content(content_html, wait_until="load")
                        page.pdf(
                            path=str(resolved_path),
                            format=page_format,
                            landscape=landscape,
                            print_background=True,
                            margin={"top": "14mm", "right": "14mm", "bottom": "14mm", "left": "14mm"},
                        )
                    finally:
                        browser.close()

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(_render_sync).result(timeout=60)

            size = resolved_path.stat().st_size if resolved_path.is_file() else 0
            header = resolved_path.read_bytes()[:5] if size >= 5 else b""
            if size < 200 or header != b"%PDF-":
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    error=ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message=f"Generated PDF failed validation (bytes={size}, header={header!r}).",
                    ),
                    execution_method="playwright_pdf",
                )

            _record_produced(resolved_path)
            return ToolResult(
                success=True,
                status=ToolStatus.SUCCEEDED,
                output={
                    "path": str(resolved_path),
                    "bytes": size,
                    "format": page_format,
                    "valid_pdf": True,
                },
                execution_method="playwright_pdf",
            )
        except Exception as exc:
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                error=ExecutionError(
                    type=ErrorType.SYSTEM_ERROR,
                    message=f"Failed to create PDF: {exc}",
                ),
                execution_method="playwright_pdf",
            )

    def list_processes(self, name: str = "") -> List[Dict]:
        """Filter by case-insensitive process name substring, e.g. Code.exe."""
        processes = []
        for proc in psutil.process_iter(["pid", "name", "username"]):
            try:
                if name.casefold() in (proc.info["name"] or "").casefold():
                    processes.append(proc.info)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
        return processes
