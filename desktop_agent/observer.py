from typing import Optional
import os
import hashlib
from pathlib import Path
from .models import Observation, ObservationScope, DesktopAgentState, WindowRef, UIState

from .tools.observation import ObservationTools
from .tracer import record_event


class ObservationManager:
    def __init__(self):
        self.current_observation: Optional[Observation] = None
        self.is_stale: bool = True

    def acquire(
        self, scope: ObservationScope = ObservationScope.UI_TREE
    ) -> Observation:
        obs_tools = ObservationTools()

        if scope == ObservationScope.WINDOW_LIST:
            windows = obs_tools.list_all_windows()
            active = obs_tools.get_active_window_info()
            observation = Observation(scope=scope, active_window=active, windows=windows)

        elif scope == ObservationScope.UI_TREE:
            tree = obs_tools.get_ui_tree()
            observation = Observation(
                scope=scope,
                active_window=tree.active_window,
                windows=tree.windows,
                ui_tree=tree,
            )

        elif scope == ObservationScope.SCREENSHOT:
            path = obs_tools.get_screenshot()
            tree = obs_tools.get_ui_tree()
            observation = Observation(
                scope=scope,
                active_window=tree.active_window,
                windows=tree.windows,
                ui_tree=tree,
                screenshot_path=path,
            )

        else:  # FULL or others
            active = obs_tools.get_active_window_info()
            observation = Observation(scope=scope, active_window=active)

        record_event(
            "OBSERVATION",
            "observation_acquired",
            scope=scope,
            observation=observation,
        )
        return observation

    def refresh_if_stale(
        self,
        state: DesktopAgentState,
        scope: ObservationScope = ObservationScope.UI_TREE,
    ):
        if self.is_stale:
            obs = self.acquire(scope)
            if self.current_observation and self.fingerprint(self.current_observation) == self.fingerprint(obs):
                state.no_progress_steps += 1
            else:
                state.no_progress_steps = 0
            state.current_observation = obs
            self.current_observation = obs
            self.is_stale = False

    def mark_stale(self):
        self.is_stale = True

    @staticmethod
    def fingerprint(observation: Optional[Observation]) -> tuple:
        if not observation:
            return ()
        active = observation.active_window
        tree = observation.ui_tree.tree if observation.ui_tree else []
        image_digest = None
        if observation.screenshot_path:
            try:
                image_digest = hashlib.sha256(Path(observation.screenshot_path).read_bytes()).hexdigest()
            except OSError:
                pass
        return (
            image_digest,
            active.hwnd if active else None,
            active.title if active else None,
            tuple(
                (
                    element.ref.name,
                    element.ref.automation_id,
                    element.is_enabled,
                    element.is_focused,
                    element.value,
                )
                for element in tree
                if element.ref.name or element.ref.automation_id
            ),
        )

    def determine_required_scope(self, state: DesktopAgentState) -> ObservationScope:
        if state.vision_active and os.environ.get("DESKTOP_AGENT_VISION_MODEL"):
            return ObservationScope.SCREENSHOT
        if not state.trajectory:
            return ObservationScope.UI_TREE

        current_milestone = None
        for m in state.trajectory.milestones:
            if m.milestone_id == state.current_milestone_id:
                current_milestone = m
                break

        if not current_milestone:
            return ObservationScope.UI_TREE

        desc = current_milestone.description.lower()
        if "window" in desc:
            return ObservationScope.WINDOW_LIST
        if "visual" in desc or "screenshot" in desc:
            return ObservationScope.SCREENSHOT

        return ObservationScope.UI_TREE
