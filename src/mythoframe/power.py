"""Process-scoped Windows idle-sleep protection for active local computation.

This does not alter the user's power plan, keep the display on, enable away
mode, or override an explicit Sleep/lid-close action. Windows releases the
request handle when the worker process exits. AC power is required for reliable
unattended Modern Standby work; Windows limits requests on battery power.
"""

from __future__ import annotations

import ctypes
import os
import time
import uuid
from typing import Any, Iterable


POWER_REQUEST_SYSTEM_REQUIRED = 1
POWER_REQUEST_EXECUTION_REQUIRED = 3
LOCAL_COMPUTE_PROVIDERS = {
    "local_ollama", "local_bonsai", "local_minimax_h3", "local_preview", "local_renderer",
}
# Never compare persisted uptime samples across a worker restart/reboot. Keep
# accumulated monitored time, but establish a new sample in the new process.
_CLOCK_SESSION = uuid.uuid4().hex


def awake_clock_sample() -> tuple[str, float]:
    """Process-scoped awake clock; Windows monotonic/QPC includes sleep.

    QueryUnbiasedInterruptTime explicitly excludes sleep/hibernation and is not
    affected by wall-clock adjustments. Do not silently substitute QPC if it
    fails: that would reintroduce the false cancellation this clock prevents.
    """
    if os.name != "nt":
        return _CLOCK_SESSION, time.monotonic()
    function = ctypes.WinDLL("kernel32", use_last_error=True).QueryUnbiasedInterruptTime
    function.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]
    function.restype = ctypes.c_int
    ticks = ctypes.c_ulonglong()
    if not function(ctypes.byref(ticks)):
        raise OSError(ctypes.get_last_error(), "Cannot read Windows awake-time clock")
    return _CLOCK_SESSION, ticks.value / 10_000_000


class _DetailedReason(ctypes.Structure):
    _fields_ = [
        ("module", ctypes.c_void_p),
        ("reason_id", ctypes.c_uint32),
        ("string_count", ctypes.c_uint32),
        ("strings", ctypes.POINTER(ctypes.c_wchar_p)),
    ]


class _ReasonUnion(ctypes.Union):
    _fields_ = [("detailed", _DetailedReason), ("simple", ctypes.c_wchar_p)]


class _ReasonContext(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("reason", _ReasonUnion),
    ]


class _WindowsPowerRequest:
    """Balanced System + Execution requests; never Display or AwayMode.

    SetThreadExecutionState alone does not request protection against Modern
    Standby process-lifetime quiescing. ExecutionRequired is process-scoped.
    https://learn.microsoft.com/windows/win32/api/winbase/nf-winbase-powersetrequest
    """

    def __init__(self) -> None:
        self.library = ctypes.WinDLL("kernel32", use_last_error=True)
        self.library.PowerCreateRequest.argtypes = [ctypes.POINTER(_ReasonContext)]
        self.library.PowerCreateRequest.restype = ctypes.c_void_p
        for name in ("PowerSetRequest", "PowerClearRequest"):
            function = getattr(self.library, name)
            function.argtypes = [ctypes.c_void_p, ctypes.c_int]
            function.restype = ctypes.c_int
        self.library.CloseHandle.argtypes = [ctypes.c_void_p]
        self.library.CloseHandle.restype = ctypes.c_int
        context = _ReasonContext(version=0, flags=1)
        context.reason.simple = "MythoFrame 正在本机生成或合成视频 / Local video production"
        self.handle = self.library.PowerCreateRequest(ctypes.byref(context))
        self.types: list[int] = []
        if not self.handle or self.handle == ctypes.c_void_p(-1).value:
            self.handle = None
            raise OSError(ctypes.get_last_error(), "Cannot create Windows power request")
        try:
            for request_type in (
                POWER_REQUEST_SYSTEM_REQUIRED, POWER_REQUEST_EXECUTION_REQUIRED,
            ):
                if not self.library.PowerSetRequest(self.handle, request_type):
                    raise OSError(ctypes.get_last_error(), "Cannot set Windows power request")
                self.types.append(request_type)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self.handle is None:
            return
        # Explicit user sleep can revoke requests. Clearing an already revoked
        # request may fail; closing the handle still releases the entire object.
        for request_type in reversed(self.types):
            self.library.PowerClearRequest(self.handle, request_type)
        self.types.clear()
        if not self.library.CloseHandle(self.handle):
            raise OSError(ctypes.get_last_error(), "Cannot close Windows power request")
        self.handle = None


class IdleSleepGuard:
    """Process-scoped protection held only while runnable local work exists."""

    def __init__(self) -> None:
        self.active = False
        self._request: _WindowsPowerRequest | None = None

    def set_active(self, active: bool) -> None:
        if os.name != "nt":
            return
        if not active and not self.active:
            return
        if active:
            try:
                # User-initiated sleep can revoke requests without closing the
                # handle. Refresh on polling after wake, acquiring the new
                # handle BEFORE releasing the old one (no unprotected gap).
                request = _WindowsPowerRequest()
            except OSError as exc:
                raise RuntimeError(
                    "Windows could not protect active local computation from idle sleep. "
                    "Keep the PC awake and connected to AC power before resuming."
                ) from exc
            if self._request is not None:
                try:
                    self._request.close()
                except BaseException:
                    request.close()
                    raise
            self._request = request
        elif self._request is not None:
            self._request.close()
            self._request = None
        self.active = active

    def close(self) -> None:
        self.set_active(False)


def local_computation_pending(jobs: Iterable[Any]) -> bool:
    rows = list(jobs)
    by_id = {str(job.id): job for job in rows}
    for job in rows:
        if job.provider not in LOCAL_COMPUTE_PROVIDERS:
            continue
        if job.state in {"running", "waiting_external", "collecting"}:
            return True
        if job.state != "queued":
            continue
        dependencies = job.input.get("depends_on_job_ids", [])
        if not dependencies or all(
            str(identifier) in by_id
            and by_id[str(identifier)].state == "succeeded"
            for identifier in dependencies
        ):
            return True
    return False
