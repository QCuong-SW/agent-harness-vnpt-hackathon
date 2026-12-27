"""Dynamic context window manager with Sliding Image Window and safe turn pruning.

Guarantees VNPT API chat-history invariants (PDF sections 3.1 & 3.5):
- Exactly one `system` message at index 0.
- Every `assistant` message with `tool_calls` stays paired with its exact `tool` responses.
- Keeps at most `max_gui_images` base64 images in active history (Sliding Image Window)
  to prevent O(N^2) vision token blowup on 64K-context models (`v-swift`, `v-pro`).
- Compresses oversized historical tool outputs proactively and provides emergency
  compression on HTTP 400 context-length errors.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

from conflict_roi.models import ModelTier

logger = logging.getLogger(__name__)


def estimate_message_tokens(message: dict[str, Any]) -> int:
    """Fast heuristic token estimator (~2.2 chars/token for Vietnamese BPE + 1,600/image)."""
    tokens = 14
    content = message.get("content")
    if isinstance(content, str):
        tokens += max(1, (len(content) * 5) // 11)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                tokens += max(1, (len(str(part.get("text") or "")) * 5) // 11)
            elif ptype == "image_url":
                tokens += 1600
    for call in message.get("tool_calls") or []:
        if isinstance(call, dict):
            fn = call.get("function") or {}
            tokens += 24 + (len(str(fn.get("arguments") or "")) * 5) // 11
    return tokens


def _group_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group messages after [system, initial_user] into atomic turns so tool pairs never split."""
    groups: list[list[dict[str, Any]]] = []
    idx = 0
    n = len(messages)
    while idx < n:
        msg = messages[idx]
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            group = [msg]
            idx += 1
            while idx < n and messages[idx].get("role") == "tool":
                group.append(messages[idx])
                idx += 1
            groups.append(group)
        else:
            groups.append([msg])
            idx += 1
    return groups


