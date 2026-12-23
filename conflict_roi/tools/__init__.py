"""OpenAI tool schema definitions and resilient JSON argument dispatcher."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from conflict_roi.models import ToolResult

ToolHandler = Callable[..., Awaitable[ToolResult]]


class ToolRegistry:
    """Holds active OpenAI tool schemas and dispatches model tool_calls safely."""

    def __init__(self) -> None:
        self._schemas: list[dict[str, Any]] = []
        self._handlers: dict[str, ToolHandler] = {}

    def register(
        self,
        *,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: ToolHandler,
    ) -> None:
        self._schemas.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": parameters,
                },
            }
        )
        self._handlers[name] = handler

    @property
    def schemas(self) -> list[dict[str, Any]]:
        return list(self._schemas)

    async def dispatch(self, name: str, raw_arguments: str | dict[str, Any]) -> ToolResult:
        """Parse arguments defensively and execute the requested tool without crashing."""
        handler = self._handlers.get(name)
        if handler is None:
            available = ", ".join(sorted(self._handlers))
            return ToolResult(
                tool_name=name,
                ok=False,
                output=f"Lỗi: không có công cụ '{name}'. Công cụ hợp lệ: {available}.",
            )

        if isinstance(raw_arguments, dict):
            args = raw_arguments
        else:
            try:
                parsed = json.loads(raw_arguments or "{}")
                if not isinstance(parsed, dict):
                    raise ValueError("arguments phải là JSON object")
                args = parsed
            except (ValueError, TypeError) as exc:
                return ToolResult(
                    tool_name=name,
                    ok=False,
                    output=(
                        f"Lỗi định dạng JSON tham số cho `{name}`: {exc}. "
                        "Hãy kiểm tra lại cú pháp JSON và gọi lại công cụ."
                    ),
                )

        try:
            return await handler(**args)
        except TypeError as exc:
            return ToolResult(
                tool_name=name,
                ok=False,
                output=(
                    f"Lỗi sai tên hoặc thiếu tham số khi gọi `{name}`: {exc}. "
                    "Hãy đối chiếu lại định nghĩa tham số và gọi lại."
                ),
            )
        except Exception as exc:
            return ToolResult(
                tool_name=name,
                ok=False,
                output=f"Lỗi khi thực thi `{name}` ({type(exc).__name__}): {exc}",
            )


def register_core_shell_tools(registry: ToolRegistry, shell_tools: Any) -> None:
    """Register Stage 1 Code-First tools (run_python + run_shell)."""
    registry.register(
        name="run_python",
        description=(
            "Ghi và chạy một script Python 3 bên trong container (tự động lưu vào /tmp/). "
            "ƯU TIÊN DÙNG cho mọi tính toán số liệu, lọc bảng, đọc/ghi Excel/CSV/JSON/XML/GZ, "
            "gọi HTTP nội bộ (đọc cookie ở /app/.session) để đảm bảo chính xác tuyệt đối 100%."
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Mã nguồn Python 3 hoàn chỉnh cần chạy.",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Thời gian chờ tối đa (giây, mặc định 90).",
                },
            },
            "required": ["code"],
        },
        handler=shell_tools.run_python,
    )
    registry.register(
        name="run_shell",
        description=(
            "Chạy một lệnh shell (bash) ngắn trong container để kiểm tra thư mục, "
            "kiểm tra file đầu ra /app/output/, hoặc cài gói qua pip/apt trong phạm vi cho phép."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Lệnh bash cần chạy.",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Thời gian chờ tối đa (giây, mặc định 60).",
                },
            },
            "required": ["command"],
        },
        handler=shell_tools.run_shell,
    )


def register_document_and_vision_tools(
    registry: ToolRegistry,
    document_tools: Any,
    vision_tools: Any,
) -> None:
    """Register Stage 2 multimodal tools (read_pdf + inspect_image)."""
    registry.register(
        name="read_pdf",
        description=(
            "Đọc nội dung và bảng biểu của tệp PDF trong container. "
            "Mặc định trích xuất text nhanh; tự động chuyển sang Vision nếu là PDF scan, "
            "hoặc đặt `use_vision=true` khi cần kiểm tra con dấu đỏ, chữ ký, dấu ✓/✗."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Đường dẫn tuyệt đối tới tệp PDF trong container (vd: /app/files/quy_che.pdf).",
                },
                "pages": {
                    "type": "string",
                    "description": "Các trang cần đọc: 'all', '1-3', hoặc '1,3,5' (mặc định 'all').",
                },
                "use_vision": {
                    "type": "boolean",
                    "description": "Bật true nếu cần đọc hình ảnh/con dấu/chữ ký/dấu tích trong PDF.",
                },
                "question": {
                    "type": "string",
                    "description": "Câu hỏi cụ thể khi đọc bằng Vision (tùy chọn).",
                },
            },
            "required": ["path"],
        },
        handler=document_tools.read_pdf,
    )
    registry.register(
        name="inspect_image",
        description=(
            "Soi và đọc chính xác tệp ảnh trong container (hóa đơn bán lẻ, phiếu thu viết tay, "
            "bảng ảnh có dấu ✓/✗, giấy chứng nhận có con dấu đỏ) bằng Vision sub-agent tách biệt ngữ cảnh. "
            "Hỗ trợ crop vùng cần soi rõ và chế độ `high_precision=true` cho chữ viết tay/số nhỏ."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Đường dẫn tuyệt đối tới tệp ảnh trong container.",
                },
                "question": {
                    "type": "string",
                    "description": "Yêu cầu trích xuất cụ thể (nêu rõ các trường cần đọc, định dạng JSON/bảng).",
                },
                "crop": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "Vùng cắt tùy chọn [x1, y1, x2, y2] (pixel hoặc tỷ lệ 0..1).",
                },
                "high_precision": {
                    "type": "boolean",
                    "description": "Đặt true với hóa đơn viết tay, chữ nhỏ, hoặc cần soi con dấu/chữ ký kỹ bằng V Pro.",
                },
            },
            "required": ["path", "question"],
        },
        handler=vision_tools.inspect_image,
    )
