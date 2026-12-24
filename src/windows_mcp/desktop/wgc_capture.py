"""Resident Windows Graphics Capture (WGC) frame buffer pool.

Keeps a low-FPS in-memory single-frame ring buffer per active monitor while
desktop automation is running, and automatically stops capture sessions after
an idle timeout (default 30 s) so idle CPU usage drops to zero.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import threading
import time
from typing import Any

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

_DEFAULT_WGC_IDLE_SECONDS = 30.0
_DEFAULT_WGC_FPS = 10.0
_FIRST_FRAME_TIMEOUT_SECONDS = 2.0
_FRESH_FRAME_WAIT_SECONDS = 0.12
_STALE_AGE_SECONDS = 0.08
_WIN11_MIN_BUILD = 22000


def is_win11_or_newer() -> bool:
    """Return True on Windows 11 (build >= 22000), where WGC supports draw_border=False."""
    try:
        ver = sys.getwindowsversion()
        return int(ver.major) > 10 or (int(ver.major) == 10 and int(ver.build) >= _WIN11_MIN_BUILD)
    except Exception:
        return False


def get_wgc_idle_seconds() -> float:
    raw = os.getenv("WINDOWS_MCP_WGC_IDLE_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_WGC_IDLE_SECONDS
    try:
        val = float(raw)
    except ValueError:
        return _DEFAULT_WGC_IDLE_SECONDS
    if math.isfinite(val) and 1.0 <= val <= threading.TIMEOUT_MAX:
        return val
    return _DEFAULT_WGC_IDLE_SECONDS


def get_wgc_target_fps() -> float:
    raw = os.getenv("WINDOWS_MCP_WGC_FPS", "").strip()
    if not raw:
        return _DEFAULT_WGC_FPS
    try:
        val = float(raw)
    except ValueError:
        return _DEFAULT_WGC_FPS
    if math.isfinite(val) and 1.0 <= val <= 60.0:
        return val
    return _DEFAULT_WGC_FPS


def allow_wgc_border() -> bool:
    val = os.getenv("WINDOWS_MCP_WGC_ALLOW_BORDER", "").strip().lower()
    return val in {"1", "true", "yes", "on"}


def bgra_to_rgb_image(bgra: np.ndarray, crop_box: tuple[int, int, int, int] | None = None) -> Image.Image:
    """Convert an HxWx4 BGRA numpy array (optionally cropped) into a PIL RGB Image."""
    if crop_box is not None:
        left, top, right, bottom = crop_box
        sub = bgra[top:bottom, left:right]
    else:
        sub = bgra
    h, w = sub.shape[:2]
    if w <= 0 or h <= 0:
        raise RuntimeError(f"Empty WGC crop region: {w}x{h}")
    if sub.ndim == 3 and sub.shape[2] == 4:
        contig = np.ascontiguousarray(sub)
        return Image.frombuffer("RGB", (w, h), contig, "raw", "BGRX", 0, 1).copy()
    if sub.ndim == 3 and sub.shape[2] == 3:
        contig = np.ascontiguousarray(sub)
        return Image.frombuffer("RGB", (w, h), contig, "raw", "BGR", 0, 1).copy()
    raise RuntimeError(f"Unsupported WGC frame shape: {sub.shape}")


class _WgcMonitorSession:
    """Manages one free-threaded WGC capture session for a single 1-based monitor index."""

    def __init__(
        self,
        module: Any,
        monitor_index: int,
        *,
        draw_border: bool | None = False,
        target_fps: float = _DEFAULT_WGC_FPS,
    ) -> None:
        self._module = module
        self.monitor_index = monitor_index
        self._draw_border = draw_border
        self._min_interval = 1.0 / max(1.0, target_fps)
        self._cond = threading.Condition()
        self._control: Any = None
        self._latest_bgra: np.ndarray | None = None
        self._latest_seq: int = 0
        self._latest_ts: float = 0.0
        self._last_copy_ts: float = 0.0
        self._refresh_requested: bool = True
        self._closed: bool = False
        self._error: Exception | None = None

    def start(self) -> None:
        with self._cond:
            if self._control is not None and not self._closed:
                return
            self._closed = False
            self._error = None
            self._latest_bgra = None
            self._latest_seq = 0
            self._latest_ts = 0.0
            self._last_copy_ts = 0.0
            self._refresh_requested = True

        cap = self._module.WindowsCapture(
            cursor_capture=False,
            draw_border=self._draw_border,
            monitor_index=self.monitor_index,
        )

        @cap.event
        def on_frame_arrived(frame: Any, _capture_control: Any) -> None:
            now = time.monotonic()
            with self._cond:
                if self._closed:
                    return
                if not self._refresh_requested and (now - self._last_copy_ts) < self._min_interval:
                    return
                try:
                    copied = np.array(frame.frame_buffer, copy=True)
                except Exception as exc:
                    self._error = exc
                    self._cond.notify_all()
                    return
                self._latest_bgra = copied
                self._latest_seq += 1
                self._latest_ts = now
                self._last_copy_ts = now
                self._refresh_requested = False
                self._cond.notify_all()

        @cap.event
        def on_closed() -> None:
            with self._cond:
                self._closed = True
                self._control = None
                self._cond.notify_all()

        ctrl = cap.start_free_threaded()
        with self._cond:
            self._control = ctrl

    def stop(self) -> None:
        with self._cond:
            ctrl = self._control
            self._control = None
            self._closed = True
            self._latest_bgra = None
            self._cond.notify_all()
        if ctrl is not None:
            try:
                ctrl.stop()
            except Exception:
                logger.debug("Failed to stop WGC monitor %s", self.monitor_index, exc_info=True)

    @property
    def is_running(self) -> bool:
        with self._cond:
            return self._control is not None and not self._closed

    def grab(
        self,
        crop_box: tuple[int, int, int, int] | None = None,
        *,
        expected_size: tuple[int, int] | None = None,
        prefer_fresh: bool = False,
        first_frame_timeout: float = _FIRST_FRAME_TIMEOUT_SECONDS,
        fresh_wait: float = _FRESH_FRAME_WAIT_SECONDS,
    ) -> Image.Image:
        started_now = False
        if not self.is_running:
            self.start()
            started_now = True

        with self._cond:
            if self._latest_bgra is None:
                deadline = time.monotonic() + first_frame_timeout
                while self._latest_bgra is None and not self._closed and self._error is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=remaining)
            elif not started_now and (
                prefer_fresh or (time.monotonic() - self._latest_ts) >= _STALE_AGE_SECONDS
            ):
                base_seq = self._latest_seq
                self._refresh_requested = True
                deadline = time.monotonic() + fresh_wait
                while self._latest_seq == base_seq and not self._closed and self._error is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=remaining)

            if self._error is not None:
                err = self._error
                self._error = None
                raise RuntimeError(f"WGC frame callback failed: {err}") from err
            buf = self._latest_bgra

        if buf is None:
            self.stop()
            raise RuntimeError(f"WGC monitor {self.monitor_index} timed out waiting for frame")

        frame_h, frame_w = buf.shape[:2]
        if expected_size is not None and (frame_w, frame_h) != expected_size:
            raise RuntimeError(
                f"WGC monitor {self.monitor_index} size mismatch: "
                f"got {frame_w}x{frame_h}, expected {expected_size[0]}x{expected_size[1]}"
            )
        return bgra_to_rgb_image(buf, crop_box)


class WgcCapturePool:
    """Manages lazy-started resident WGC monitor streams with idle auto-stop."""

    def __init__(self, *, idle_seconds: float | None = None, target_fps: float | None = None) -> None:
        self._sessions: dict[int, _WgcMonitorSession] = {}
        self._last_used: dict[int, float] = {}
        self._last_fg_sig: dict[int, object] = {}
        self._lock = threading.RLock()
        self._clock = time.monotonic
        self._idle_seconds = idle_seconds
        self._target_fps = target_fps
        self._expiry_timer: threading.Timer | None = None

    def _effective_idle(self) -> float:
        return self._idle_seconds if self._idle_seconds is not None else get_wgc_idle_seconds()

    def _effective_fps(self) -> float:
        return self._target_fps if self._target_fps is not None else get_wgc_target_fps()

    def grab_monitor(
        self,
        module: Any,
        monitor_index: int,
        crop_box: tuple[int, int, int, int] | None = None,
        *,
        expected_size: tuple[int, int] | None = None,
        fg_sig: object = None,
    ) -> Image.Image:
        with self._lock:
            now = self._clock()
            session = self._sessions.get(monitor_index)
            if session is None:
                draw_border: bool | None = False if is_win11_or_newer() else None
                session = _WgcMonitorSession(
                    module,
                    monitor_index,
                    draw_border=draw_border,
                    target_fps=self._effective_fps(),
                )
                self._sessions[monitor_index] = session
            prev_fg = self._last_fg_sig.get(monitor_index)
            prefer_fresh = fg_sig is not None and prev_fg is not None and prev_fg != fg_sig
            self._last_used[monitor_index] = now
            try:
                image = session.grab(
                    crop_box,
                    expected_size=expected_size,
                    prefer_fresh=prefer_fresh,
                )
            except Exception:
                self._release_session_locked(monitor_index)
                raise
            self._last_fg_sig[monitor_index] = fg_sig
            self._last_used[monitor_index] = self._clock()
            self._schedule_expiry_locked()
            return image

    def _release_session_locked(self, monitor_index: int) -> None:
        self._last_used.pop(monitor_index, None)
        self._last_fg_sig.pop(monitor_index, None)
        session = self._sessions.pop(monitor_index, None)
        if session is not None:
            session.stop()

    def release_expired(self) -> None:
        with self._lock:
            now = self._clock()
            ttl = self._effective_idle()
            for idx, used in list(self._last_used.items()):
                if now - used >= ttl:
                    self._release_session_locked(idx)

    def _schedule_expiry_locked(self) -> None:
        if self._expiry_timer is not None or not self._last_used:
            return
        oldest = min(self._last_used.values())
        delay = max(0.05, oldest + self._effective_idle() - self._clock())
        timer = threading.Timer(delay, self._on_expiry_timer)
        timer.daemon = True
        self._expiry_timer = timer
        timer.start()

    def _on_expiry_timer(self) -> None:
        with self._lock:
            self._expiry_timer = None
            self.release_expired()
            self._schedule_expiry_locked()

    def shutdown(self) -> None:
        with self._lock:
            if self._expiry_timer is not None:
                self._expiry_timer.cancel()
                self._expiry_timer = None
            for idx in list(self._sessions):
                self._release_session_locked(idx)
            self._last_used.clear()
            self._last_fg_sig.clear()
