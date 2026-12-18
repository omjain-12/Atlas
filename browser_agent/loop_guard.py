from collections import Counter
from typing import List, Optional

from .models import ActionRecord, BrowserObservation


class LoopGuard:
    @staticmethod
    def detect_loop(
        history: List[ActionRecord], observation: Optional[BrowserObservation] = None
    ) -> Optional[str]:
        if len(history) < 3:
            return None

        recent = history[-3:]
        same_action = len(
            {
                (record.tool_call.tool_name, repr(record.tool_call.arguments))
                for record in recent
            }
        ) == 1
        if same_action:
            return (
                "The same action was repeated three times. Change one dimension: "
                "scroll, inspect_accessibility, inspect_editor, keyboard, or screenshot."
            )

        if all(not record.tool_result.success for record in recent):
            return (
                "Three consecutive actions failed. Inspect accessibility/editor/frames "
                "or take a screenshot before retrying."
            )

        if observation and len(history) >= 5:
            recent_pages = [record.page_fingerprint for record in history[-5:]]
            if recent_pages and len(set(recent_pages)) == 1:
                tools = Counter(record.tool_call.tool_name for record in history[-5:])
                if tools.most_common(1)[0][1] >= 3:
                    return (
                        "The page state has not changed after repeated actions. "
                        "Switch interaction level (accessibility, keyboard, or screenshot)."
                    )

        return None
