"""HTTP Virtual Desktop GUI adapter (`http://gui.local:8000`, 1280x720).

Powers the 11 `track2-gui-desktop` tasks where Chromium runs on an isolated
desktop container accessible strictly through:
- GET  http://gui.local:8000/v1/screenshot  (Authorization: Bearer <token>)
- POST http://gui.local:8000/v1/action      (JSON: click, double_click, drag, type, key, scroll, wait)
"""

from __future__ import annotations

import base64
import json
from typing import Any

from harbor.environments.base import BaseEnvironment

from conflict_roi.models import ToolResult
from conflict_roi.tools.vision import draw_coordinate_grid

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

def normalize_payload(act: dict, key_name: str) -> dict:
    p = {k: v for k, v in act.items() if k not in ("action", "type") and v is not None}
    kind = str(act.get("action") or act.get("type") or "").strip().lower()
    p[key_name] = kind
    return p

logs = []
all_ok = True
last_click = None
preferred_key = "type"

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

    if kind in ("click", "double_click") and "x" in act and "y" in act:
        last_click = [int(act["x"]), int(act["y"])]

    payload = normalize_payload(act, preferred_key)
    code, resp = post_action(payload)
    # Auto-adapt between {"type": ...} and {"action": ...} if server rejects field name
    if code in (400, 422):
        alt_key = "action" if preferred_key == "type" else "type"
        code2, resp2 = post_action(normalize_payload(act, alt_key))
        if 200 <= code2 < 300:
            preferred_key = alt_key
            code, resp = code2, resp2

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
        time.sleep(min(wait_after, 5.0))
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
        res = await self.environment.exec(cmd, timeout_sec=60)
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
        actions: list[dict[str, Any]],
        take_screenshot: bool = True,
        wait_after_sec: float = 0.6,
        show_grid: bool = True,
    ) -> ToolResult:
        """Execute a batch of 1..6 GUI actions and return the updated gridded screenshot."""
        if not actions or not isinstance(actions, list):
            return ToolResult(
                tool_name="gui_act",
                ok=False,
                output="Lỗi: `actions` phải là danh sách 1–6 thao tác JSON (click, double_click, drag, type, key, scroll, wait).",
            )
        capped = actions[:6]
        data = await self._run_batch(
            capped,
            take_screenshot=take_screenshot,
            wait_after_sec=max(0.0, min(float(wait_after_sec), 5.0)),
        )
        if isinstance(data.get("last_click"), list) and len(data["last_click"]) == 2:
            self._last_click = (int(data["last_click"][0]), int(data["last_click"][1]))

        logs = [str(x) for x in (data.get("logs") or [])]
        summary = " | ".join(logs) if logs else "(đã gửi thao tác)"
        shot_b64 = str(data.get("screenshot_b64") or "")
        image_url: str | None = None

        if take_screenshot and shot_b64:
            raw_png = base64.b64decode(shot_b64)
            image_url, (w, h) = draw_coordinate_grid(
                raw_png,
                step=100,
                last_click=self._last_click,
                show_grid=show_grid,
            )
            summary += f"\nẢnh màn hình sau thao tác ({w}x{h}, dấu tròn đỏ = vị trí click gần nhất)."
        elif data.get("screenshot_error"):
            summary += f"\nCảnh báo chụp ảnh: {data['screenshot_error']}"

        return ToolResult(
            tool_name="gui_act",
            ok=bool(data.get("ok")),
            output=summary,
            image_data_url=image_url,
            metadata={"backend": "http_gui", "actions_count": len(capped)},
        )
