from collections import Counter
import json
from typing import List, Optional

from .models import ActionRecord, BrowserObservation


class LoopGuard:
    READ_ONLY_TOOLS = {
        "read_page_content",
        "search_page",
        "inspect_accessibility",
        "inspect_editor",
        "find_elements",
        "get_dropdown_options",
    }

    @staticmethod
    def _action_key(record: ActionRecord) -> tuple:
        args = {
            k: v
            for k, v in (record.tool_call.arguments or {}).items()
            if k not in {"observation_id", "screenshot_id"}
        }
        return (record.tool_call.tool_name, json.dumps(args, sort_keys=True, default=str))

    @staticmethod
    def _error_text(record: ActionRecord) -> str:
        err = getattr(record.tool_result, "error", None)
        if err is None:
            return ""
        return str(getattr(err, "message", "") or err)

    @staticmethod
    def repeated_failure_count(history: List[ActionRecord], window: int = 8) -> int:
        """Count how many times the latest failed action key has failed in the recent window."""
        if not history or history[-1].tool_result.success:
            return 0
        target_key = LoopGuard._action_key(history[-1])
        return sum(
            1
            for record in history[-window:]
            if not record.tool_result.success
            and LoopGuard._action_key(record) == target_key
        )

    @staticmethod
    def _used_screenshot(records: List[ActionRecord]) -> bool:
        for record in records:
            if record.tool_call.tool_name == "screenshot":
                return True
            args = record.tool_call.arguments or {}
            if "screenshot_id" in args:
                return True
        return False

    @staticmethod
    def detect_loop(
        history: List[ActionRecord], observation: Optional[BrowserObservation] = None
    ) -> Optional[str]:
        if not history:
            return None

        recent3 = history[-3:]
        if any("intercepts pointer events" in LoopGuard._error_text(r) for r in recent3):
            return (
                "A modal or overlay is intercepting pointer clicks. "
                "Press Escape (send_keys 'Escape') or click its Close button before retrying underlying elements."
            )

        if len(history) >= 2:
            latest = history[-1]
            prev = history[-2]
            latest_key = LoopGuard._action_key(latest)
            prev_key = LoopGuard._action_key(prev)
            if (
                not latest.tool_result.success
                and not prev.tool_result.success
                and latest_key == prev_key
            ):
                err_text = LoopGuard._error_text(latest)
                err_lower = err_text.lower()
                if "outside the viewport" in err_lower or "coordinates" in err_lower:
                    return (
                        f"Repeated invalid coordinate action ({latest.tool_call.tool_name}) failed twice: "
                        f"{err_text[:200]} Do NOT repeat those coordinates — use element_ref+observation_id, "
                        "adjust x/y inside the viewport bounds, or pass normalized=true for 0..1000 coordinates."
                    )
                return (
                    f"Repeated failed action ({latest.tool_call.tool_name}) with the same parameters "
                    f"failed twice ({err_text[:180] or 'tool error'}). Do NOT retry the same call — "
                    "change the parameters, inspect state, or switch to a different tool."
                )

            if (
                latest.tool_result.success
                and prev.tool_result.success
                and latest.tool_call.tool_name in LoopGuard.READ_ONLY_TOOLS
                and latest_key == prev_key
                and latest.page_fingerprint == prev.page_fingerprint
            ):
                if latest.tool_call.tool_name == "read_page_content":
                    return (
                        "You already called read_page_content with these exact parameters and the page content "
                        "did not change. Use a different start offset (next_start), section=..., "
                        "search_page(pattern=...), or interact with the next element instead of re-reading from the same offset."
                    )
                return (
                    f"You already ran {latest.tool_call.tool_name} with these exact parameters on this unchanged page. "
                    "Use a different query/scope or move on to the next action."
                )

        if len(history) >= 3:
            latest = history[-1]
            if (
                latest.tool_result.success
                and latest.tool_call.tool_name == "read_page_content"
            ):
                latest_key = LoopGuard._action_key(latest)
                same_reads = [
                    r
                    for r in history[-4:]
                    if r.tool_result.success
                    and r.tool_call.tool_name == "read_page_content"
                    and LoopGuard._action_key(r) == latest_key
                    and r.page_fingerprint == latest.page_fingerprint
                ]
                if len(same_reads) >= 2:
                    return (
                        "Repeated read_page_content with the same offset/parameters returned unchanged page content "
                        "(even after scrolling). Use next_start, section=..., search_page(pattern=...), or interact "
                        "with a specific element instead of re-reading from the same offset."
                    )

        if (
            sum(1 for r in history[-4:] if r.tool_call.tool_name == "right_click") >= 2
            and len({r.page_fingerprint for r in history[-4:]}) <= 2
        ):
            return (
                "Repeated right_click is not changing the page. Native browser context menus cannot be seen or clicked — "
                "use download_url or find_elements/evaluate instead."
            )

        if len(history) < 3:
            return None

        if len({LoopGuard._action_key(record) for record in recent3}) == 1:
            if LoopGuard._used_screenshot(recent3):
                return (
                    "The same action was repeated three times. Change strategy: "
                    "try Escape/keyboard, find_elements/evaluate, or navigate instead of repeating the click/screenshot."
                )
            return (
                "The same action was repeated three times. Change one dimension: "
                "scroll, inspect_accessibility, inspect_editor, keyboard, or screenshot."
            )

        if all(not record.tool_result.success for record in recent3):
            return (
                "Three consecutive actions failed. Inspect accessibility/editor/frames "
                "or take a screenshot before retrying."
            )

        if observation and len(history) >= 4:
            recent4 = history[-4:]
            fps4 = [record.page_fingerprint for record in recent4]
            keys4 = [LoopGuard._action_key(record) for record in recent4]
            is_ping_pong = (
                len(set(fps4)) <= 2
                and keys4[0] == keys4[2]
                and keys4[1] == keys4[3]
                and keys4[0] != keys4[1]
            )
            if is_ping_pong:
                if LoopGuard._used_screenshot(recent4):
                    return (
                        "Alternating actions are not changing the page. Close any blocking modal "
                        "(send_keys 'Escape') or switch to evaluate/find_elements/navigate instead of retrying clicks or screenshots."
                    )
                return (
                    "Alternating actions are not changing the page. Try closing any overlay "
                    "(send_keys 'Escape'), inspect_accessibility, or a different tool."
                )

        if observation and len(history) >= 5:
            recent5 = history[-5:]
            recent_pages = [record.page_fingerprint for record in recent5]
            if recent_pages and len(set(recent_pages)) == 1:
                tools = Counter(record.tool_call.tool_name for record in recent5)
                if tools.most_common(1)[0][1] >= 3:
                    if LoopGuard._used_screenshot(recent5):
                        return (
                            "The page state has not changed after repeated actions. "
                            "Do not take another screenshot/click loop — try Escape, inspect_accessibility, evaluate, or navigate."
                        )
                    return (
                        "The page state has not changed after repeated actions. "
                        "Switch interaction level (accessibility, keyboard, or screenshot)."
                    )

        return None
