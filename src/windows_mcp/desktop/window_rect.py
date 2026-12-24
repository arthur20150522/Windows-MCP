"""Window-level geometry, DPI awareness and relative coordinate helpers."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging

import win32con
import win32gui
import win32process
from thefuzz import fuzz

import windows_mcp.uia as uia

logger = logging.getLogger(__name__)

# DWMWA_EXTENDED_FRAME_BOUNDS returns the visible frame without invisible resize borders.
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
# DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_PROCESS_PER_MONITOR_DPI_AWARE = 2

_dpi_initialized = False


def ensure_per_monitor_dpi_aware() -> bool:
    """Enable Per-Monitor V2 DPI awareness for accurate mixed-DPI coordinates.

    Idempotent and safe to call repeatedly; failures are swallowed so headless
    or mocked environments continue unaffected.
    """
    global _dpi_initialized
    if _dpi_initialized:
        return True
    try:
        user32 = ctypes.windll.user32
        fn = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if fn is not None:
            fn.argtypes = [ctypes.c_void_p]
            fn.restype = wintypes.BOOL
            if fn(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
                _dpi_initialized = True
                return True
    except Exception:
        pass
    try:
        shcore = ctypes.windll.shcore
        fn = getattr(shcore, "SetProcessDpiAwareness", None)
        if fn is not None:
            hr = fn(_PROCESS_PER_MONITOR_DPI_AWARE)
            # S_OK (0) or E_ACCESSDENIED (0x80070005, already set)
            if hr in (0, -2147024891, 0x80070005):
                _dpi_initialized = True
                return True
    except Exception:
        pass
    return False


@dataclass(frozen=True)
class WindowRectInfo:
    """Physical screen bounds and identity metadata for a top-level window."""

    hwnd: int
    title: str
    left: int
    top: int
    right: int
    bottom: int
    process_id: int = 0
    class_name: str = ""

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    def as_list(self) -> list[int]:
        return [self.left, self.top, self.right, self.bottom]

    def to_metadata_dict(self) -> dict[str, object]:
        return {
            "hwnd": self.hwnd,
            "title": self.title,
            "rect": self.as_list(),
            "width": self.width,
            "height": self.height,
            "process_id": self.process_id,
            "class_name": self.class_name,
            "coordinate_space": "window_relative",
        }


def get_foreground_hwnd() -> int:
    """Return the root HWND of the current foreground window, or 0."""
    try:
        hwnd = int(win32gui.GetForegroundWindow() or 0)
        if not hwnd:
            return 0
        root = int(win32gui.GetAncestor(hwnd, win32con.GA_ROOT) or 0)
        return root or hwnd
    except Exception:
        return 0


def get_window_title(hwnd: int) -> str:
    """Return the Win32 title text of *hwnd*, or an empty string."""
    try:
        return str(win32gui.GetWindowText(hwnd) or "")
    except Exception:
        return ""


def get_window_pid(hwnd: int) -> int:
    """Return the owning process ID for *hwnd*, or 0."""
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return int(pid or 0)
    except Exception:
        return 0


def _dwm_extended_frame_bounds(hwnd: int) -> tuple[int, int, int, int] | None:
    """Read DWMWA_EXTENDED_FRAME_BOUNDS in physical pixels, or None."""
    try:
        rect = wintypes.RECT()
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(_DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        pass
    return None


def get_window_rect(hwnd: int) -> WindowRectInfo | None:
    """Return physical bounds for a visible, non-minimized window *hwnd*."""
    ensure_per_monitor_dpi_aware()
    try:
        if not hwnd or not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
            return None
        if win32gui.IsIconic(hwnd):
            return None
        bounds = _dwm_extended_frame_bounds(hwnd)
        if bounds is None:
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            bounds = int(left), int(top), int(right), int(bottom)
        left, top, right, bottom = bounds
        if right <= left or bottom <= top:
            return None
        title = get_window_title(hwnd)
        pid = get_window_pid(hwnd)
        try:
            class_name = str(win32gui.GetClassName(hwnd) or "")
        except Exception:
            class_name = ""
        return WindowRectInfo(
            hwnd=int(hwnd),
            title=title,
            left=left,
            top=top,
            right=right,
            bottom=bottom,
            process_id=pid,
            class_name=class_name,
        )
    except Exception:
        return None


def list_visible_windows() -> list[WindowRectInfo]:
    """Enumerate visible non-minimized top-level windows in Z-order (front first)."""
    ensure_per_monitor_dpi_aware()
    found: list[WindowRectInfo] = []

    def _cb(hwnd: int, _: object) -> bool:
        info = get_window_rect(hwnd)
        if info is not None and info.title.strip():
            # Skip tiny helper/cloaked windows.
            if info.width >= 20 and info.height >= 20:
                found.append(info)
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        logger.debug("EnumWindows failed while listing visible windows", exc_info=True)
    return found


def resolve_window(
    window: str | None = None,
    hwnd: int | str | None = None,
) -> WindowRectInfo:
    """Resolve a target window by explicit *hwnd* or title/alias *window*.

    ``window`` accepts ``"foreground"`` / ``"active"`` for the current
    foreground window, or a full/partial window title (case-insensitive exact,
    substring, then fuzzy match).
    """
    ensure_per_monitor_dpi_aware()
    if hwnd is not None and str(hwnd).strip() != "":
        if isinstance(hwnd, bool):
            raise ValueError("hwnd must be an integer window handle")
        try:
            parsed_hwnd = int(str(hwnd).strip(), 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid hwnd value: {hwnd!r}") from exc
        info = get_window_rect(parsed_hwnd)
        if info is None:
            raise ValueError(
                f"Window hwnd={parsed_hwnd} is not visible, minimized, or no longer exists."
            )
        return info

    if window is None or not str(window).strip():
        raise ValueError("Either window or hwnd must be provided.")

    needle = str(window).strip()
    lowered = needle.casefold()
    if lowered in {"foreground", "active", "current"}:
        fg = get_foreground_hwnd()
        info = get_window_rect(fg) if fg else None
        if info is None:
            raise ValueError("No visible foreground window found.")
        return info

    # Prefer the foreground window when it already matches the requested title.
    fg = get_foreground_hwnd()
    if fg:
        fg_info = get_window_rect(fg)
        if fg_info is not None and lowered in fg_info.title.casefold():
            return fg_info

    windows = list_visible_windows()
    # 1. Exact case-insensitive title match (Z-order priority)
    for info in windows:
        if info.title.strip().casefold() == lowered:
            return info
    # 2. Substring match (Z-order priority)
    for info in windows:
        if lowered in info.title.casefold():
            return info
    # 3. Fuzzy match fallback
    best_info: WindowRectInfo | None = None
    best_score = 0
    for info in windows:
        score = max(
            fuzz.partial_ratio(lowered, info.title.casefold()),
            fuzz.ratio(lowered, info.title.casefold()),
        )
        if score > best_score:
            best_score = score
            best_info = info
    if best_info is not None and best_score >= 75:
        return best_info

    sample = ", ".join(repr(w.title) for w in windows[:8])
    raise ValueError(
        f"Window matching {window!r} not found. Visible windows: {sample or '(none)'}"
    )


def clamp_rect_to_virtual_screen(rect: list[int]) -> list[int]:
    """Clamp [left, top, right, bottom] to the active virtual desktop bounds."""
    vleft, vtop, vwidth, vheight = uia.GetVirtualScreenRect()
    vright = vleft + vwidth
    vbottom = vtop + vheight
    left = max(vleft, min(rect[0], vright - 1))
    top = max(vtop, min(rect[1], vbottom - 1))
    right = max(left + 1, min(rect[2], vright))
    bottom = max(top + 1, min(rect[3], vbottom))
    return [int(left), int(top), int(right), int(bottom)]


def resolve_window_region(
    *,
    window: str | None = None,
    hwnd: int | str | None = None,
    sub_region: list[int] | tuple[int, ...] | None = None,
) -> tuple[list[int], WindowRectInfo]:
    """Resolve a window (and optional window-relative *sub_region*) to screen region [l,t,r,b]."""
    info = resolve_window(window=window, hwnd=hwnd)
    if sub_region is not None:
        if not isinstance(sub_region, (list, tuple)) or len(sub_region) != 4:
            raise ValueError("sub_region must be a list of 4 integers [left, top, right, bottom]")
        sl, st, sr, sb = (int(v) for v in sub_region)
        if sl < 0 or st < 0 or sr <= sl or sb <= st:
            raise ValueError(
                f"sub_region must satisfy 0 <= left < right and 0 <= top < bottom, got {sub_region}"
            )
        if sl >= info.width or st >= info.height:
            raise ValueError(
                f"sub_region {sub_region} starts outside window size ({info.width}x{info.height})"
            )
        raw = [
            info.left + sl,
            info.top + st,
            info.left + min(sr, info.width),
            info.top + min(sb, info.height),
        ]
    else:
        raw = info.as_list()
    clamped = clamp_rect_to_virtual_screen(raw)
    return clamped, info


def resolve_window_point(
    loc: list[int] | tuple[int, int],
    *,
    window: str | None = None,
    hwnd: int | str | None = None,
) -> tuple[list[int], WindowRectInfo | None]:
    """Translate window-relative [rx, ry] into virtual-desktop [x, y] when window/hwnd is set."""
    if window is None and (hwnd is None or str(hwnd).strip() == ""):
        return [int(loc[0]), int(loc[1])], None
    info = resolve_window(window=window, hwnd=hwnd)
    rx, ry = int(loc[0]), int(loc[1])
    return [info.left + rx, info.top + ry], info
