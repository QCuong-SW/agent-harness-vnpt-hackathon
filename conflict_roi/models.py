"""Shared data structures and enums across the Conflict-Roi Harness."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class TaskMode(StrEnum):
    """Detected execution modality for the task container."""

    CLI_WEB = "cli_web"
    HTTP_GUI = "http_gui"
    X11_GUI = "x11_gui"


class ModelTier(StrEnum):
    """Logical routing tiers mapped to VNPT AI's 3 official models."""

    FLASH = "flash"
    SWIFT = "swift"
    PRO = "pro"


@dataclass(slots=True)
class FileSummary:
    """Compact summary of an input file discovered during Phase 0 Recon."""

    path: str
    size_bytes: int
    kind: str
    preview: str = ""


@dataclass(slots=True)
class ReconReport:
    """Result of Phase 0 Zero-Token container reconnaissance."""

    mode: TaskMode = TaskMode.CLI_WEB
    has_session_cookie: bool = False
    has_gui_token: bool = False
    has_x11_display: bool = False
    workdir: str = "/app"
    files: list[FileSummary] = field(default_factory=list)
    internal_hosts: list[str] = field(default_factory=list)
    web_overviews: dict[str, str] = field(default_factory=dict)
    installed_tools: dict[str, bool] = field(default_factory=dict)
    baseline_hashes: dict[str, str] = field(default_factory=dict)
    raw_error: str | None = None

    def to_prompt_text(self, max_files: int = 80) -> str:
        """Render a compact, token-efficient summary for the initial LLM prompt."""
        lines = [
            f"- Chế độ môi trường phát hiện: `{self.mode.value}`",
            f"- Thư mục làm việc: `{self.workdir}`",
            f"- Cookie phiên `/app/.session`: {'CÓ' if self.has_session_cookie else 'KHÔNG'}",
            f"- Token GUI `/app/.gui_token` (`http://gui.local:8000`): {'CÓ' if self.has_gui_token else 'KHÔNG'}",
            f"- X11 Display (`DISPLAY=:99`): {'CÓ' if self.has_x11_display else 'KHÔNG'}",
        ]
        if self.internal_hosts:
            lines.append(f"- Dịch vụ nội bộ trong `/etc/hosts`: {', '.join(self.internal_hosts)}")
        if self.web_overviews:
            lines.append("- Khảo sát nhanh trang chủ Web nội bộ (GET chỉ đọc, 0 token):")
            for url, summary in list(self.web_overviews.items())[:5]:
                lines.append(f"  * `{url}` — {summary}")
        available = sorted(k for k, ok in self.installed_tools.items() if ok)
        if available:
            lines.append(f"- Công cụ/thư viện sẵn có: {', '.join(available)}")
        if self.files:
            lines.append(f"- Danh sách tệp trong container ({len(self.files)} tệp):")
            for item in self.files[:max_files]:
                entry = f"  * `{item.path}` ({item.size_bytes}B, {item.kind})"
                if item.preview:
                    entry += f" — {item.preview}"
                lines.append(entry)
            if len(self.files) > max_files:
                lines.append(f"  * ... (+{len(self.files) - max_files} tệp khác)")
        else:
            lines.append("- Không phát hiện tệp dữ liệu cục bộ dưới `/app/files` (kiểm tra Web/GUI/thư mục khác).")
        if self.raw_error:
            lines.append(f"- Lưu ý recon: {self.raw_error}")
        return "\n".join(lines)


@dataclass(slots=True)
class ToolResult:
    """Normalized return value from any Harness tool execution."""

    tool_name: str
    ok: bool
    output: str
    image_data_url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TokenUsage:
    """Per-call token accounting."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass(slots=True)
class LLMResult:
    """Normalized LLM completion output from VNPTLLMRouter."""

    response_id: str
    model: str
    tier: ModelTier
    content: str | None
    reasoning_content: str | None
    tool_calls: list[dict[str, Any]]
    finish_reason: str | None
    usage: TokenUsage
    raw_message: dict[str, Any]


@dataclass(slots=True)
class VerificationReport:
    """Result of Phase 2 Gate Guardrail & Output Contract verification."""

    passed: bool
    read_only_intact: bool
    tampered_files: list[str] = field(default_factory=list)
    output_files: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    def to_feedback_text(self) -> str:
        lines = [
            f"Kết quả kiểm toán tự động: {'ĐẠT' if self.passed else 'CẦN SỬA NGAY'}",
            f"- Bảo toàn dữ liệu gốc (`/app/files`, `/app/du_lieu_cu`): {'OK' if self.read_only_intact else 'VI PHẠM'}",
            f"- Tệp trong `/app/output/`: {', '.join(self.output_files) if self.output_files else '(trống)'}",
        ]
        if self.tampered_files:
            lines.append(f"- Tệp gốc bị thay đổi/thêm/xóa: {', '.join(self.tampered_files[:10])}")
        for issue in self.issues:
            lines.append(f"- Vấn đề cần khắc phục: {issue}")
        return "\n".join(lines)
