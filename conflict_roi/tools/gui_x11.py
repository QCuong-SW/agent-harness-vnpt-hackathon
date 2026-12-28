"""X11 Shared Display GUI adapter (`DISPLAY=:99`, 1280x800).

Powers the 12 `track2-gui-service` tasks where the enterprise GUI app renders
onto an Xvfb virtual display shared over `/tmp/.X11-unix/X99`:
- Screenshots captured via `import -window root` (ImageMagick).
- Mouse/keyboard driven via `xdotool`, with UTF-8 clipboard paste support
  (`xclip` / `xsel` + `ctrl+v`) so Vietnamese diacritics are never mangled.
- Auto-recovers `Xvfb :99` if the display server is unexpectedly stopped.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any

from harbor.environments.base import BaseEnvironment

from conflict_roi.models import ToolResult
from conflict_roi.tools.gui_http import normalize_gui_actions_input
from conflict_roi.tools.vision import compute_visual_diff_ratio, draw_coordinate_grid

_X11_GUI_BATCH_SCRIPT = r"""
import base64, json, os, shutil, subprocess, sys, time
from pathlib import Path

display = sys.argv[1]
actions = json.loads(sys.argv[2])
take_shot = sys.argv[3].lower() == "true"
wait_after = float(sys.argv[4])

env = {**os.environ, "DISPLAY": display}

