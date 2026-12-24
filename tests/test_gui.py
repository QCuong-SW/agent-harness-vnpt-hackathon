"""Unit tests for Stage 3 GUI adapters (HTTP Desktop, X11, and coordinate grid)."""

from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace
from typing import Any

from PIL import Image

from conflict_roi.tools import ToolRegistry, register_gui_tools
from conflict_roi.tools.gui_http import HttpGuiTools
from conflict_roi.tools.gui_x11 import X11GuiTools
from conflict_roi.tools.vision import draw_coordinate_grid


def _make_png_bytes(width: int = 1280, height: int = 720) -> bytes:
    img = Image.new("RGB", (width, height), color=(240, 240, 240))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeEnv:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.commands: list[str] = []

    async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
        self.commands.append(command)
        return SimpleNamespace(
            return_code=0,
            stdout=json.dumps(self.payload, ensure_ascii=False),
            stderr="",
        )


def test_draw_coordinate_grid_and_crop() -> None:
    raw = _make_png_bytes(1280, 720)
    url, (w, h) = draw_coordinate_grid(raw, step=100, last_click=(350, 420), show_grid=True)
    assert url.startswith("data:image/png;base64,")
    assert (w, h) == (1280, 720)

    cropped_url, (ow, oh) = draw_coordinate_grid(raw, crop=[100, 100, 500, 300], show_grid=False)
    assert (ow, oh) == (1280, 720)
    b64 = cropped_url.split(",", 1)[1]
    with Image.open(io.BytesIO(base64.b64decode(b64))) as im:
        # 400x200 crop is LANCZOS-upscaled to 720x360 (exact 2:1 aspect ratio) for crisp OCR
        assert im.size == (720, 360)


async def test_http_gui_observe_and_batch_act() -> None:
    png_b64 = base64.b64encode(_make_png_bytes(1280, 720)).decode("ascii")
    env = _FakeEnv(
        {
            "ok": True,
            "logs": ["#1: click OK", "#2: type OK"],
            "last_click": [420, 310],
            "screenshot_b64": png_b64,
            "screenshot_error": "",
        }
    )
    gui = HttpGuiTools(env)  # type: ignore[arg-type]

    obs = await gui.gui_observe()
    assert obs.ok is True
    assert obs.image_data_url is not None
    assert obs.metadata["backend"] == "http_gui"

    res = await gui.gui_act(
        [
            {"type": "click", "x": 420, "y": 310},
            {"type": "type", "text": "Kết quả cập nhật: CHAP_NHAN"},
        ]
    )
    assert res.ok is True
    assert res.image_data_url is not None
    assert "click OK" in res.output
    assert gui._last_click == (420, 310)


async def test_x11_gui_observe_and_dispatch_via_registry() -> None:
    png_b64 = base64.b64encode(_make_png_bytes(1280, 800)).decode("ascii")
    env = _FakeEnv(
        {
            "ok": True,
            "logs": ["#1: click OK", "#2: scroll OK"],
            "last_click": [600, 250],
            "screenshot_b64": png_b64,
            "screenshot_error": "",
        }
    )
    gui = X11GuiTools(env)  # type: ignore[arg-type]
    registry = ToolRegistry()
    register_gui_tools(registry, gui)

    names = [s["function"]["name"] for s in registry.schemas]
    assert names == ["gui_observe", "gui_act"]

    res = await registry.dispatch(
        "gui_act",
        json.dumps(
            {
                "actions": [
                    {"type": "click", "x": 600, "y": 250},
                    {"type": "scroll", "x": 600, "y": 250, "direction": "down", "amount": 5},
                ]
            }
        ),
    )
    assert res.ok is True
    assert res.image_data_url is not None
    assert res.metadata["backend"] == "x11_gui"