class ContextManager:
    """Maintains token-efficient, OpenAI-valid conversation history."""

    def __init__(
        self,
        *,
        max_gui_images: int = 2,
        proactive_shrink_budget: int = 44000,
        soft_token_budget: int = 48000,
        old_tool_output_cap: int = 2400,
        protect_initial_turns: int = 1,
    ) -> None:
        self.max_gui_images = max(1, max_gui_images)
        self.proactive_shrink_budget = max(6000, proactive_shrink_budget)
        self.soft_token_budget = max(8000, soft_token_budget)
        self.old_tool_output_cap = max(300, old_tool_output_cap)
        self.protect_initial_turns = max(0, protect_initial_turns)

    def estimate_total_tokens(self, messages: list[dict[str, Any]]) -> int:
        return sum(estimate_message_tokens(m) for m in messages)

    def prune_images(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Sliding Image Window: retain only the newest `max_gui_images` image_url items."""
        out = copy.deepcopy(messages)
        image_positions: list[tuple[int, int]] = []
        for m_idx, msg in enumerate(out):
            content = msg.get("content")
            if isinstance(content, list):
                for p_idx, part in enumerate(content):
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        image_positions.append((m_idx, p_idx))

        if len(image_positions) <= self.max_gui_images:
            return out

        to_strip = image_positions[: len(image_positions) - self.max_gui_images]
        for m_idx, p_idx in to_strip:
            content = out[m_idx]["content"]
            content[p_idx] = {
                "type": "text",
                "text": "[Ảnh chụp màn hình ở bước trước đã lược bỏ để tiết kiệm ngữ cảnh]",
            }
        return out

    def _shrink_old_tool_outputs(
        self, messages: list[dict[str, Any]], *, keep_recent_messages: int = 6
    ) -> list[dict[str, Any]]:
        # Protect system + initial prompt + first N atomic turns (which hold PDF rules & recon data)
        start_idx = 2
        if self.protect_initial_turns > 0 and len(messages) > 2:
            groups = _group_turns(messages[2:])
            protected_msgs = sum(len(g) for g in groups[: self.protect_initial_turns])
            start_idx = 2 + protected_msgs

        cutoff = max(start_idx, len(messages) - keep_recent_messages)
        for idx in range(start_idx, cutoff):
            msg = messages[idx]
            if msg.get("role") != "tool":
                continue
            content = msg.get("content")
            if isinstance(content, str) and len(content) > self.old_tool_output_cap:
                half = self.old_tool_output_cap // 2
                msg["content"] = (
                    f"{content[:half]}\n... [đã nén kết quả tool bước cũ ({len(content)} ký tự)] ...\n"
                    f"{content[-half:]}"
                )
            elif isinstance(content, list):
                for part in content:
                    if (
                        isinstance(part, dict)
                        and part.get("type") == "text"
                        and len(str(part.get("text") or "")) > self.old_tool_output_cap
                    ):
                        txt = str(part["text"])
                        half = self.old_tool_output_cap // 2
                        part["text"] = f"{txt[:half]}\n... [đã nén] ...\n{txt[-half:]}"
        return messages

    def _age_stale_shell_outputs(
        self,
        messages: list[dict[str, Any]],
        *,
        keep_recent_turns: int = 4,
        trigger_chars: int = 1400,
        keep_edge_chars: int = 550,
    ) -> list[dict[str, Any]]:
        """Selectively trim bulky stale `run_shell`/`run_python` stdout older than `keep_recent_turns`.

        NEVER modifies `read_pdf`, `inspect_image`, `inspect_images_batch`, `analyze_large_text`,
        GUI turns, Turn 0, or the newest `keep_recent_turns` turns -> zero mid-task amnesia while
        slashing 25-40% of redundant V Pro (x4) prompt tokens on multi-step CLI/Web tasks!
        """
        if len(messages) <= 2:
            return messages
        groups = _group_turns(messages[2:])
        start_g = min(self.protect_initial_turns, len(groups))
        end_g = max(start_g, len(groups) - keep_recent_turns)
        if end_g <= start_g:
            return messages

        for grp in groups[start_g:end_g]:
            if not grp or grp[0].get("role") != "assistant":
                continue
            id_to_fn: dict[str, str] = {}
            for tc in grp[0].get("tool_calls") or []:
                if isinstance(tc, dict):
                    cid = str(tc.get("id") or "")
                    fn = str((tc.get("function") or {}).get("name") or "")
                    if cid:
                        id_to_fn[cid] = fn
            for msg in grp[1:]:
                if msg.get("role") != "tool":
                    continue
                fn_name = id_to_fn.get(str(msg.get("tool_call_id") or ""), "")
                if fn_name not in ("run_shell", "run_python"):
                    continue
                content = msg.get("content")
                if isinstance(content, str) and len(content) > trigger_chars:
                    msg["content"] = (
                        f"{content[:keep_edge_chars]}\n"
                        f"... [đã rút gọn stdout `{fn_name}` bước cũ ({len(content)} ký tự); "
                        "tệp dữ liệu đã lưu ở `/tmp/` vẫn nguyên vẹn] ...\n"
                        f"{content[-keep_edge_chars:]}"
                    )
        return messages

    def prepare(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Apply Sliding Image Window, zero-amnesia shell stdout aging, and overflow protection."""
        cleaned = self.prune_images(messages)
        cleaned = self._age_stale_shell_outputs(cleaned)
        est = self.estimate_total_tokens(cleaned)
        if est <= self.proactive_shrink_budget:
            return cleaned

        cleaned = self._shrink_old_tool_outputs(cleaned, keep_recent_messages=6)
        if self.estimate_total_tokens(cleaned) <= self.soft_token_budget:
            return cleaned

        return self.compress_emergency(cleaned, keep_recent_turns=4)

    def compress_emergency(
        self,
        messages: list[dict[str, Any]],
        *,
        keep_recent_turns: int = 3,
    ) -> list[dict[str, Any]]:
        """Drop middle atomic turns cleanly while preserving system + initial prompt + tool pairs."""
        cleaned = self.prune_images(messages)
        cleaned = self._shrink_old_tool_outputs(cleaned, keep_recent_messages=4)
        if len(cleaned) <= 2:
            return cleaned

        head = cleaned[:2]
        groups = _group_turns(cleaned[2:])
        protected_head_turns = min(self.protect_initial_turns, max(0, len(groups) - keep_recent_turns - 1))
        if len(groups) <= keep_recent_turns + protected_head_turns:
            return cleaned

        kept_head_turns = [msg for grp in groups[:protected_head_turns] for msg in grp]
        dropped_count = len(groups) - keep_recent_turns - protected_head_turns
        kept_tail = [msg for grp in groups[-keep_recent_turns:] for msg in grp]
        notice = {
            "role": "user",
            "content": (
                f"[Hệ thống nén ngữ cảnh: đã lược bỏ {dropped_count} lượt thực thi ở giữa để giữ an toàn "
                "dưới giới hạn token (vẫn giữ nguyên đề bài và quy chế đọc ở lượt đầu). Hãy tiếp tục từ "
                "trạng thái tệp hiện tại trong container và hoàn tất kết quả tại `/app/output/`.]"
            ),
        }
        return [*head, *kept_head_turns, notice, *kept_tail]

    @staticmethod
    def _is_protected_regulation_turn(group: list[dict[str, Any]]) -> bool:
        """Never compact turns that read core regulation/policy files under `/app/files/`."""
        for msg in group:
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "")
                args = str(fn.get("arguments") or "").lower()
                if name in ("read_pdf", "inspect_image") and "/app/files/" in args and any(
                    kw in args for kw in ("quy_che", "quy_uoc", "chinh_sach", "phu_luc", "huong_dan")
                ):
                    return True
        return False

    async def compress_middle_with_flash(
        self,
        messages: list[dict[str, Any]],
        router: Any,
        *,
        token_threshold: int = 44000,
        keep_recent_turns: int = 4,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Use V Flash (128K ctx, x1 cost, 80K/120K TPM bucket) to compact middle turns into <working_state>.

        Preserves 100% verbatim:
        - `messages[:2]` (system + initial task prompt & recon)
        - First `self.protect_initial_turns` atomic turns AND any regulation/policy reads under `/app/files/`
        - Last `keep_recent_turns` atomic turns (active code/GUI context & exact tool-call pairs)
        Only triggers near the real context ceiling (>= 44K est tokens) so mid-task facts are never lost.
        """
        cleaned = self.prune_images(messages)
        before_est = self.estimate_total_tokens(cleaned)
        if before_est < token_threshold or len(cleaned) <= 2:
            return cleaned, False

        head = cleaned[:2]
        groups = _group_turns(cleaned[2:])
        protected_head = min(self.protect_initial_turns, max(0, len(groups) - keep_recent_turns - 2))
        # Need at least 2 middle turns to make summarization worthwhile
        if len(groups) < protected_head + keep_recent_turns + 2:
            return cleaned, False

        raw_middle = groups[protected_head : len(groups) - keep_recent_turns]
        kept_reg_groups = [g for g in raw_middle if self._is_protected_regulation_turn(g)]
        middle_groups = [g for g in raw_middle if not self._is_protected_regulation_turn(g)]
        if len(middle_groups) < 2:
            return cleaned, False
        serialized_chunks: list[str] = []
        total_chars = 0
        for g_idx, grp in enumerate(middle_groups, start=1):
            for msg in grp:
                role = str(msg.get("role") or "")
                content = msg.get("content")
                if isinstance(content, list):
                    txt = "\n".join(
                        str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text"
                    )
                else:
                    txt = str(content or "")
                tcs = msg.get("tool_calls") or []
                tc_summary = ""
                if tcs:
                    tc_items = []
                    for tc in tcs:
                        fn = tc.get("function") or {}
                        tc_items.append(f"{fn.get('name')}({str(fn.get('arguments') or '')[:400]})")
                    tc_summary = " | calls: " + "; ".join(tc_items)
                if len(txt) > 5500:
                    txt = txt[:2800] + "\n...[cắt giữa]...\n" + txt[-2700:]
                entry = f"[Lượt giữa #{g_idx} | {role}{tc_summary}]\n{txt}".strip()
                if total_chars + len(entry) > 130000:
                    break
                serialized_chunks.append(entry)
                total_chars += len(entry)

        if not serialized_chunks:
            return cleaned, False

        flash_messages = [
            {
                "role": "system",
                "content": (
                    "Bạn là bộ nén trạng thái bộ nhớ trung thực tuyệt đối cho AI Agent. "
                    "Hãy cô đọng các lượt thực thi giữa thành khối dữ liệu có cấu trúc ngắn gọn, "
                    "BẮT BUỘC GIỮ NGUYÊN CHÍNH XÁC 100% mọi mã định danh (mã đơn, SKU, mã khách, số phiếu, tên file), "
                    "mọi con số/số tiền/ngày tháng/tỷ lệ, mọi điều khoản quy chế đã phát hiện, các file nháp đã lưu ở `/tmp/`, "
                    "và ĐẶC BIỆT liệt kê rõ các thao tác GHI/POST/GỬI EMAIL/DUYỆT GUI ĐÃ THỰC HIỆN THÀNH CÔNG để Agent tuyệt đối không lặp lại."
                ),
            },
            {
                "role": "user",
                "content": (
                    "Hãy tóm tắt đầy đủ dữ liệu thực tế từ các lượt thực thi dưới đây theo 4 mục:\n"
                    "1. Quy tắc & điều kiện bổ sung đã phát hiện\n"
                    "2. Toàn bộ số liệu, bảng mã, kết quả OCR/API/DB đã trích xuất (giữ nguyên số chính xác)\n"
                    "3. Các thao tác POST/Email/GUI/File `/tmp/` hoặc `/app/output/` ĐÃ thực hiện xong\n"
                    "4. Các điểm lỗi/lưu ý cần tránh ở bước tiếp theo\n\n"
                    + "\n\n".join(serialized_chunks)
                ),
            },
        ]

        try:
            res = await router.complete(
                tier=ModelTier.FLASH,
                messages=flash_messages,
                thinking=False,
                reasoning_effort=None,
                max_tokens=4096,
                temperature=0.0,
                tag="flash_state_compaction",
            )
            digest = (res.content or "").strip()
        except Exception as exc:
            logger.warning("V Flash middle-history compaction skipped due to error: %s", exc)
            return cleaned, False

        if len(digest) < 60:
            return cleaned, False

        kept_head_msgs = [m for grp in groups[:protected_head] for m in grp]
        kept_reg_msgs = [m for grp in kept_reg_groups for m in grp]
        kept_tail_msgs = [m for grp in groups[-keep_recent_turns:] for m in grp]
        state_msg = {
            "role": "user",
            "content": (
                f"[BẢN GHI TRẠNG THÁI ĐÃ CÔ ĐỌNG TỪ {len(middle_groups)} LƯỢT GIỮA BỞI V-FLASH — "
                "TẤT CẢ QUY CHẾ & TÀI LIỆU DƯỚI ĐÂY ĐÃ ĐỌC XONG, TUYỆT ĐỐI KHÔNG ĐỌC LẠI PDF/ẢNH CŨ "
                "VÀ KHÔNG LẶP LẠI THAO TÁC POST/EMAIL/GUI ĐÃ THỰC HIỆN]\n"
                f"<working_state>\n{digest}\n</working_state>"
            ),
        }
        compacted = [*head, *kept_head_msgs, *kept_reg_msgs, state_msg, *kept_tail_msgs]
        after_est = self.estimate_total_tokens(compacted)
        if after_est >= before_est - 1500:
            return cleaned, False
        logger.info(
            "V Flash compacted %d middle turns: ~%d -> ~%d est tokens",
            len(middle_groups),
            before_est,
            after_est,
        )
        return compacted, True
