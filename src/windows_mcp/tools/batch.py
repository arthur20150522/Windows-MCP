"""ActionBatch tool — compound local desktop micro-step execution with foreground guard."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

from fastmcp import Context
from mcp.types import ToolAnnotations

from windows_mcp.desktop.utils import as_bool as _as_bool
from windows_mcp.desktop.window_rect import (
    get_foreground_hwnd,
    get_window_title,
    resolve_window,
    resolve_window_point,
)
from windows_mcp.infrastructure import with_analytics
from windows_mcp.tools._snapshot_helpers import (
    _as_region,
    build_snapshot_response,
    capture_desktop_state,
)

logger = logging.getLogger(__name__)

_MAX_BATCH_STEPS = 30
_MAX_STEP_WAIT_SECONDS = 10.0


def _parse_steps(raw: list[dict[str, Any]] | str) -> list[dict[str, Any]]:
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, list) or not data:
        raise ValueError("steps must be a non-empty list of action objects")
    if len(data) > _MAX_BATCH_STEPS:
        raise ValueError(f"steps supports at most {_MAX_BATCH_STEPS} items, got {len(data)}")
    for idx, item in enumerate(data):
        if not isinstance(item, dict) or not str(item.get("action") or "").strip():
            raise ValueError(f"step[{idx}] must be an object with a non-empty 'action' field")
    return data


def _as_loc_pair(value: Any, field_name: str = "loc") -> list[int]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{field_name} must be a list of 2 integers [x, y]")
    return [int(value[0]), int(value[1])]


def register(
    mcp: Any,
    *,
    get_desktop: Callable[[], Any],
    get_analytics: Callable[[], Any],
) -> None:
    @mcp.tool(
        name="ActionBatch",
        description=(
            "Executes an ordered sequence of local desktop micro-steps in one round-trip and "
            "optionally returns one verification screenshot at the end. Supported step actions: "
            "'click' (loc, button='left', clicks=1), 'type' (text, optional loc, clear=False, "
            "paste=False, press_enter=False, verify_readback=True), 'paste' (text, optional loc, "
            "clear=False, press_enter=False), 'shortcut' (shortcut), 'scroll' (optional loc, "
            "type='vertical', direction='down', wheel_times=1), 'move' (loc), 'wait' (seconds). "
            "Pass window (title or 'foreground') or hwnd to interpret every step's loc as "
            "window-relative coordinates [rx, ry]. When guard_foreground=True (default), each "
            "subsequent step checks that the foreground window HWND has not unexpectedly changed "
            "(unless the previous step sets allow_window_change=True) and aborts with a fresh "
            "screenshot if an unexpected popup or focus steal occurs."
        ),
        annotations=ToolAnnotations(
            title="ActionBatch",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "ActionBatch-Tool", run_sync_in_thread=False)
    def action_batch_tool(
        steps: list[dict[str, Any]] | str,
        window: str | None = None,
        hwnd: int | str | None = None,
        guard_foreground: bool | str = True,
        capture_after: bool | str = True,
        sub_region: list[int] | str | None = None,
        ctx: Context = None,
    ):
        desktop = get_desktop()
        parsed_steps = _parse_steps(steps)
        guard_fg = _as_bool(guard_foreground, "guard_foreground")
        do_capture = _as_bool(capture_after, "capture_after")
        parsed_sub_region = _as_region(sub_region)

        expected_hwnd: int | None = None
        if window is not None or (hwnd is not None and str(hwnd).strip() != ""):
            win_info = resolve_window(window=window, hwnd=hwnd)
            expected_hwnd = win_info.hwnd
        else:
            fg_now = get_foreground_hwnd()
            expected_hwnd = fg_now or None

        logs: list[str] = []
        aborted_reason: str | None = None
        aborted_new_hwnd: int | None = None
        prev_allowed_change = True  # Step 0 may activate the target window itself.

        for idx, step in enumerate(parsed_steps):
            action = str(step.get("action") or "").strip().lower()
            step_window = step.get("window", window)
            step_hwnd = step.get("hwnd", hwnd)

            if guard_fg and idx > 0 and expected_hwnd is not None and not prev_allowed_change:
                cur_fg = get_foreground_hwnd()
                if cur_fg and cur_fg != expected_hwnd:
                    cur_title = get_window_title(cur_fg)
                    exp_title = get_window_title(expected_hwnd)
                    aborted_reason = (
                        f"Aborted before step {idx} ({action}): foreground window changed from "
                        f"hwnd={expected_hwnd} ({exp_title!r}) to hwnd={cur_fg} ({cur_title!r})."
                    )
                    aborted_new_hwnd = cur_fg
                    logs.append(aborted_reason)
                    break

            if action == "click":
                raw_loc = _as_loc_pair(step.get("loc"), f"steps[{idx}].loc")
                abs_loc, _ = resolve_window_point(raw_loc, window=step_window, hwnd=step_hwnd)
                button = str(step.get("button") or "left")
                clicks = int(step.get("clicks", 1))
                warn = desktop.click(loc=abs_loc, button=button, clicks=clicks)
                msg = f"step {idx}: click({button}x{clicks}) at {abs_loc}"
                if warn:
                    msg += f" [{warn}]"
                logs.append(msg)
            elif action in ("type", "paste"):
                raw_loc = step.get("loc")
                abs_loc = None
                if raw_loc is not None:
                    abs_loc, _ = resolve_window_point(
                        _as_loc_pair(raw_loc, f"steps[{idx}].loc"),
                        window=step_window,
                        hwnd=step_hwnd,
                    )
                text = str(step.get("text") or "")
                clear = _as_bool(step.get("clear", False), "clear")
                press_enter = _as_bool(step.get("press_enter", False), "press_enter")
                use_paste = action == "paste" or _as_bool(step.get("paste", False), "paste")
                verify_rb = _as_bool(
                    step.get("verify_readback", not use_paste), "verify_readback"
                )
                note = desktop.type(
                    loc=abs_loc,
                    text=text,
                    caret_position=str(step.get("caret_position") or "idle"),
                    clear=clear,
                    press_enter=press_enter,
                    paste=use_paste,
                    verify_readback=verify_rb,
                )
                msg = f"step {idx}: {action}(len={len(text)})"
                if abs_loc is not None:
                    msg += f" at {abs_loc}"
                if note:
                    msg += f" [{note}]"
                logs.append(msg)
            elif action == "shortcut":
                sc = str(step.get("shortcut") or "").strip()
                if not sc:
                    raise ValueError(f"steps[{idx}].shortcut is required")
                desktop.shortcut(sc)
                logs.append(f"step {idx}: shortcut({sc!r})")
            elif action == "scroll":
                raw_loc = step.get("loc")
                abs_loc = None
                if raw_loc is not None:
                    abs_loc, _ = resolve_window_point(
                        _as_loc_pair(raw_loc, f"steps[{idx}].loc"),
                        window=step_window,
                        hwnd=step_hwnd,
                    )
                stype = str(step.get("type") or "vertical")
                direction = str(step.get("direction") or "down")
                wheels = int(step.get("wheel_times", 1))
                desktop.scroll(abs_loc, stype, direction, wheels)
                logs.append(f"step {idx}: scroll({stype} {direction} x{wheels})")
            elif action == "move":
                raw_loc = _as_loc_pair(step.get("loc"), f"steps[{idx}].loc")
                abs_loc, _ = resolve_window_point(raw_loc, window=step_window, hwnd=step_hwnd)
                desktop.move(abs_loc)
                logs.append(f"step {idx}: move({abs_loc})")
            elif action == "wait":
                sec = float(step.get("seconds", step.get("duration", 0.2)))
                if sec < 0 or sec > _MAX_STEP_WAIT_SECONDS:
                    raise ValueError(
                        f"steps[{idx}].seconds must be between 0 and {_MAX_STEP_WAIT_SECONDS}"
                    )
                time.sleep(sec)
                logs.append(f"step {idx}: wait({sec:.2f}s)")
            else:
                raise ValueError(
                    f"Unsupported ActionBatch action at steps[{idx}]: {action!r}"
                )

            step_allows_change = _as_bool(
                step.get("allow_window_change", False), "allow_window_change"
            )
            if idx == 0 or step_allows_change:
                fg_after = get_foreground_hwnd()
                if fg_after:
                    expected_hwnd = fg_after
            prev_allowed_change = step_allows_change

        header = (
            f"ActionBatch aborted ({len(logs) - 1}/{len(parsed_steps)} steps executed):\n"
            if aborted_reason
            else f"ActionBatch completed ({len(logs)}/{len(parsed_steps)} steps executed):\n"
        )
        summary = header + "\n".join(f"- {line}" for line in logs)

        if not do_capture:
            return summary

        cap_window = window
        cap_hwnd = hwnd
        cap_sub = parsed_sub_region
        if aborted_new_hwnd is not None:
            cap_window = None
            cap_hwnd = aborted_new_hwnd
            cap_sub = None
        elif cap_window is None and (cap_hwnd is None or str(cap_hwnd).strip() == ""):
            fg_now = get_foreground_hwnd()
            if fg_now:
                cap_hwnd = fg_now

        try:
            capture_result = capture_desktop_state(
                desktop,
                use_vision=True,
                use_dom=False,
                use_annotation=False,
                use_ui_tree=False,
                width_reference_line=None,
                height_reference_line=None,
                display=None,
                region=None,
                window=cap_window,
                hwnd=cap_hwnd,
                sub_region=cap_sub,
                tool_name="ActionBatch verification",
            )
            snap_parts = build_snapshot_response(
                capture_result,
                include_ui_details=False,
                ui_detail_note="Verification screenshot captured after ActionBatch.",
            )
            snap_parts[0] = f"{summary}\n\n{snap_parts[0]}"
            return snap_parts
        except Exception as exc:
            logger.warning("ActionBatch verification screenshot failed: %s", exc, exc_info=True)
            return f"{summary}\n\nVerification screenshot failed: {exc}"
