from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from capabilities.runtime_flags import flag_enabled

from ..models import EditorSignal, PageCapability


class EditorAdapter(ABC):
    name: str = ""
    app_type: str = ""
    site_specific: bool = False
    capabilities: tuple[PageCapability, ...] = ()

    @abstractmethod
    def matches(self, page: Any, signals: Optional[EditorSignal] = None) -> bool:
        """Return True when this adapter matches the current page state."""

    def inspect(self, page: Any) -> Dict[str, Any]:
        return {"adapter": self.name, "app_type": self.app_type}

    @abstractmethod
    def focus_editor(self, page: Any) -> Dict[str, Any]:
        """Focus the underlying editor surface."""

    @abstractmethod
    def read_content(self, page: Any, scope: str = "main") -> Dict[str, Any]:
        """Read editor content cleanly for inspection or verification."""

    def verify_change(
        self,
        page: Any,
        expected_text: str,
        before_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        actual = self.read_content(page).get("text", "")
        norm_expected = " ".join(expected_text.split())
        norm_actual = " ".join(actual.split())
        matched = bool(norm_expected) and norm_expected in norm_actual
        if before_text is not None:
            matched = matched and actual != before_text
        return {
            "verified": matched,
            "actual_chars": len(actual),
            "source": self.name,
        }


class AdapterRegistry:
    _adapters: List[EditorAdapter] = []

    @classmethod
    def register(cls, adapter: EditorAdapter) -> None:
        if all(existing.name != adapter.name for existing in cls._adapters):
            cls._adapters.append(adapter)

    @classmethod
    def all(cls) -> List[EditorAdapter]:
        return list(cls._adapters)

    @classmethod
    def get(cls, name: str) -> Optional[EditorAdapter]:
        for adapter in cls._adapters:
            if adapter.name == name:
                return adapter
        return None

    @classmethod
    def match(
        cls, page: Any, signals: Optional[EditorSignal] = None
    ) -> Optional[EditorAdapter]:
        enable_site_adapters = flag_enabled("ATLAS_ENABLE_SITE_ADAPTERS", False)
        for adapter in cls._adapters:
            if getattr(adapter, "site_specific", False) and not enable_site_adapters:
                continue
            try:
                if adapter.matches(page, signals):
                    return adapter
            except Exception:
                continue
        return None
