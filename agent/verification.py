from pathlib import Path
from typing import Any, Dict, List
import zipfile

from capabilities.runtime_flags import flag_enabled

from .agent_state import AgentState, AgentStatus, TaskStepStatus
from .artifact_evidence import file_evidence, get_run_storage, referenced_paths
from .data_contract import compact_browser_contract, semantic_contract_errors
from .context import MainContextManager
from .llm import MainLLMEngine, MainLLMResponseType
from .planner import MainPlanner
from .tracer import record_event
from .worker_adapter import WorkerAdapter

_TEXT_VERIFY_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".log"}


class MainVerifier:

    @staticmethod
    def verify(state: AgentState) -> None:
        if not state.plan:
            state.status = AgentStatus.FAILED
            state.errors.append("Cannot verify completion: execution plan is empty.")
            return

        proportional = flag_enabled("ATLAS_PROPORTIONAL_VERIFY_ENABLED", True)
        step_summaries: List[Dict[str, Any]] = []
        for step in state.plan:
            entry: Dict[str, Any] = {
                "id": step.id,
                "agent_type": step.agent_type.value,
                "description": step.description,
                "status": step.status.value,
                "answer": step.answer[:1600] if proportional else step.answer[:4000],
                "result_summary": step.result_summary[:800] if proportional else step.result_summary[:2000],
                "artifacts": step.produced_artifacts,
            }
            if step.worker_report:
                entry["evidence"] = step.worker_report.evidence[: (4 if proportional else 8)]
                meta = getattr(step.worker_report, "metadata", None) or {}
                if proportional and isinstance(meta, dict):
                    if meta.get("coverage_summary"):
                        entry["coverage_summary"] = meta["coverage_summary"]
                    if isinstance(meta.get("action_outcomes"), list) and meta["action_outcomes"]:
                        entry["action_outcomes_count"] = len(meta["action_outcomes"])
                if step.worker_report.deliverable_contents:
                    limit = 2500 if proportional else 4000
                    entry["deliverables_preview"] = {
                        k: compact_browser_contract(v, max_chars=limit) if k == "browser_result.json" else v[:limit]
                        for k, v in step.worker_report.deliverable_contents.items()
                    }
            step_summaries.append(entry)

        verified_files = MainVerifier._verify_files_on_disk(state)
        task_mem_info = WorkerAdapter.commit_explicit_task_memory_if_requested(state)
        if task_mem_info is not None:
            verified_files["__memory_persistence__"] = task_mem_info
        contract_errors = semantic_contract_errors(state)
        contract_errors.extend(MainVerifier._verify_memory_contract(state))
        contract_errors = list(dict.fromkeys(contract_errors))
        if proportional:
            for alias, info in verified_files.items():
                if not isinstance(info, dict):
                    continue
                if info.get("mojibake_detected"):
                    contract_errors.append(f"Encoding mojibake detected in artifact '{alias}'.")
                for ferr in info.get("formula_errors") or []:
                    contract_errors.append(f"Spreadsheet formula error in '{alias}': {ferr}")
        verified_files["__semantic_contract__"] = {
            "valid_format": not contract_errors,
            "errors": contract_errors,
        }
        if contract_errors:
            reason = "Semantic accuracy contract failed: " + "; ".join(contract_errors)
            state.status = AgentStatus.FAILED
            state.errors.extend(item for item in contract_errors if item not in state.errors)
            record_event("VERIFICATION", "objective_rejected", reason=reason, unmet=contract_errors)
            return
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
            state.status = AgentStatus.FAILED
            state.errors.append(f"Final verification unavailable: {response.reason or 'invalid response'}")
            return

        achieved = bool(response.data.get("objective_achieved", False))
        answer = str(response.data.get("answer") or "").strip()
        if achieved:
            state.status = AgentStatus.COMPLETED
            state.final_answer = answer or MainVerifier._fallback_answer(state)
            state.errors.clear()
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

        WorkerAdapter.refresh_memory_bundle(state)
        new_plan = MainPlanner.replan(state, reason)
        if state.pending_human_request is not None:
            state.plan = new_plan if new_plan is not None else state.plan
            state.status = AgentStatus.WAITING_FOR_HUMAN
        elif new_plan is not None:
            state.plan = new_plan
            state.status = AgentStatus.PLANNING
        else:
            state.status = AgentStatus.FAILED
            state.errors.extend(unmet or [reason])

    @staticmethod
    def _verify_files_on_disk(state: AgentState) -> Dict[str, Any]:
        candidates: Dict[str, str] = dict(state.artifact_registry)
        storage = get_run_storage(state)
        referenced = [state.task.objective, *state.task.requirements, *state.task.constraints]
        for step in state.plan:
            referenced.extend((step.description, step.answer, step.result_summary, step.expected_outcome))
            referenced.extend(step.instructions)
            referenced.extend(step.constraints)
        prose_candidates = referenced_paths(referenced, [state.run_dir])
        if storage is not None:
            for _, cand_path in prose_candidates.items():
                storage.record_candidate("verification", cand_path, "model_prose")
        candidates.update(prose_candidates)

        results: Dict[str, Any] = {}
        for alias, raw_path in candidates.items():
            try:
                p = Path(raw_path)
                if p.is_file():
                    size = p.stat().st_size
                    ext = p.suffix.lower()
                    entry_info: Dict[str, Any] = file_evidence(str(p))
                    if alias in state.artifact_metadata and isinstance(state.artifact_metadata[alias], dict):
                        meta = state.artifact_metadata[alias]
                        for k in ("artifact_id", "version", "execution_status", "evidence_completeness", "table_meta"):
                            if k in meta:
                                entry_info.setdefault(k, meta[k])
                    if size == 0:
                        entry_info["valid_format"] = False
                        entry_info["error"] = "File is 0 bytes (empty)."
                    elif ext in _TEXT_VERIFY_EXTENSIONS:
                        if size <= 32768:
                            preview = entry_info.get("content_preview", "")
                            entry_info["content_preview"] = preview
                            if ext in {".csv", ".json"} and entry_info.get("valid_format") is False:
                                entry_info["valid_format"] = False
                            else:
                                entry_info["valid_format"] = bool(preview.strip())
                        else:
                            if ext in {".csv", ".json"} and entry_info.get("valid_format") is False:
                                entry_info["valid_format"] = False
                            else:
                                entry_info["valid_format"] = bool(entry_info.get("content_preview", "").strip())
                            entry_info["preview_truncated"] = True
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
                        state.artifact_registry.setdefault(f"file:{p}", str(p))
                    state.artifact_metadata[alias] = entry_info
                else:
                    results[alias] = {"path": raw_path, "exists": False}
            except OSError as exc:
                results[alias] = {"path": raw_path, "exists": False, "error": str(exc)}
        return results

    @staticmethod
    def _verify_memory_contract(state: AgentState) -> List[str]:
        errors: List[str] = []
        svc = getattr(state, "memory_service", None)
        principal = getattr(state, "memory_principal", None)
        obj_low = (state.task.objective or "").casefold()
        draft_only = (
            "draft" in obj_low
            and any(
                cue in obj_low
                for cue in ("don't send", "do not send", "without sending", "only save as draft", "draft only")
            )
        )

        if svc is not None and principal is not None:
            from .worker_adapter import WorkerAdapter

            for step in state.plan:
                if step.status == TaskStepStatus.COMPLETED and step.memory_grant_id:
                    try:
                        WorkerAdapter.revalidate_step_memory_grant(step, state)
                    except Exception as exc:
                        errors.append(
                            f"Memory grant verification failed for step {step.id} ({step.memory_grant_id}): {exc}"
                        )

        if draft_only:
            for step in state.plan:
                if step.status != TaskStepStatus.COMPLETED:
                    continue
                rep = step.worker_report
                if rep is None:
                    continue
                haystack = " ".join(
                    [
                        rep.summary or "",
                        rep.answer or "",
                        *[str(e) for e in (rep.evidence or [])],
                    ]
                ).casefold()
                if any(
                    bad in haystack
                    for bad in ("message sent", "email sent", "successfully sent email", "clicked send")
                ):
                    errors.append(
                        f"Draft-only safety violation in step {step.id}: worker reported sending instead of saving draft only."
                    )
        return errors

    @staticmethod
    def _fallback_answer(state: AgentState) -> str:
        for step in reversed(state.plan):
            if step.status == TaskStepStatus.COMPLETED:
                if step.answer:
                    return step.answer
                if step.result_summary:
                    return step.result_summary
        return state.compressed_summary or "Task completed."