def ensure_xvfb() -> None:
    if not Path("/tmp/.X11-unix/X99").exists():
        subprocess.Popen(
            ["Xvfb", display, "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(2.0)

def run_xdo(*args: str) -> tuple[int, str]:
    proc = subprocess.run(["xdotool", *args], env=env, capture_output=True, text=True)
    return proc.returncode, (proc.stderr or proc.stdout or "").strip()

def type_utf8(text: str) -> tuple[int, str]:
    is_ascii = all(ord(ch) < 128 for ch in text)
    if is_ascii:
        return run_xdo("type", "--clearmodifiers", "--delay", "15", "--", text)
    # Prefer clipboard paste for Vietnamese UTF-8 diacritics (DEVNULL prevents xclip fork pipe hang)
    if shutil.which("xclip"):
        try:
            p = subprocess.run(
                ["xclip", "-selection", "clipboard"],
                input=text.encode("utf-8"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if p.returncode == 0:
                time.sleep(0.08)
                return run_xdo("key", "--clearmodifiers", "ctrl+v")
        except subprocess.TimeoutExpired:
            pass
    if shutil.which("xsel"):
        try:
            p = subprocess.run(
                ["xsel", "--clipboard", "--input"],
                input=text.encode("utf-8"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if p.returncode == 0:
                time.sleep(0.08)
                return run_xdo("key", "--clearmodifiers", "ctrl+v")
        except subprocess.TimeoutExpired:
            pass
    return run_xdo("type", "--clearmodifiers", "--delay", "20", "--", text)

KEY_MAP = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "backspace": "BackSpace",
    "delete": "Delete",
    "space": "space",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "page_up": "Prior",
    "pagedown": "Next",
    "page_down": "Next",
}

def clear_focused_entry() -> tuple[int, str]:
    # Toolkit-universal single-line field clear (works on Linux Tkinter Emacs-binding, GTK, Qt, X11)
    run_xdo("key", "--clearmodifiers", "ctrl+a", "BackSpace")
    run_xdo("key", "--clearmodifiers", "ctrl+slash", "BackSpace")
    return run_xdo("key", "--clearmodifiers", "End", "shift+Home", "BackSpace", "Home", "shift+End", "Delete")

def normalize_key(raw_key: str) -> str:
    parts = [p.strip() for p in raw_key.replace(" ", "").split("+") if p.strip()]
    mapped = []
    for p in parts:
        low = p.lower()
        if low in ("ctrl", "control"):
            mapped.append("ctrl")
        elif low == "alt":
            mapped.append("alt")
        elif low == "shift":
            mapped.append("shift")
        else:
            mapped.append(KEY_MAP.get(low, p))
    return "+".join(mapped) or raw_key

ensure_xvfb()

logs = []
all_ok = True
last_click = None

for idx, act in enumerate(actions):
    if not isinstance(act, dict):
        logs.append(f"#{idx+1}: bỏ qua mục không phải dict")
        all_ok = False
        continue
    kind = str(act.get("action") or act.get("type") or "").strip().lower()

    if kind == "wait":
        secs = min(max(0.05, float(act.get("seconds", act.get("duration", 0.5)))), 10.0)
        time.sleep(secs)
        logs.append(f"#{idx+1}: wait {secs:.2f}s OK")
        continue

    if kind == "click":
        x, y = int(act["x"]), int(act["y"])
        btn = str(act.get("button", 1))
        btn_num = {"left": "1", "middle": "2", "right": "3"}.get(btn.lower(), btn)
        rc, msg = run_xdo("mousemove", "--sync", str(x), str(y), "click", btn_num)
        last_click = [x, y]
    elif kind == "double_click":
        x, y = int(act["x"]), int(act["y"])
        rc, msg = run_xdo("mousemove", "--sync", str(x), str(y), "click", "--repeat", "2", "--delay", "80", "1")
        last_click = [x, y]
    elif kind == "triple_click":
        x, y = int(act["x"]), int(act["y"])
        rc, msg = run_xdo("mousemove", "--sync", str(x), str(y), "click", "--repeat", "3", "--delay", "70", "1")
        last_click = [x, y]
    elif kind in ("clear_and_type", "clear"):
        if "x" in act and "y" in act:
            x, y = int(act["x"]), int(act["y"])
            rc, msg = run_xdo("mousemove", "--sync", str(x), str(y), "click", "1")
            last_click = [x, y]
            time.sleep(0.08)
        else:
            rc, msg = 0, ""
        if rc == 0:
            rc, msg = clear_focused_entry()
            time.sleep(0.05)
        if rc == 0 and kind == "clear_and_type":
            text = str(act.get("text", ""))
            if text:
                rc, msg = type_utf8(text)
            if rc == 0 and act.get("press_enter"):
                time.sleep(0.05)
                rc, msg = run_xdo("key", "--clearmodifiers", "Return")
    elif kind == "drag":
        x1, y1 = int(act.get("x1", act.get("from_x", act.get("x", 0)))), int(act.get("y1", act.get("from_y", act.get("y", 0))))
        x2, y2 = int(act.get("x2", act.get("to_x", 0))), int(act.get("y2", act.get("to_y", 0)))
        rc, msg = run_xdo("mousemove", "--sync", str(x1), str(y1), "mousedown", "1", "mousemove", "--sync", str(x2), str(y2), "mouseup", "1")
        last_click = [x2, y2]
    elif kind == "type":
        text = str(act.get("text", ""))
        rc, msg = type_utf8(text)
    elif kind == "key":
        raw_k = act.get("key", act.get("keys", ""))
        if isinstance(raw_k, list):
            raw_k = "+".join(str(p) for p in raw_k if str(p).strip())
        k = normalize_key(str(raw_k))
        if k.lower() == "ctrl+a":
            # In Linux Tkinter Entry, ctrl+a moves cursor to Home (0) without selecting;
            # chaining shift+End selects 0..End on Tkinter while keeping 0..End selected on GTK/Qt!
            run_xdo("key", "--clearmodifiers", "ctrl+a")
            rc, msg = run_xdo("key", "--clearmodifiers", "shift+End")
        else:
            rc, msg = run_xdo("key", "--clearmodifiers", k)
    elif kind == "scroll":
        x = act.get("x")
        y = act.get("y")
        if x is not None and y is not None:
            run_xdo("mousemove", "--sync", str(int(x)), str(int(y)))
        direction = str(act.get("direction", "")).lower()
        delta = int(act.get("delta_y", act.get("amount", 3)))
        if direction == "up" or delta < 0:
            btn = "4"
            clicks = max(1, min(abs(delta) or 3, 20))
        else:
            btn = "5"
            clicks = max(1, min(abs(delta) or 3, 20))
        rc, msg = run_xdo("click", "--repeat", str(clicks), "--delay", "40", btn)
    else:
        rc, msg = 1, f"Thao tác X11 không hỗ trợ: {kind!r}"

    if rc == 0:
        logs.append(f"#{idx+1}: {kind} OK")
    else:
        all_ok = False
        logs.append(f"#{idx+1}: {kind} LỖI ({rc}): {msg[:240]}")
        break
    time.sleep(0.15)

shot_b64 = ""
shot_err = ""
if take_shot:
    if wait_after > 0:
        time.sleep(min(wait_after, 5.0))
    out_png = Path("/tmp/_cr_x11_screen.png")
    if out_png.exists():
        out_png.unlink()
    if shutil.which("import"):
        p = subprocess.run(["import", "-window", "root", str(out_png)], env=env, capture_output=True, text=True)
        if p.returncode != 0:
            shot_err = (p.stderr or p.stdout or f"import exit {p.returncode}").strip()[:240]
    elif shutil.which("scrot"):
        p = subprocess.run(["scrot", str(out_png)], env=env, capture_output=True, text=True)
        if p.returncode != 0:
            shot_err = (p.stderr or p.stdout or f"scrot exit {p.returncode}").strip()[:240]
    else:
        shot_err = "Không tìm thấy công cụ chụp màn hình (import/scrot)"

    if out_png.is_file() and out_png.stat().st_size > 0:
        shot_b64 = base64.b64encode(out_png.read_bytes()).decode("ascii")
    else:
        all_ok = False
        if not shot_err:
            shot_err = "Không tạo được ảnh chụp màn hình X11"

print(json.dumps({
    "ok": all_ok,
    "logs": logs,
    "last_click": last_click,
    "screenshot_b64": shot_b64,
    "screenshot_error": shot_err,
}, ensure_ascii=False))
"""


class X11GuiTools:
    """Unified GUI tool adapter for `DISPLAY=:99` X11 shared-display tasks."""

    def __init__(
        self,
        environment: BaseEnvironment,
        *,
        display: str = ":99",
    ) -> None:
        self.environment = environment
        self.display = display
        self._last_click: tuple[int, int] | None = None
        self._last_screenshot_bytes: bytes | None = None
        self._unchanged_streak: int = 0
        self._task_deadline_monotonic: float | None = None

    def set_task_deadline(self, deadline_monotonic: float | None) -> None:
        self._task_deadline_monotonic = deadline_monotonic

    def _clamp_timeout(self, requested: int) -> int:
        eff = max(5, int(requested))
        if self._task_deadline_monotonic is not None:
            rem = max(0.0, self._task_deadline_monotonic - time.monotonic())
            eff = min(eff, max(5, int(rem - 13.0)))
        return eff

    async def _run_batch(
        self,
        actions: list[dict[str, Any]],
        *,
        take_screenshot: bool,
        wait_after_sec: float,
    ) -> dict[str, Any]:
        encoded = base64.b64encode(_X11_GUI_BATCH_SCRIPT.encode("utf-8")).decode("ascii")
        actions_b64 = base64.b64encode(json.dumps(actions, ensure_ascii=False).encode("utf-8")).decode("ascii")
        cmd = (
            f"python3 -c \"import base64, sys; "
            f"sys.argv = ['x11gui', {self.display!r}, "
            f"base64.b64decode('{actions_b64}').decode(), "
            f"{'true' if take_screenshot else 'false'!r}, '{wait_after_sec:.2f}']; "
            f"exec(base64.b64decode('{encoded}').decode())\""
        )
        res = await self.environment.exec(cmd, timeout_sec=self._clamp_timeout(60))
        if res.return_code != 0 or not (res.stdout or "").strip():
            return {
                "ok": False,
                "logs": [],
                "screenshot_error": (res.stderr or res.stdout or f"exit={res.return_code}").strip()[:300],
            }
        lines = [line for line in (res.stdout or "").splitlines() if line.strip()]
        try:
            return dict(json.loads(lines[-1]))
        except ValueError as exc:
            return {"ok": False, "logs": [], "screenshot_error": f"JSON parse error: {exc}"}

    async def gui_observe(
        self,
        crop: list[int] | list[float] | None = None,
        show_grid: bool = True,
    ) -> ToolResult:
        """Capture current X11 DISPLAY=:99 screenshot with 100px coordinate grid."""
        data = await self._run_batch([], take_screenshot=True, wait_after_sec=0.0)
        shot_b64 = str(data.get("screenshot_b64") or "")
        if not shot_b64:
            return ToolResult(
                tool_name="gui_observe",
                ok=False,
                output=f"Không chụp được màn hình X11 ({self.display}): {data.get('screenshot_error') or 'unknown'}",
            )
        raw_png = base64.b64decode(shot_b64)
        if crop is None:
            self._last_screenshot_bytes = raw_png
        data_url, (w, h) = draw_coordinate_grid(
            raw_png,
            step=100,
            last_click=self._last_click,
            crop=crop,
            show_grid=show_grid,
        )
        crop_note = f", đã zoom vùng {crop}" if crop else ""
        return ToolResult(
            tool_name="gui_observe",
            ok=True,
            output=f"Ảnh màn hình X11 {self.display} ({w}x{h}, lưới tọa độ 100px{crop_note}).",
            image_data_url=data_url,
            metadata={"width": w, "height": h, "backend": "x11_gui"},
        )

    async def gui_act(
        self,
        actions: list[dict[str, Any]] | str,
        take_screenshot: bool = True,
        wait_after_sec: float = 0.6,
        show_grid: bool = True,
    ) -> ToolResult:
        """Execute a batch of 1..8 X11 actions and return the updated gridded screenshot."""
        normalized = normalize_gui_actions_input(actions)
        if not normalized:
            return ToolResult(
                tool_name="gui_act",
                ok=False,
                output="Lỗi: `actions` phải là danh sách 1–8 thao tác JSON (click, double_click, triple_click, clear_and_type, drag, type, key, scroll, wait).",
            )
        capped = normalized[:8]
        data = await self._run_batch(
            capped,
            take_screenshot=take_screenshot,
            wait_after_sec=max(0.0, min(float(wait_after_sec), 8.0)),
        )
        if isinstance(data.get("last_click"), list) and len(data["last_click"]) == 2:
            self._last_click = (int(data["last_click"][0]), int(data["last_click"][1]))

        logs = [str(x) for x in (data.get("logs") or [])]
        summary = " | ".join(logs) if logs else "(đã gửi thao tác X11)"
        shot_b64 = str(data.get("screenshot_b64") or "")
        image_url: str | None = None

        if take_screenshot and shot_b64:
            raw_png = base64.b64decode(shot_b64)
            has_interactive_action = any(
                str(a.get("action") or a.get("type") or "").strip().lower() != "wait" for a in capped
            )
            diff_note = ""
            if has_interactive_action and self._last_screenshot_bytes is not None:
                diff_ratio = compute_visual_diff_ratio(self._last_screenshot_bytes, raw_png)
                if diff_ratio < 0.0005:
                    self._unchanged_streak += 1
                    diff_note = (
                        f"\n⚠️ [CẢNH BÁO MÀN HÌNH X11 KHÔNG ĐỔI (diff={diff_ratio * 100:.2f}%, lần #{self._unchanged_streak})]: "
                        "Thao tác vừa rồi KHÔNG tạo ra thay đổi hình ảnh nào! Rất có thể tọa độ click lệch nút, "
                        "cửa sổ chưa có focus, hoặc vùng cuộn không đúng. Hãy dùng `gui_observe(crop=...)` "
                        "soi lại tọa độ hoặc click vào tiêu đề/vùng ứng dụng rồi thử lại."
                    )
                else:
                    self._unchanged_streak = 0
            self._last_screenshot_bytes = raw_png
            image_url, (w, h) = draw_coordinate_grid(
                raw_png,
                step=100,
                last_click=self._last_click,
                show_grid=show_grid,
            )
            summary += f"\nẢnh màn hình X11 sau thao tác ({w}x{h}, dấu tròn đỏ = vị trí click gần nhất).{diff_note}"
        elif data.get("screenshot_error"):
            summary += f"\nCảnh báo chụp ảnh: {data['screenshot_error']}"

        return ToolResult(
            tool_name="gui_act",
            ok=bool(data.get("ok")),
            output=summary,
            image_data_url=image_url,
            metadata={
                "backend": "x11_gui",
                "actions_count": len(capped),
                "visual_stall_streak": self._unchanged_streak,
            },
        )
