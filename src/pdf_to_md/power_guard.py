from __future__ import annotations

import ctypes
import sys
from typing import Callable

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
# Intentionally NOT setting ES_DISPLAY_REQUIRED (0x00000002) so the user's monitor can turn off freely.


def _default_set_execution_state(flags: int) -> int:
    if sys.platform != "win32":
        return 0
    kernel32 = ctypes.windll.kernel32
    fn = kernel32.SetThreadExecutionState
    fn.argtypes = [ctypes.c_uint32]
    fn.restype = ctypes.c_uint32
    return int(fn(flags))


class SystemSleepGuard:
    """Prevents Windows PC system sleep while conversion runs, without blocking monitor power-off."""

    def __init__(
        self,
        enabled: bool = True,
        set_state_fn: Callable[[int], int] | None = None,
    ) -> None:
        self.enabled = enabled
        self._set_state = set_state_fn or _default_set_execution_state
        self._active = False

    def acquire(self) -> bool:
        if not self.enabled or self._active:
            return self._active
        try:
            prev = self._set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            self._active = prev != 0
        except Exception:
            self._active = False
        return self._active

    def release(self) -> None:
        if not self._active:
            return
        try:
            self._set_state(ES_CONTINUOUS)
        except Exception:
            pass
        finally:
            self._active = False

    def __enter__(self) -> SystemSleepGuard:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()
