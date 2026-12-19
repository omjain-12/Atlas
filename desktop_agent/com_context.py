from contextlib import contextmanager
import sys
from typing import Iterator

_RPC_E_CHANGED_MODE = -2147417850


@contextmanager
def com_initialized() -> Iterator[None]:
    """Initialize Windows COM on the current thread for UIAutomation calls."""
    if sys.platform != "win32":
        yield
        return

    try:
        import comtypes
    except ImportError:
        yield
        return

    should_uninitialize = False
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        should_uninitialize = True
    except OSError as exc:
        if getattr(exc, "winerror", None) != _RPC_E_CHANGED_MODE:
            raise

    try:
        yield
    finally:
        if should_uninitialize:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass
