"""Unit tests covering Modules A/B/C/D desktop optimization improvements."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastmcp.exceptions import ToolError
from PIL import Image

from windows_mcp.desktop import screenshot, service, wgc_capture, window_rect
from windows_mcp.desktop.control import ControlBlocked
from windows_mcp.desktop.service import Desktop
from windows_mcp.desktop.views import DesktopState, Size
from windows_mcp.infrastructure.config import ControlConfig, load_config, write_config
from windows_mcp.tools import batch as batch_tool_mod
from windows_mcp.tools import input as input_tool_mod
from windows_mcp.tools._snapshot_helpers import build_snapshot_response, capture_desktop_state
from windows_mcp.tools.control_notifications import ControlNotifier, ControlToolGate
from windows_mcp.tree.views import BoundingBox, TreeElementNode, TreeState
from windows_mcp.uia import Rect


# ---------------------------------------------------------------------------
# Module A: Window 1:1 capture, relative coords & Swing read-back guard
# ---------------------------------------------------------------------------


def test_window_rect_sub_region_and_dual_monitor_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Window on vertical secondary monitor with negative Y offset resolves accurately."""
    win = window_rect.WindowRectInfo(
        hwnd=1001,
        title="Settings - HYKB",
        left=1920,
        top=-60,
        right=3000,
        bottom=1860,
        process_id=4321,
        class_name="SunAwtDialog",
    )
    monkeypatch.setattr(window_rect, "resolve_window", lambda window=None, hwnd=None: win)
    monkeypatch.setattr(window_rect.uia, "GetVirtualScreenRect", lambda: (0, -60, 3000, 1920))

    region, info = window_rect.resolve_window_region(window="Settings", sub_region=[100, 50, 500, 350])
    assert info.hwnd == 1001
    assert region == [2020, -10, 2420, 290]

    abs_pt, pt_info = window_rect.resolve_window_point([120, 80], window="Settings")
    assert pt_info == win
    assert abs_pt == [2040, 20]


def test_capture_desktop_state_window_metadata_and_jpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    win = window_rect.WindowRectInfo(
        hwnd=2002,
        title="Android Studio - HYKB",
        left=100,
        top=50,
        right=1300,
        bottom=850,
        process_id=999,
    )
    monkeypatch.setattr(
        "windows_mcp.tools._snapshot_helpers.resolve_window_region",
        lambda window=None, hwnd=None, sub_region=None: ([100, 50, 1300, 850], win),
    )
    monkeypatch.setenv("WINDOWS_MCP_SCREENSHOT_FORMAT", "jpeg")

    fake_desktop = MagicMock()
    box = BoundingBox(left=100, top=50, right=1300, bottom=850, width=1200, height=800)
    fake_state = DesktopState(
        active_desktop={"id": "1", "name": "Desktop 1"},
        all_desktops=[{"id": "1", "name": "Desktop 1"}],
        active_window=None,
        windows=[],
        screenshot=Image.new("RGB", (1200, 800), (40, 80, 120)),
        cursor_position=(200, 150),
        screenshot_original_size=Size(1200, 800),
        screenshot_scale=1.0,
        screenshot_region=box,
        screenshot_backend="wgc",
        screenshot_window=win.to_metadata_dict(),
        tree_state=TreeState(
            status=True,
            root_node=TreeElementNode(
                name="Desktop",
                control_type="PaneControl",
                bounding_box=box,
                center=box.get_center(),
                window_name="Desktop",
                metadata={},
            ),
        ),
    )
    fake_desktop.get_state.return_value = fake_state

    res = capture_desktop_state(
        fake_desktop,
        use_vision=True,
        use_dom=False,
        use_annotation=False,
        use_ui_tree=False,
        width_reference_line=None,
        height_reference_line=None,
        display=None,
        region=None,
        window="Android Studio",
        tool_name="Screenshot tool",
    )
    assert res["screenshot_format"] == "jpeg"
    assert res["screenshot_bytes"][:2] == b"\xff\xd8"

    parts = build_snapshot_response(res, include_ui_details=False)
    assert "Target Window: 'Android Studio - HYKB'" in parts[0]
    assert "Coordinate Space: window_relative" in parts[0]
    assert "Screenshot Backend: wgc" in parts[0]


def test_swing_foreign_process_uia_readback_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """When UIA reports focus in a background process (WeCom/doc), Swing Type must not raise."""
    desktop = object.__new__(Desktop)
    foreign_ctrl = SimpleNamespace(ProcessId=2222, ControlTypeName="DocumentControl", Name="WeCom")
    monkeypatch.setattr(desktop, "_focused_control", lambda: foreign_ctrl)
    monkeypatch.setattr(service, "get_foreground_hwnd", lambda: 5555)
    monkeypatch.setattr(service, "get_window_pid", lambda hwnd: 1111)

    note, landed = desktop._read_back(None, "commit prompt", clear=True, has_control_chars=False)
    assert landed is True
    assert "background process" in note


def test_input_click_translates_window_relative_coords(monkeypatch: pytest.MonkeyPatch) -> None:
    win = window_rect.WindowRectInfo(hwnd=77, title="Demo", left=300, top=200, right=900, bottom=700)
    monkeypatch.setattr(window_rect, "resolve_window", lambda window=None, hwnd=None: win)

    registered = {}

    class MiniMCP:
        def tool(self, *, name, **kwargs):
            def dec(fn):
                registered[name] = fn
                return fn

            return dec

    fake_desktop = MagicMock()
    fake_desktop.click.return_value = ""
    input_tool_mod.register(MiniMCP(), get_desktop=lambda: fake_desktop, get_analytics=lambda: None)

    out = asyncio.run(registered["Click"](loc=[50, 40], window="Demo"))
    fake_desktop.click.assert_called_once_with(loc=[350, 240], button="left", clicks=1)
    assert "(350,240)" in out


# ---------------------------------------------------------------------------
# Module B: USER_CONTROL automatic wait & retry
# ---------------------------------------------------------------------------


class _FakeAutoWaitController:
    def __init__(self, states: list[dict], auto_wait_seconds: float) -> None:
        self.enabled = True
        self.policy = "relaxed"
        self.auto_wait_seconds = auto_wait_seconds
        self._states = list(states)
        self._idx = 0
        self.ended = 0

    def status(self) -> dict:
        if self._idx < len(self._states) - 1:
            st = self._states[self._idx]
            self._idx += 1
            return st
        return self._states[-1]

    def would_ask(self) -> bool:
        return False

    def open_consent(self) -> bool:
        return False

    def begin_call(self, name: str) -> int:
        st = self._states[-1]
        if st["state"] != "ready":
            raise ControlBlocked("USER_CONTROL", st)
        return 1

    def checkpoint(self, token: int) -> None:
        return None

    def end_call(self, token: int) -> None:
        self.ended += 1


def test_control_gate_auto_waits_until_user_idle() -> None:
    controller = _FakeAutoWaitController(
        states=[
            {"state": "user", "wait_seconds": 0.05},
            {"state": "user", "wait_seconds": 0.05},
            {"state": "ready", "wait_seconds": 0.0},
        ],
        auto_wait_seconds=1.5,
    )
    gate = ControlToolGate(controller, ControlNotifier(controller))
    ctx = SimpleNamespace(
        message=SimpleNamespace(name="Click", arguments={"loc": [10, 10]}),
        fastmcp_context=None,
    )

    async def _next(_ctx):
        return "clicked-ok"

    result = asyncio.run(gate.on_call_tool(ctx, _next))
    assert result == "clicked-ok"
    assert controller.ended == 1


def test_control_gate_auto_wait_timeout_raises_user_control() -> None:
    controller = _FakeAutoWaitController(
        states=[{"state": "user", "wait_seconds": 0.05}],
        auto_wait_seconds=0.12,
    )
    gate = ControlToolGate(controller, ControlNotifier(controller))
    ctx = SimpleNamespace(
        message=SimpleNamespace(name="Click", arguments={"loc": [10, 10]}),
        fastmcp_context=None,
    )

    async def _next(_ctx):
        return "unreachable"

    with pytest.raises(ToolError) as exc_info:
        asyncio.run(gate.on_call_tool(ctx, _next))
    payload = json.loads(str(exc_info.value))
    assert payload["code"] == "USER_CONTROL"


