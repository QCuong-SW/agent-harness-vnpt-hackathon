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
        self._deadline_targets: list[Any] = []

    def bind_deadline_target(self, target: Any) -> None:
        if hasattr(target, "set_task_deadline") and target not in self._deadline_targets:
            self._deadline_targets.append(target)

    def set_task_deadline(self, deadline_monotonic: float | None) -> None:
        for target in self._deadline_targets:
            target.set_task_deadline(deadline_monotonic)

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
    registry.bind_deadline_target(shell_tools)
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
            "kiểm tra file đầu ra /app/output/ hoặc công cụ hệ thống sẵn có "
            "(container không có mạng ngoài, không dùng pip/apt — ưu tiên dùng `/tmp/_cr_helpers.py`)."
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
    registry.bind_deadline_target(document_tools)
    registry.bind_deadline_target(vision_tools)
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
    registry.register(
        name="inspect_images_batch",
        description=(
            "Soi song song nhiều tệp ảnh chứng từ/hóa đơn hoặc tệp PDF scan 1–6 trang (tối đa 16 tệp/lần) "
            "bằng Vision sub-agent tách biệt ngữ cảnh — NHANH GẤP 4 LẦN so với gọi lẻ `inspect_image` từng tệp. "
            "LUÔN ƯU TIÊN DÙNG khi cần đọc từ 2 tệp ảnh hoặc nhiều tệp PDF scan trở lên."
        ),
        parameters={
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Đường dẫn tuyệt đối tới tệp ảnh hoặc PDF scan."},
                            "question": {"type": "string", "description": "Câu hỏi riêng cho tệp này (tùy chọn)."},
                            "crop": {
                                "type": "array",
                                "items": {"type": "number"},
                                "description": "Vùng cắt [x1, y1, x2, y2] (tùy chọn).",
                            },
                            "high_precision": {
                                "type": "boolean",
                                "description": "Đặt true riêng cho tệp viết tay/chữ mờ (tùy chọn).",
                            },
                        },
                        "required": ["path"],
                    },
                    "description": "Danh sách các tệp ảnh hoặc PDF scan cần đọc song song.",
                },
                "question": {
                    "type": "string",
                    "description": "Yêu cầu trích xuất chung áp dụng cho mọi ảnh không khai báo `question` riêng.",
                },
                "high_precision": {
                    "type": "boolean",
                    "description": "Đặt true với chữ viết tay, số nhỏ hoặc cần soi kỹ con dấu đỏ/chữ ký bằng V Pro.",
                },
            },
            "required": ["items"],
        },
        handler=vision_tools.inspect_images_batch,
    )
    registry.register(
        name="analyze_large_text",
        description=(
            "Đọc và trích xuất thông tin từ tệp văn bản/log/HTML/CSV/JSON/GZ/DOCX/PPTX/EML dung lượng lớn "
            "(tới 240,000 ký tự) bằng V Flash 128K tách biệt ngữ cảnh, không làm phình cửa sổ token chính."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Đường dẫn tuyệt đối tới tệp trong container.",
                },
                "question": {
                    "type": "string",
                    "description": "Yêu cầu trích xuất cụ thể (mã lỗi, bản ghi, trường JSON, tổng hợp).",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Số ký tự tối đa đọc vào (mặc định 240000).",
                },
            },
            "required": ["path", "question"],
        },
        handler=document_tools.analyze_large_text,
    )


def register_gui_tools(registry: ToolRegistry, gui_tools: Any) -> None:
    """Register Stage 3 GUI tools (gui_observe + gui_act) only on GUI task containers."""
    registry.bind_deadline_target(gui_tools)
    registry.register(
        name="gui_observe",
        description=(
            "Chụp ảnh màn hình hiện tại của phần mềm GUI kèm lưới tọa độ 100px (trục X ngang, Y dọc). "
            "Có thể truyền `crop=[x1, y1, x2, y2]` để phóng to đọc kỹ bảng số, con dấu, chữ ký trên màn hình."
        ),
        parameters={
            "type": "object",
            "properties": {
                "crop": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "Vùng cắt tùy chọn [x1, y1, x2, y2] theo pixel gốc hoặc tỷ lệ 0..1.",
                },
                "show_grid": {
                    "type": "boolean",
                    "description": "Hiển thị lưới tọa độ 100px (mặc định true; đặt false khi zoom đọc chữ nhỏ).",
                },
            },
            "required": [],
        },
        handler=gui_tools.gui_observe,
    )
    registry.register(
        name="gui_act",
        description=(
            "Thực thi một chuỗi 1–8 thao tác GUI liên tiếp rồi tự động chụp lại màn hình mới kèm lưới tọa độ 100px "
            "(dấu tròn đỏ đánh dấu vị trí click gần nhất). "
            "Các loại thao tác chuẩn: "
            "{'type':'clear_and_type','x':X,'y':Y,'text':'chuỗi UTF-8','press_enter':false} (KHUYÊN DÙNG cho mọi ô nhập liệu; đặt press_enter=true cho thanh URL/tìm kiếm), "
            "{'type':'click','x':X,'y':Y}, {'type':'double_click','x':X,'y':Y}, {'type':'triple_click','x':X,'y':Y}, "
            "{'type':'drag','x1':X1,'y1':Y1,'x2':X2,'y2':Y2}, "
            "{'type':'type','text':'chuỗi UTF-8 có dấu'}, "
            "{'type':'key','key':'Return'|'Tab'|'Escape'|'Page_Down'|'Page_Up'|'BackSpace'}, "
            "{'type':'scroll','x':X,'y':Y,'direction':'down'|'up','amount':5}, "
            "{'type':'wait','seconds':1.0}."
        ),
        parameters={
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Danh sách 1–8 thao tác JSON cần thực hiện tuần tự.",
                },
                "take_screenshot": {
                    "type": "boolean",
                    "description": "Tự động chụp ảnh màn hình sau chuỗi thao tác (mặc định true).",
                },
                "wait_after_sec": {
                    "type": "number",
                    "description": "Số giây chờ giao diện/PDF cập nhật trước khi chụp ảnh (mặc định 1.0).",
                },
                "show_grid": {
                    "type": "boolean",
                    "description": "Kẻ lưới tọa độ 100px lên ảnh trả về (mặc định true).",
                },
            },
            "required": ["actions"],
        },
        handler=gui_tools.gui_act,
    )
