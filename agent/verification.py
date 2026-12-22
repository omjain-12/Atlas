from pathlib import Path
import re
from typing import Any, Dict, List
import zipfile

from .agent_state import AgentState, AgentStatus, TaskStepStatus
from .context import MainContextManager
from .llm import MainLLMEngine, MainLLMResponseType
from .planner import MainPlanner
from .tracer import record_event

_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|]+?\.[A-Za-z0-9]{1,8}")
_TEXT_VERIFY_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".log"}


class MainVerifier:

    @staticmethod
    def verify(state: AgentState) -> None:
        if not state.plan:
            state.status = AgentStatus.FAILED
            state.errors.append("Cannot verify completion: execution plan is empty.")
            return

        step_summaries: List[Dict[str, Any]] = []
        for step in state.plan:
            entry: Dict[str, Any] = {
                "id": step.id,
                "agent_type": step.agent_type.value,
                "description": step.description,
                "status": step.status.value,
                "answer": step.answer[:4000],
                "result_summary": step.result_summary[:2000],
                "artifacts": step.produced_artifacts,
            }
            if step.worker_report:
                entry["evidence"] = step.worker_report.evidence[:8]
                if step.worker_report.deliverable_contents:
                    entry["deliverables_preview"] = {
                        k: v[:4000] for k, v in step.worker_report.deliverable_contents.items()
                    }
            step_summaries.append(entry)

        verified_files = MainVerifier._verify_files_on_disk(state)
        prompt = MainContextManager.build_verification_prompt(
            state, step_summaries, verified_files
        )
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.VERIFICATION,
            role="verification",
            token_usage=state.token_usage,
        )

        if response.is_error() or not response.data:
            all_done = all(
                s.status in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}
                for s in state.plan
            )
            has_completed = any(s.status == TaskStepStatus.COMPLETED for s in state.plan)
            if all_done and has_completed:
                state.status = AgentStatus.COMPLETED
                if not state.final_answer:
                    state.final_answer = MainVerifier._fallback_answer(state)
            else:
                state.status = AgentStatus.FAILED
                state.errors.append("Final verification failed and LLM verifier was unavailable.")
            return

        achieved = bool(response.data.get("objective_achieved", False))
        answer = str(response.data.get("answer") or "").strip()
        if achieved:
            state.status = AgentStatus.COMPLETED
            state.final_answer = answer or MainVerifier._fallback_answer(state)
            record_event(
                "VERIFICATION",
                "objective_verified",
                achieved=True,
                evidence=response.data.get("evidence") or [],
            )
            return

        unmet = [str(item) for item in (response.data.get("unmet_conditions") or []) if item]
        reason = f"Verification failed. Unmet: {', '.join(unmet)}" if unmet else "Verification failed."
        record_event("VERIFICATION", "objective_rejected", reason=reason, unmet=unmet)

        new_plan = MainPlanner.replan(state, reason)
        if new_plan is not None:
            state.plan = new_plan
            state.status = AgentStatus.PLANNING
        else:
            state.status = AgentStatus.FAILED
            state.errors.extend(unmet or [reason])

    @staticmethod
    def _verify_files_on_disk(state: AgentState) -> Dict[str, Any]:
        candidates: Dict[str, str] = dict(state.artifact_registry)
        for step in state.plan:
            for text in (step.answer, step.result_summary, step.expected_outcome):
                if not text:
                    continue
                for match in _WIN_PATH_RE.findall(text):
                    candidates.setdefault(f"detected:{Path(match).name}", match)

        results: Dict[str, Any] = {}
        for alias, raw_path in candidates.items():
            try:
                p = Path(raw_path)
                if p.is_file():
                    size = p.stat().st_size
                    ext = p.suffix.lower()
                    entry_info: Dict[str, Any] = {"path": str(p), "exists": True, "bytes": size}
                    if size == 0:
                        entry_info["valid_format"] = False
                        entry_info["error"] = "File is 0 bytes (empty)."
                    elif ext in _TEXT_VERIFY_EXTENSIONS:
                        if size <= 32768:
                            preview = p.read_text(encoding="utf-8", errors="replace")[:2500]
                            entry_info["content_preview"] = preview
                            entry_info["valid_format"] = bool(preview.strip())
                        else:
                            entry_info["valid_format"] = True
                    elif ext == ".xlsx":
                        if not zipfile.is_zipfile(p):
                            entry_info["valid_format"] = False
                            entry_info["error"] = "Invalid .xlsx archive (not a ZIP container)."
                        else:
                            try:
                                import openpyxl

                                wb = openpyxl.load_workbook(str(p), read_only=True, data_only=False)
                                try:
                                    entry_info["valid_format"] = len(wb.sheetnames) > 0
                                    entry_info["sheets"] = list(wb.sheetnames)
                                    entry_info["sheet_rows"] = {
                                        name: wb[name].max_row for name in wb.sheetnames
                                    }
                                finally:
                                    wb.close()
                            except Exception as exc:
                                entry_info["valid_format"] = False
                                entry_info["error"] = f"Corrupt .xlsx workbook: {exc}"
                    elif ext == ".pdf":
                        with p.open("rb") as f:
                            header = f.read(5)
                        is_valid_pdf = size >= 200 and header == b"%PDF-"
                        entry_info["valid_format"] = is_valid_pdf
                        if not is_valid_pdf:
                            entry_info["error"] = f"Invalid PDF file (bytes={size}, header={header!r})."
                    results[alias] = entry_info
                    if alias.startswith("detected:") and size > 0 and entry_info.get("valid_format", True):
                        state.artifact_registry.setdefault(alias.replace("detected:", "file:"), str(p))
                else:
                    results[alias] = {"path": raw_path, "exists": False}
            except OSError:
                continue
        return results

    @staticmethod
    def _fallback_answer(state: AgentState) -> str:
        for step in reversed(state.plan):
            if step.status == TaskStepStatus.COMPLETED:
                if step.answer:
                    return step.answer
                if step.result_summary:
                    return step.result_summary
        return state.compressed_summary or "Task completed."
