"""Unit tests for Stage 9: HTTP-GUI wire normalizer, X11 Tkinter clear_and_type, and modality guardrails."""

from __future__ import annotations

import base64
import io
import json
import re
from types import SimpleNamespace
from typing import Any

from PIL import Image

from conflict_roi.models import TaskMode
from conflict_roi.prompts import build_system_prompt
from conflict_roi.tools.gui_http import (
    HttpGuiTools,
    normalize_http_gui_scroll_dy,
    parse_http_gui_keys,
)
from conflict_roi.tools.gui_x11 import X11GuiTools
from conflict_roi.tools.shell import ShellTools


def _png_b64() -> str:
    im = Image.new("RGB", (640, 360), color=(220, 220, 220))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_parse_http_gui_keys_and_scroll_dy() -> None:
    assert parse_http_gui_keys("Escape") == ["Escape"]
    assert parse_http_gui_keys("ctrl+a") == ["ctrl", "a"]
    assert parse_http_gui_keys(["ctrl", "0"]) == ["ctrl", "0"]
    assert parse_http_gui_keys("pagedown") == ["Page_Down"]
    assert parse_http_gui_keys("ctrl+-") == ["ctrl", "minus"]

    assert normalize_http_gui_scroll_dy({"direction": "down", "amount": 5}) == 5
    assert normalize_http_gui_scroll_dy({"direction": "up", "amount": 3}) == -3
    assert normalize_http_gui_scroll_dy({"dy": 5}) == 5
    assert normalize_http_gui_scroll_dy({"dy": -4}) == -4
    assert normalize_http_gui_scroll_dy({"dy": 420}) == 4
    assert normalize_http_gui_scroll_dy({"dy": -950}) == -10
    assert normalize_http_gui_scroll_dy({"dy": 0}) == 5


async def test_shell_tools_http_gui_isolation_guard_blocks_network_probes_only() -> None:
    executed: list[str] = []

    class _Env:
        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            executed.append(command)
            return SimpleNamespace(return_code=0, stdout="42", stderr="")

    shell = ShellTools(_Env(), mode=TaskMode.HTTP_GUI)  # type: ignore[arg-type]

    blocked1 = await shell.run_shell("curl -s http://erp.local:8080/quan-ly")
    assert blocked1.ok is False
    assert "CHẶN NHANH" in blocked1.output

    blocked2 = await shell.run_python("open('/app/.gui_token').read()")
    assert blocked2.ok is False
    assert "CHẶN NHANH" in blocked2.output
    assert len(executed) == 0

    # Legitimate calculation & /app/output writing in HTTP_GUI must pass straight through!
    allowed = await shell.run_python("print(1250000 * 2)")
    assert allowed.ok is True
    assert len(executed) == 1


async def test_x11_and_http_gui_support_clear_and_type_in_embedded_script() -> None:
    captured_cmds: list[str] = []
    shot = _png_b64()

    class _CaptureEnv:
        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            captured_cmds.append(command)
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "logs": ["#1: clear_and_type OK"],
                        "last_click": [980, 582],
                        "screenshot_b64": shot,
                        "screenshot_error": "",
                    }
                ),
                stderr="",
            )

    x11 = X11GuiTools(_CaptureEnv())  # type: ignore[arg-type]
    res_x11 = await x11.gui_act([{"type": "clear_and_type", "x": 980, "y": 582, "text": "Chè thái nguyên"}])
    assert res_x11.ok is True
    assert x11._last_click == (980, 582)

    # Verify embedded X11 Python script includes toolkit-universal Tkinter clear sequence
    m = re.findall(r"b64decode\('([A-Za-z0-9+/=]+)'\)", captured_cmds[-1])
    decoded_script = base64.b64decode(m[-1]).decode("utf-8")
    assert "clear_focused_entry" in decoded_script
    assert "shift+End" in decoded_script

    http = HttpGuiTools(_CaptureEnv())  # type: ignore[arg-type]
    res_http = await http.gui_act([{"type": "clear_and_type", "x": 500, "y": 62, "text": "test"}])
    assert res_http.ok is True

    prompt_http = build_system_prompt(TaskMode.HTTP_GUI)
    prompt_x11 = build_system_prompt(TaskMode.X11_GUI)
    assert "clear_and_type" in prompt_http
    assert "clear_and_type" in prompt_x11
    assert "inspect_images_batch" in prompt_http
