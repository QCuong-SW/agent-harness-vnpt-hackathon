"""Unit tests for ContextManager (Sliding Image Window & atomic tool-pair pruning)."""

from __future__ import annotations

from conflict_roi.context import ContextManager


def _img_tool_msg(call_id: str, idx: int) -> dict:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "content": [
            {"type": "text", "text": f"step {idx}"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,FAKE_{idx}"}},
        ],
    }


def test_sliding_image_window_keeps_only_newest_images() -> None:
    cm = ContextManager(max_gui_images=2)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
        _img_tool_msg("c1", 1),
        _img_tool_msg("c2", 2),
        _img_tool_msg("c3", 3),
        _img_tool_msg("c4", 4),
    ]
    pruned = cm.prune_images(messages)

    active_urls = []
    for msg in pruned:
        if isinstance(msg.get("content"), list):
            for part in msg["content"]:
                if part.get("type") == "image_url":
                    active_urls.append(part["image_url"]["url"])

    assert active_urls == ["data:image/png;base64,FAKE_3", "data:image/png;base64,FAKE_4"]


def test_emergency_compression_preserves_assistant_tool_pairs() -> None:
    cm = ContextManager(max_gui_images=2)
    messages: list[dict] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "initial task"},
    ]
    for i in range(1, 8):
        messages.append(
            {
                "role": "assistant",
                "tool_calls": [{"id": f"call_{i}", "type": "function", "function": {"name": "run_python", "arguments": "{}"}}],
            }
        )
        messages.append({"role": "tool", "tool_call_id": f"call_{i}", "content": f"out_{i}"})

    compressed = cm.compress_emergency(messages, keep_recent_turns=2)
    assert compressed[0]["role"] == "system"
    assert compressed[1]["role"] == "user"
    # Ensure no orphaned tool message exists after compression
    for idx, msg in enumerate(compressed):
        if msg["role"] == "tool":
            prev = compressed[idx - 1]
            assert prev["role"] == "assistant" and prev.get("tool_calls")
