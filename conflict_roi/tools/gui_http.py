"""HTTP Virtual Desktop GUI adapter (`http://gui.local:8000`, 1280x720).

Powers the 11 `track2-gui-desktop` tasks where Chromium runs on an isolated
desktop container accessible strictly through:
- GET  http://gui.local:8000/v1/screenshot  (Authorization: Bearer <token>)
- POST http://gui.local:8000/v1/action      (JSON: click, double_click, drag, type, key, scroll, wait)

Stage 9 (v1.5.0) upgrades:
- Full wire-protocol normalizer translating unified `scroll` (`direction`/`amount` or small `dy`)
  into pixel wheel delta `{"x", "y", "dy"}`, unified `key` (`"Escape"`, `"ctrl+a"`) into
  `{"keys": ["ctrl", "a"]}` (with fallback), and `drag` coordinate aliases.
- Atomic `clear_and_type` and `triple_click` macro actions for 1-turn reliable input editing.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any

from harbor.environments.base import BaseEnvironment

from conflict_roi.models import ToolResult
from conflict_roi.tools.vision import compute_visual_diff_ratio, draw_coordinate_grid

_KEY_ALIASES: dict[str, str] = {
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
    "pageup": "Page_Up",
    "page_up": "Page_Up",
    "prior": "Page_Up",
    "pagedown": "Page_Down",
    "page_down": "Page_Down",
    "next": "Page_Down",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "shift": "shift",
}


def parse_http_gui_keys(raw: Any) -> list[str]:
    """Normalize string or list key specification into `gui.local:8000`'s `keys: list[str]` format."""
    if isinstance(raw, list):
        tokens: list[str] = []
        for item in raw:
            s = str(item).strip()
            if not s:
                continue
            if "+" in s and len(s) > 1:
                tokens.extend(parse_http_gui_keys(s))
            else:
                tokens.append(_KEY_ALIASES.get(s.lower(), s))
        return tokens

    s = str(raw or "").strip()
    if not s:
        return []
    # Handle trailing '+' or '-' combos like 'ctrl+-' or 'ctrl++'
    if s.lower().endswith("+-"):
        prefix = s[:-2]
        parts = [p for p in prefix.split("+") if p.strip()] + ["minus"]
    elif s.lower().endswith("++"):
        prefix = s[:-2]
        parts = [p for p in prefix.split("+") if p.strip()] + ["equal"]
    else:
        parts = [p.strip() for p in s.split("+") if p.strip()]
    return [_KEY_ALIASES.get(p.lower(), p) for p in parts]


def normalize_gui_actions_input(raw_actions: Any) -> list[dict[str, Any]] | None:
    """Defensively parse & normalize LLM `actions` (handles stringified JSON & `[x, y]` coords)."""
    parsed: Any = raw_actions
    if isinstance(raw_actions, str):
        s = raw_actions.strip()
        try:
            parsed = json.loads(s)
        except ValueError:
            # Recover malformed string like '[{"type":"click","x":10,"y":20}], "wait_after_sec": 2}'
            lo = s.find("[")
            hi = s.rfind("]")
            if lo != -1 and hi > lo:
                try:
                    parsed = json.loads(s[lo : hi + 1])
                except ValueError:
                    return None
            else:
                return None

    if not isinstance(parsed, list) or not parsed:
        return None

    cleaned: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        act = dict(item)
        # Unpack accidental list coordinates: {"x": [1170, 200]} or {"pos": [1170, 200]}
        for coord_key in ("x", "pos", "point", "coordinate", "coords"):
            val = act.get(coord_key)
            if isinstance(val, (list, tuple)) and len(val) == 2:
                act["x"] = int(round(float(val[0])))
                act["y"] = int(round(float(val[1])))
                if coord_key != "x":
                    act.pop(coord_key, None)
                break
        cleaned.append(act)
    return cleaned or None


