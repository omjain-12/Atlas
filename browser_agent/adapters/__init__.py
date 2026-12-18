from .base import AdapterRegistry, EditorAdapter
from .code_editors import AceEditorAdapter, CodeMirrorAdapter, MonacoAdapter
from .google_workspace import (
    GoogleDocsAdapter,
    GoogleSheetsAdapter,
    GoogleSlidesAdapter,
)

for _adapter in (
    GoogleDocsAdapter(),
    GoogleSheetsAdapter(),
    GoogleSlidesAdapter(),
    AceEditorAdapter(),
    MonacoAdapter(),
    CodeMirrorAdapter(),
):
    AdapterRegistry.register(_adapter)

__all__ = [
    "AdapterRegistry",
    "EditorAdapter",
    "GoogleDocsAdapter",
    "GoogleSheetsAdapter",
    "GoogleSlidesAdapter",
    "AceEditorAdapter",
    "MonacoAdapter",
    "CodeMirrorAdapter",
]
