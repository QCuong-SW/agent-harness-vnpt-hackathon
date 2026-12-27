"""Deterministic Python and Shell execution tools inside the task container."""

from __future__ import annotations

import base64
import re
import time

from harbor.environments.base import BaseEnvironment

from conflict_roi.models import TaskMode, ToolResult

_HTTP_GUI_ISOLATED_NET_RE = re.compile(
    r"(\.gui_token|gui\.local|\b(?:erp|mail|shop|hr|crm|app|web|portal|api)\.local\b)",
    re.IGNORECASE,
)
_X11_DIRECT_BYPASS_RE = re.compile(r"\b(xdotool|import\s+-window)\b")


def truncate_output(text: str, max_chars: int = 5000) -> str:
    """Keep head and tail of long command output to protect the 64K context window."""
    if len(text) <= max_chars:
        return text
    half = max(200, (max_chars - 120) // 2)
    omitted = len(text) - (2 * half)
    return (
        f"{text[:half]}\n"
        f"... [đã rút gọn {omitted} ký tự ở giữa để tiết kiệm token; "
        f"dùng run_python lọc dữ liệu nếu cần chi tiết] ...\n"
        f"{text[-half:]}"
    )


class ShellTools:
    """Container execution tools favoring Code-First Determinism (run_python + run_shell)."""

    def __init__(
        self,
        environment: BaseEnvironment,
        *,
        mode: TaskMode = TaskMode.CLI_WEB,
        max_stdout_chars: int = 5000,
        shell_timeout_sec: int = 60,
        python_timeout_sec: int = 90,
    ) -> None:
        self.environment = environment
        self.mode = mode
        self.max_stdout_chars = max_stdout_chars
        self.shell_timeout_sec = shell_timeout_sec
        self.python_timeout_sec = python_timeout_sec
        self._py_counter = 0
        self._task_deadline_monotonic: float | None = None

    def set_task_deadline(self, deadline_monotonic: float | None) -> None:
        """Bind tool execution timeouts to the active trial's hard deadline."""
        self._task_deadline_monotonic = deadline_monotonic

    def _clamp_timeout(self, requested: int) -> int:
        eff = min(max(5, int(requested)), 240)
        if self._task_deadline_monotonic is not None:
            rem = max(0.0, self._task_deadline_monotonic - time.monotonic())
            eff = min(eff, max(5, int(rem - 13.0)))
        return eff

    def _check_modality_guard(self, tool_name: str, payload: str) -> ToolResult | None:
        """Fail fast (0.01s) when GUI tasks attempt impossible network/X11 bypasses."""
        if self.mode == TaskMode.HTTP_GUI and _HTTP_GUI_ISOLATED_NET_RE.search(payload):
            return ToolResult(
                tool_name=tool_name,
                ok=False,
                output=(
                    "CHẶN NHANH (KIẾN TRÚC MẠNG CÔ LẬP HTTP_GUI): Trong chế độ `http_gui`, máy chủ Web/ERP/Mail "
                    "(`*.local:8080`) và trình duyệt Chromium chạy ở container `gui` tách biệt hoàn toàn về mạng "
                    "và ổ đĩa — container hiện tại KHÔNG THỂ `curl`, phân giải DNS hay tải tệp trực tiếp từ đó. "
                    "Hãy dùng `gui_act` và `gui_observe(show_grid=false, crop=[...])` để xem trang/đọc PDF ngay "
                    "trên tab trình duyệt; chỉ dùng `run_python` để tính toán số liệu và ghi `/app/output/`."
                ),
            )
        if self.mode == TaskMode.X11_GUI and _X11_DIRECT_BYPASS_RE.search(payload):
            return ToolResult(
                tool_name=tool_name,
                ok=False,
                output=(
                    "CHẶN NHANH (CHẾ ĐỘ X11_GUI): Không gọi trực tiếp `xdotool`/`import` qua shell. "
                    "Hãy dùng `gui_observe` và `gui_act` (hỗ trợ `clear_and_type` xử lý chuẩn ô nhập Tkinter + lưới tọa độ)."
                ),
            )
        return None

    async def run_shell(self, command: str, timeout_sec: int | None = None) -> ToolResult:
        """Execute a bash command inside the container and return truncated stdout/stderr."""
        if not command or not command.strip():
            return ToolResult(tool_name="run_shell", ok=False, output="Lỗi: tham số command rỗng.")
        blocked = self._check_modality_guard("run_shell", command)
        if blocked is not None:
            return blocked
        eff_timeout = self._clamp_timeout(int(timeout_sec or self.shell_timeout_sec))
        try:
            res = await self.environment.exec(command, timeout_sec=eff_timeout)
        except Exception as exc:
            return ToolResult(
                tool_name="run_shell",
                ok=False,
                output=f"Lỗi thực thi lệnh shell ({type(exc).__name__}): {exc}",
            )

        stdout = (res.stdout or "").strip()
        stderr = (res.stderr or "").strip()
        parts = [f"exit_code={res.return_code}"]
        if stdout:
            parts.append("STDOUT:\n" + truncate_output(stdout, self.max_stdout_chars))
        if stderr:
            parts.append("STDERR:\n" + truncate_output(stderr, max(1500, self.max_stdout_chars // 2)))
        if not stdout and not stderr:
            parts.append("(không có output)")
        return ToolResult(
            tool_name="run_shell",
            ok=res.return_code == 0,
            output="\n".join(parts),
            metadata={"return_code": res.return_code},
        )

    async def run_python(self, code: str, timeout_sec: int | None = None) -> ToolResult:
        """Upload a Python script to /tmp via base64 (zero escaping bugs) and run it."""
        if not code or not code.strip():
            return ToolResult(tool_name="run_python", ok=False, output="Lỗi: tham số code rỗng.")
        blocked = self._check_modality_guard("run_python", code)
        if blocked is not None:
            return blocked
        self._py_counter += 1
        script_path = f"/tmp/_cr_step_{self._py_counter}.py"
        encoded = base64.b64encode(code.encode("utf-8")).decode("ascii")
        eff_timeout = self._clamp_timeout(int(timeout_sec or self.python_timeout_sec))

        cmd = (
            f"python3 -c \"import base64, pathlib; "
            f"pathlib.Path('{script_path}').write_bytes(base64.b64decode('{encoded}'))\" "
            f"&& python3 {script_path}"
        )
        try:
            res = await self.environment.exec(cmd, timeout_sec=eff_timeout)
        except Exception as exc:
            return ToolResult(
                tool_name="run_python",
                ok=False,
                output=f"Lỗi thực thi Python ({type(exc).__name__}): {exc}",
            )

        stdout = (res.stdout or "").strip()
        stderr = (res.stderr or "").strip()
        parts = [f"script={script_path} exit_code={res.return_code}"]
        if stdout:
            parts.append("STDOUT:\n" + truncate_output(stdout, self.max_stdout_chars))
        if stderr:
            parts.append("STDERR:\n" + truncate_output(stderr, max(2000, self.max_stdout_chars // 2)))
        if not stdout and not stderr:
            parts.append("(chạy thành công, không có output)")
        return ToolResult(
            tool_name="run_python",
            ok=res.return_code == 0,
            output="\n".join(parts),
            metadata={"return_code": res.return_code, "script_path": script_path},
        )