def normalize_http_gui_scroll_dy(act: dict[str, Any]) -> int:
    """Convert unified scroll specification into `gui.local:8000`'s exact non-zero integer `dy` in [-10, 10]."""
    if "dy" in act or "delta_y" in act:
        raw_dy = int(round(float(act.get("dy", act.get("delta_y", 0)))))
        if raw_dy == 0:
            return 5
        sign = -1 if raw_dy < 0 else 1
        mag = abs(raw_dy)
        # If model passed pixel deltas (e.g. 400px), scale down to wheel ticks in [1, 10]
        if mag > 10:
            mag = max(1, min(10, int(round(mag / 100.0)) or 1))
        return sign * mag

    amt = int(round(float(act.get("amount", 5))))
    if amt > 10:
        amt = max(1, min(10, int(round(amt / 100.0)) or 1))
    amt = max(1, min(10, amt))
    direction = str(act.get("direction", "down")).strip().lower()
    sign = -1 if direction == "up" else 1
    return sign * amt


_HTTP_GUI_BATCH_SCRIPT = r"""
import base64, json, sys, time, urllib.error, urllib.request
from pathlib import Path

base_url = sys.argv[1].rstrip("/")
token_path = Path(sys.argv[2])
actions = json.loads(sys.argv[3])
take_shot = sys.argv[4].lower() == "true"
wait_after = float(sys.argv[5])

if not token_path.is_file():
    print(json.dumps({"ok": False, "error": f"Không thấy file token {token_path}"}))
    sys.exit(0)

token = token_path.read_text(encoding="utf-8").strip()
headers_auth = {"Authorization": f"Bearer {token}"}

KEY_ALIASES = {
    "enter": "Return", "return": "Return",
    "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "backspace": "BackSpace", "delete": "Delete",
    "space": "space", "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End",
    "pageup": "Page_Up", "page_up": "Page_Up", "prior": "Page_Up",
    "pagedown": "Page_Down", "page_down": "Page_Down", "next": "Page_Down",
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "shift": "shift",
}

def parse_keys(raw):
    if isinstance(raw, list):
        out = []
        for it in raw:
            s = str(it).strip()
            if not s:
                continue
            if "+" in s and len(s) > 1:
                out.extend(parse_keys(s))
            else:
                out.append(KEY_ALIASES.get(s.lower(), s))
        return out
    s = str(raw or "").strip()
    if not s:
        return []
    if s.lower().endswith("+-"):
        parts = [p for p in s[:-2].split("+") if p.strip()] + ["minus"]
    elif s.lower().endswith("++"):
        parts = [p for p in s[:-2].split("+") if p.strip()] + ["equal"]
    else:
        parts = [p.strip() for p in s.split("+") if p.strip()]
    return [KEY_ALIASES.get(p.lower(), p) for p in parts]

def compute_dy(act):
    if "dy" in act or "delta_y" in act:
        raw_dy = int(round(float(act.get("dy", act.get("delta_y", 0)))))
        if raw_dy == 0:
            return 5
        sign = -1 if raw_dy < 0 else 1
        mag = abs(raw_dy)
        if mag > 10:
            mag = max(1, min(10, int(round(mag / 100.0)) or 1))
        return sign * mag
    amt = int(round(float(act.get("amount", 5))))
    if amt > 10:
        amt = max(1, min(10, int(round(amt / 100.0)) or 1))
    amt = max(1, min(10, amt))
    direction = str(act.get("direction", "down")).strip().lower()
    sign = -1 if direction == "up" else 1
    return sign * amt

def post_action(payload: dict) -> tuple[int, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/v1/action",
        data=body,
        headers={**headers_auth, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read(4096).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(4096).decode("utf-8", errors="replace")
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"

preferred_key = "type"

def send_with_key_adapt(base_payload: dict, kind: str) -> tuple[int, str]:
    global preferred_key
    p1 = {**base_payload, preferred_key: kind}
    code, resp = post_action(p1)
    if code in (400, 422):
        alt_key = "action" if preferred_key == "type" else "type"
        code2, resp2 = post_action({**base_payload, alt_key: kind})
        if 200 <= code2 < 300:
            preferred_key = alt_key
            return code2, resp2
    return code, resp

def exec_single_primitive(kind: str, act: dict) -> tuple[int, str]:
    if kind in ("click", "double_click"):
        payload = {"x": int(act["x"]), "y": int(act["y"])}
        if "button" in act and act["button"] is not None:
            payload["button"] = act["button"]
        return send_with_key_adapt(payload, kind)

    if kind == "triple_click":
        x, y = int(act["x"]), int(act["y"])
        code, resp = send_with_key_adapt({"x": x, "y": y}, "triple_click")
        if 200 <= code < 300:
            return code, resp
        for _ in range(3):
            code, resp = send_with_key_adapt({"x": x, "y": y}, "click")
            time.sleep(0.05)
        return code, resp

    if kind == "type":
        return send_with_key_adapt({"text": str(act.get("text", ""))}, "type")

    if kind == "key":
        keys_list = parse_keys(act.get("keys") if act.get("keys") is not None else act.get("key"))
        if not keys_list:
            return 400, "Thiếu tham số key/keys"
        code, resp = send_with_key_adapt({"keys": keys_list}, "key")
        if code in (400, 422):
            joined = "+".join(keys_list)
            code2, resp2 = send_with_key_adapt({"key": joined}, "key")
            if 200 <= code2 < 300:
                return code2, resp2
        return code, resp

    if kind == "scroll":
        x = int(act.get("x", 640))
        y = int(act.get("y", 360))
        dy = compute_dy(act)
        payload = {"x": x, "y": y, "dy": dy}
        if "dx" in act and act["dx"] is not None:
            payload["dx"] = int(act["dx"])
        code, resp = send_with_key_adapt(payload, "scroll")
        if code in (400, 422):
            code2, resp2 = send_with_key_adapt({"x": x, "y": y, "delta_y": dy}, "scroll")
            if 200 <= code2 < 300:
                return code2, resp2
        return code, resp

    if kind == "drag":
        x1 = int(act.get("x1", act.get("from_x", act.get("x", 0))))
        y1 = int(act.get("y1", act.get("from_y", act.get("y", 0))))
        x2 = int(act.get("x2", act.get("to_x", 0)))
        y2 = int(act.get("y2", act.get("to_y", 0)))
        code, resp = send_with_key_adapt({"x1": x1, "y1": y1, "x2": x2, "y2": y2}, "drag")
        if code in (400, 422):
            code2, resp2 = send_with_key_adapt({"from_x": x1, "from_y": y1, "to_x": x2, "to_y": y2}, "drag")
            if 200 <= code2 < 300:
                return code2, resp2
            code3, resp3 = send_with_key_adapt({"start_x": x1, "start_y": y1, "end_x": x2, "end_y": y2}, "drag")
            if 200 <= code3 < 300:
                return code3, resp3
        return code, resp

    raw_clean = {k: v for k, v in act.items() if k not in ("action", "type") and v is not None}
    return send_with_key_adapt(raw_clean, kind)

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

    if kind in ("clear_and_type", "clear"):
        if "x" in act and "y" in act:
            cx, cy = int(act["x"]), int(act["y"])
            last_click = [cx, cy]
            c_code, c_resp = exec_single_primitive("click", {"x": cx, "y": cy})
            if not (200 <= c_code < 300):
                all_ok = False
                logs.append(f"#{idx+1}: {kind} click LỖI HTTP {c_code}: {c_resp[:200]}")
                break
            time.sleep(0.10)
        exec_single_primitive("key", {"keys": ["ctrl", "a"]})
        time.sleep(0.05)
        exec_single_primitive("key", {"keys": ["BackSpace"]})
        time.sleep(0.05)
        exec_single_primitive("key", {"keys": ["End"]})
        exec_single_primitive("key", {"keys": ["shift", "Home"]})
        exec_single_primitive("key", {"keys": ["BackSpace"]})
        text_val = str(act.get("text", ""))
        if kind == "clear_and_type" and text_val:
            time.sleep(0.06)
            t_code, t_resp = exec_single_primitive("type", {"text": text_val})
            if not (200 <= t_code < 300):
                all_ok = False
                logs.append(f"#{idx+1}: {kind} type LỖI HTTP {t_code}: {t_resp[:200]}")
                break
        if kind == "clear_and_type" and act.get("press_enter"):
            time.sleep(0.06)
            exec_single_primitive("key", {"keys": ["Return"]})
        logs.append(f"#{idx+1}: {kind} OK")
        time.sleep(0.15)
        continue

    if kind in ("click", "double_click", "triple_click") and "x" in act and "y" in act:
        last_click = [int(act["x"]), int(act["y"])]

    code, resp = exec_single_primitive(kind, act)
    if 200 <= code < 300:
        logs.append(f"#{idx+1}: {kind} OK")
    else:
        all_ok = False
        logs.append(f"#{idx+1}: {kind} LỖI HTTP {code}: {resp[:240]}")
        break
    time.sleep(0.15)

shot_b64 = ""
shot_err = ""
if take_shot:
    if wait_after > 0:
        time.sleep(min(wait_after, 8.0))
    try:
        req = urllib.request.Request(f"{base_url}/v1/screenshot", headers=headers_auth, method="GET")
        with urllib.request.urlopen(req, timeout=20) as r:
            shot_b64 = base64.b64encode(r.read()).decode("ascii")
    except Exception as e:
        all_ok = False
        shot_err = f"Lỗi chụp màn hình: {type(e).__name__}: {e}"

print(json.dumps({
    "ok": all_ok,
    "logs": logs,
    "last_click": last_click,
    "screenshot_b64": shot_b64,
    "screenshot_error": shot_err,
}, ensure_ascii=False))
"""


