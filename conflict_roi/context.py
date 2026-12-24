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
from typing import Any


def estimate_message_tokens(message: dict[str, Any]) -> int:
    """Fast heuristic token estimator (~3.2 chars/token for Vietnamese + 1,600/image)."""
    tokens = 12
    content = message.get("content")
    if isinstance(content, str):
        tokens += max(1, len(content) // 3)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                tokens += max(1, len(str(part.get("text") or "")) // 3)
            elif ptype == "image_url":
                tokens += 1600
    for call in message.get("tool_calls") or []:
        if isinstance(call, dict):
            fn = call.get("function") or {}
            tokens += 20 + len(str(fn.get("arguments") or "")) // 3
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
        max_gui_images: int = 4,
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

    def prepare(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Apply Sliding Image Window and proactive compression to cut prompt tokens & prevent overflow."""
        cleaned = self.prune_images(messages)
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
