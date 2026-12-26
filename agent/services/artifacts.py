"""Artifact indexing and safe preview service for Atlas."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import mimetypes
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


_TEXT_PREVIEW_EXTS = {".txt", ".md", ".csv", ".json", ".log", ".yaml", ".yml"}
_SPREADSHEET_EXTS = {".xlsx", ".xlsm"}
_PDF_EXTS = {".pdf"}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def _artifact_id(chat_id: str, path_str: str) -> str:
    digest = hashlib.sha1(f"{chat_id}:{path_str}".encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"art_{digest}"


def _file_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _PDF_EXTS:
        return "pdf"
    if ext in _SPREADSHEET_EXTS:
        return "spreadsheet"
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _TEXT_PREVIEW_EXTS:
        return "document"
    return "file"


def _iso_from_mtime(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except OSError:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ArtifactService:
    """Indexes generated/downloaded deliverables across chats and serves safe previews."""

    def __init__(
        self,
        *,
        list_chats_fn: Callable[[], List[Dict[str, Any]]],
        get_chat_fn: Callable[[str], Dict[str, Any]],
        save_chat_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
        is_allowed_fn: Optional[Callable[[str, str], Optional[Path]]] = None,
    ) -> None:
        self._list_chats = list_chats_fn
        self._get_chat = get_chat_fn
        self._save_chat = save_chat_fn
        self._is_allowed = is_allowed_fn

    def list_artifacts(
        self,
        *,
        query: str = "",
        file_type: str = "",
        chat_id: str = "",
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        seen_ids = set()
        q_low = (query or "").strip().lower()
        ft_low = (file_type or "").strip().lower()

        for summary in self._list_chats() or []:
            cid = str(summary.get("chat_id") or "")
            if chat_id and cid != chat_id:
                continue
            try:
                chat = self._get_chat(cid)
            except Exception:
                continue
            chat_title = str(chat.get("title") or "Untitled chat")
            for msg in chat.get("messages") or []:
                msg_ts = str(msg.get("timestamp") or chat.get("updated_at") or "")
                run_id = str(msg.get("run_id") or "")
                for art in msg.get("artifacts") or []:
                    raw_path = str(art.get("path") or "").strip()
                    if not raw_path:
                        continue
                    p = Path(raw_path)
                    if not p.is_file():
                        continue
                    aid = str(art.get("artifact_id") or _artifact_id(cid, raw_path))
                    if aid in seen_ids:
                        continue
                    seen_ids.add(aid)

                    name = str(art.get("name") or p.name)
                    kind = _file_kind(p)
                    if ft_low and kind != ft_low:
                        continue
                    if q_low and q_low not in name.lower() and q_low not in chat_title.lower():
                        continue

                    try:
                        size_bytes = p.stat().st_size
                    except OSError:
                        size_bytes = 0

                    results.append(
                        {
                            "artifact_id": aid,
                            "name": name,
                            "alias": str(art.get("alias") or ""),
                            "kind": kind,
                            "extension": p.suffix.lower(),
                            "size_bytes": size_bytes,
                            "created_at": msg_ts or _iso_from_mtime(p),
                            "chat_id": cid,
                            "chat_title": chat_title,
                            "run_id": run_id,
                            "verified": bool(msg.get("status") == "COMPLETED"),
                            "path": raw_path,
                            "download_url": f"/api/artifact?chat_id={cid}&path={raw_path}&download=1",
                            "view_url": f"/api/artifact?chat_id={cid}&path={raw_path}",
                        }
                    )

        results.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return results[: max(1, min(limit, 500))]

    def get_artifact(self, artifact_id: str) -> Optional[Dict[str, Any]]:
        for item in self.list_artifacts(limit=500):
            if item["artifact_id"] == artifact_id:
                return item
        return None

    def preview_artifact(self, artifact_id: str, *, max_rows: int = 100) -> Dict[str, Any]:
        item = self.get_artifact(artifact_id)
        if not item:
            raise KeyError(f"Artifact not found: {artifact_id}")

        p = Path(item["path"])
        if not p.is_file():
            raise FileNotFoundError(f"Artifact file missing: {p}")

        kind = item["kind"]
        if kind == "spreadsheet":
            return {
                "artifact": item,
                "preview_type": "spreadsheet",
                "sheets": self._preview_xlsx(p, max_rows=max_rows),
            }
        if kind == "pdf":
            return {
                "artifact": item,
                "preview_type": "pdf",
                "stream_url": f"/api/artifact?chat_id={item['chat_id']}&path={item['path']}",
            }
        if kind == "image":
            return {
                "artifact": item,
                "preview_type": "image",
                "stream_url": f"/api/artifact?chat_id={item['chat_id']}&path={item['path']}",
            }
        if kind == "document":
            text = p.read_text(encoding="utf-8", errors="replace")
            truncated = len(text) > 50000
            return {
                "artifact": item,
                "preview_type": "text",
                "content": text[:50000],
                "truncated": truncated,
            }
        mime, _ = mimetypes.guess_type(str(p))
        return {
            "artifact": item,
            "preview_type": "binary",
            "mime": mime or "application/octet-stream",
        }

    @staticmethod
    def _preview_xlsx(path: Path, *, max_rows: int = 100) -> List[Dict[str, Any]]:
        try:
            import openpyxl
        except ImportError:
            return [{"name": "Error", "rows": [["openpyxl is not installed for spreadsheet preview."]], "truncated": False}]

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        sheets: List[Dict[str, Any]] = []
        try:
            for name in wb.sheetnames[:10]:
                ws = wb[name]
                rows: List[List[str]] = []
                truncated = False
                for idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if idx >= max_rows:
                        truncated = True
                        break
                    rows.append(["" if v is None else str(v) for v in row[:30]])
                sheets.append({"name": name, "rows": rows, "truncated": truncated})
        finally:
            wb.close()
        return sheets