class HttpGuiTools:
    """Unified GUI tool adapter for `http://gui.local:8000` virtual desktop tasks."""

    def __init__(
        self,
        environment: BaseEnvironment,
        *,
        base_url: str = "http://gui.local:8000",
        token_path: str = "/app/.gui_token",
    ) -> None:
        self.environment = environment
        self.base_url = base_url.rstrip("/")
        self.token_path = token_path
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
        encoded = base64.b64encode(_HTTP_GUI_BATCH_SCRIPT.encode("utf-8")).decode("ascii")
        actions_b64 = base64.b64encode(json.dumps(actions, ensure_ascii=False).encode("utf-8")).decode("ascii")
        cmd = (
            f"python3 -c \"import base64, sys; "
            f"sys.argv = ['gui', {self.base_url!r}, {self.token_path!r}, "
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
        """Capture current HTTP desktop screenshot with optional 100px grid and crop zoom."""
        data = await self._run_batch([], take_screenshot=True, wait_after_sec=0.0)
        shot_b64 = str(data.get("screenshot_b64") or "")
        if not shot_b64:
            return ToolResult(
                tool_name="gui_observe",
                ok=False,
                output=f"Không chụp được màn hình HTTP GUI: {data.get('screenshot_error') or 'unknown'}",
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
            output=f"Ảnh màn hình HTTP GUI ({w}x{h}, lưới tọa độ 100px{crop_note}).",
            image_data_url=data_url,
            metadata={"width": w, "height": h, "backend": "http_gui"},
        )

    async def gui_act(
        self,
        actions: list[dict[str, Any]] | str,
        take_screenshot: bool = True,
        wait_after_sec: float = 0.7,
        show_grid: bool = True,
    ) -> ToolResult:
        """Execute a batch of 1..8 GUI actions and return the updated gridded screenshot."""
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
        summary = " | ".join(logs) if logs else "(đã gửi thao tác)"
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
                        f"\n⚠️ [CẢNH BÁO MÀN HÌNH KHÔNG ĐỔI (diff={diff_ratio * 100:.2f}%, lần #{self._unchanged_streak})]: "
                        "Thao tác vừa rồi KHÔNG tạo ra thay đổi hình ảnh nào! Rất có thể tọa độ click lệch nút, "
                        "cần cuộn trang trước, hoặc phần tử chưa có focus. Hãy dùng `gui_observe(crop=...)` "
                        "soi lại tọa độ hoặc đổi chiến lược thay vì lặp lại thao tác cũ."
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
            summary += f"\nẢnh màn hình sau thao tác ({w}x{h}, dấu tròn đỏ = vị trí click gần nhất).{diff_note}"
        elif data.get("screenshot_error"):
            summary += f"\nCảnh báo chụp ảnh: {data['screenshot_error']}"

        return ToolResult(
            tool_name="gui_act",
            ok=bool(data.get("ok")),
            output=summary,
            image_data_url=image_url,
            metadata={
                "backend": "http_gui",
                "actions_count": len(capped),
                "visual_stall_streak": self._unchanged_streak,
            },
        )
