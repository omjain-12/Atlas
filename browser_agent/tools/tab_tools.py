from ..models import InteractionMethod, RiskLevel
from .base import action


class TabTools:
    def __init__(self, runtime):
        self.runtime = runtime

    @action(mutating=False, interaction_method=InteractionMethod.INSPECTION)
    def list_tabs(self):
        """List tabs with stable IDs, title, URL, and active status."""
        return {"tabs": self.runtime.tab_refs()}

    def _index(self, tab_id: str) -> int:
        page = self.runtime.tabs.get(tab_id)
        pages = self.runtime.session.get_pages()
        if page not in pages or page.is_closed():
            raise ValueError("Unknown or closed tab ID. Call list_tabs.")
        return pages.index(page)

    @action(ends_batch=True, interaction_method=InteractionMethod.NAVIGATION)
    def switch_tab(self, tab_id: str):
        """Switch to a stable tab ID from list_tabs or the current observation."""
        self.runtime.session.switch_tab(self._index(tab_id))
        return {"tab_id": tab_id, "url": self.runtime.session.get_active_page().url}

    @action(
        ends_batch=True,
        risk_level=RiskLevel.MEDIUM,
        interaction_method=InteractionMethod.NAVIGATION,
    )
    def close_tab(self, tab_id: str, force: bool = False):
        """Close a stable tab ID. Protects the last tab and active working tabs unless forced."""
        pages = self.runtime.session.get_pages()
        idx = self._index(tab_id)
        if len(pages) <= 1:
            raise ValueError("Cannot close the last remaining browser tab.")
        if tab_id in self.runtime.protected_tabs and not force:
            raise ValueError(
                "Tab is a protected working tab; pass force=True to close it explicitly."
            )
        self.runtime.session.close_tab(idx)
        return {"closed": tab_id}