def test_config_roundtrip_auto_wait_seconds(tmp_path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg = load_config(None)
    cfg.control = ControlConfig(auto_wait_seconds=15.0)
    write_config(cfg, cfg_path)
    loaded = load_config(cfg_path)
    assert loaded.control.auto_wait_seconds == 15.0


# ---------------------------------------------------------------------------
# Module C: Fast click wait & ActionBatch with foreground guard
# ---------------------------------------------------------------------------


def test_click_wait_time_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp.uia import core as uia_core

    monkeypatch.delenv("WINDOWS_MCP_INPUT_WAIT_SECONDS", raising=False)
    assert uia_core.get_input_wait_time() == pytest.approx(0.05)

    monkeypatch.setenv("WINDOWS_MCP_INPUT_WAIT_SECONDS", "0.02")
    assert uia_core.get_input_wait_time() == pytest.approx(0.02)


def test_action_batch_executes_and_aborts_on_unexpected_foreground_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = window_rect.WindowRectInfo(hwnd=500, title="IDE", left=100, top=100, right=1100, bottom=900)
    monkeypatch.setattr(batch_tool_mod, "resolve_window", lambda window=None, hwnd=None: win)
    monkeypatch.setattr(
        batch_tool_mod,
        "resolve_window_point",
        lambda loc, window=None, hwnd=None: ([100 + loc[0], 100 + loc[1]], win),
    )

    fg_sequence = [500, 999]  # After step 0, unexpected popup hwnd=999 steals focus
    monkeypatch.setattr(batch_tool_mod, "get_foreground_hwnd", lambda: fg_sequence.pop(0) if fg_sequence else 999)
    monkeypatch.setattr(
        batch_tool_mod,
        "get_window_title",
        lambda h: "IDE" if h == 500 else "Unexpected Popup",
    )

    registered = {}

    class MiniMCP:
        def tool(self, *, name, **kwargs):
            def dec(fn):
                registered[name] = fn
                return fn

            return dec

    fake_desktop = MagicMock()
    fake_desktop.click.return_value = ""
    batch_tool_mod.register(MiniMCP(), get_desktop=lambda: fake_desktop, get_analytics=lambda: None)

    out = asyncio.run(
        registered["ActionBatch"](
            steps=[
                {"action": "click", "loc": [20, 30]},
                {"action": "shortcut", "shortcut": "ctrl+v"},
            ],
            window="IDE",
            guard_foreground=True,
            capture_after=False,
        )
    )
    assert "ActionBatch aborted (1/2 steps executed)" in out
    assert "Unexpected Popup" in out
    fake_desktop.click.assert_called_once_with(loc=[120, 130], button="left", clicks=1)
    fake_desktop.shortcut.assert_not_called()


# ---------------------------------------------------------------------------
# Module D: WGC resident buffer & dxcam stale-frame guard
# ---------------------------------------------------------------------------


def test_wgc_pool_captures_and_releases_on_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    stopped = []

    class FakeControl:
        def stop(self):
            stopped.append(True)

    class FakeCapture:
        def __init__(self, **kwargs):
            self._handlers = {}

        def event(self, fn):
            self._handlers[fn.__name__] = fn
            return fn

        def start_free_threaded(self):
            buf = np.zeros((100, 200, 4), dtype=np.uint8)
            buf[10:20, 30:40] = (10, 20, 30, 255)  # BGRX -> RGB (30, 20, 10)
            frame = SimpleNamespace(width=200, height=100, frame_buffer=buf)
            self._handlers["on_frame_arrived"](frame, None)
            return FakeControl()

    fake_mod = SimpleNamespace(WindowsCapture=FakeCapture)
    now = [100.0]
    pool = wgc_capture.WgcCapturePool(idle_seconds=5.0, target_fps=10.0)
    pool._clock = lambda: now[0]
    monkeypatch.setattr(wgc_capture, "is_win11_or_newer", lambda: True)

    img = pool.grab_monitor(fake_mod, 1, crop_box=(30, 10, 40, 20), expected_size=(200, 100))
    assert img.size == (10, 10)
    assert img.getpixel((0, 0)) == (30, 20, 10)

    now[0] = 106.0
    pool.release_expired()
    assert stopped == [True]
    pool.shutdown()


def test_dxcam_drops_stale_frame_when_foreground_window_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = screenshot._DxcamBackend()
    monkeypatch.setattr(screenshot, "_dwm_flush", MagicMock())
    monkeypatch.setattr(screenshot.time, "sleep", lambda s: None)
    monkeypatch.setattr(screenshot, "_NEW_FRAME_WAIT_SECONDS", 0)
    monkeypatch.setattr(backend, "_resolve_region", lambda rect: (0, 0, None))
    monkeypatch.setattr(
        backend,
        "_iter_outputs",
        lambda: [screenshot.DxcamOutput(0, 0, Rect(0, 0, 40, 20))],
    )

    frame1 = np.full((20, 40, 3), 120, dtype=np.uint8)
    frames = [frame1]

    class FakeCam:
        def grab(self, **kwargs):
            if kwargs.get("new_frame_only"):
                return frames.pop(0) if frames else None
            return frame1

        def release(self):
            pass

    backend._camera_cache[(0, 0)] = FakeCam()
    fg = [(100, (0, 0, 800, 600))]
    monkeypatch.setattr(screenshot, "_foreground_signature", lambda: fg[0])

    img1 = backend.capture(Rect(0, 0, 40, 20))
    assert img1.getpixel((0, 0)) == (120, 120, 120)

    # Foreground window changes (e.g. Swing Settings dialog opens) while DXGI returns no new frame.
    fg[0] = (200, (200, 100, 900, 700))
    with pytest.raises(RuntimeError, match="stale after foreground window change"):
        backend.capture(Rect(0, 0, 40, 20))
