"""Unit tests for Stage 16 (v2.1.0): Crisp GUI crop upscaling, HTTP-GUI wait default & smart-scan prompts."""

from __future__ import annotations

import base64
import inspect
import io

from PIL import Image

from conflict_roi.models import TaskMode
from conflict_roi.prompts import build_system_prompt
from conflict_roi.tools.gui_http import HttpGuiTools
from conflict_roi.tools.vision import draw_coordinate_grid


def test_gui_crop_upscales_small_regions_for_crisp_digits() -> None:
    im = Image.new("RGB", (1280, 720), color=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    data_url, orig_size = draw_coordinate_grid(buf.getvalue(), crop=[100, 100, 300, 180], show_grid=False)
    assert orig_size == (1280, 720)
    raw = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as out_im:
        # Original crop was 200x80 -> upscaled 2.5x to 500x200 for razor-sharp digits
        assert out_im.size == (500, 200)


def test_http_gui_wait_default_and_prompts() -> None:
    sig = inspect.signature(HttpGuiTools.gui_act)
    assert sig.parameters["wait_after_sec"].default == 0.7

    p_http = build_system_prompt(TaskMode.HTTP_GUI)
    assert "KHÔNG tự gõ đoán đường dẫn URL" in p_http
    assert "quét nhanh trang 1/mục lục" in p_http
