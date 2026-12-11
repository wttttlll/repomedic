"""恢复前校验并重建 Messages。

OpenAI 风格的工具调用要求每个 assistant.tool_calls 都有配对的 tool 消息。
恢复时必须先补齐这些结果，绝不能把不完整的消息历史直接发送给 LLM。
已完成或确定未执行的工具可以从日志安全重建；执行状态不确定时抛出
RecoveryError。
"""
from __future__ import annotations

import json
from typing import Any

from .journal import ToolPhase, ToolRecord


class RecoveryError(RuntimeError):
    """无法安全恢复 Messages 时抛出。"""


def _decode_output(record: ToolRecord) -> str | None:
    if record.result_json is None:
        return None
    try:
        value = json.loads(record.result_json)
    except (TypeError, ValueError):
        return str(record.result_json)

    if isinstance(value, dict) and "output" in value:
        value = value["output"]

    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _rebuilt_content(
    record: ToolRecord | None,
    call_id: str,
) -> str:
    if record is None:
        return f"工具未执行：没有找到 call_id={call_id} 的执行记录。"

    if record.phase in {
        ToolPhase.PREPARED,
        ToolPhase.SKIPPED,
        ToolPhase.MANUAL_RETRY,
    }:
        return (
            f"工具未执行：{record.name} 的恢复状态为 "
            f"{record.phase.value}（call_id={call_id}）。"
        )

    if record.phase in {ToolPhase.EXECUTING, ToolPhase.UNKNOWN}:
        raise RecoveryError(
            f"工具 {record.name}（call_id={call_id}）处于 "
            f"{record.phase.value} 状态，无法确定是否产生副作用，"
            "禁止重建 Messages。"
        )

    output = _decode_output(record)
    if output is not None:
        return output

    if record.phase == ToolPhase.FAILED:
        return f"工具 {record.name} 执行失败，但没有记录结果。"
    return f"工具 {record.name} 已执行，但没有记录结果。"


def _rebuild(
    messages: list[dict[str, Any]],
    records: dict[str, ToolRecord],
    *,
    allow_rebuild: bool,
) -> list[dict[str, Any]]:
    if not isinstance(messages, list) or not messages:
        raise RecoveryError("消息历史为空，无法恢复")

    first = messages[0]
    if not isinstance(first, dict) or first.get("role") != "system":
        raise RecoveryError("消息历史缺少 system 消息，无法恢复")

    rebuilt: list[dict[str, Any]] = [first]
    index = 1

    while index < len(messages):
        message = messages[index]
        if not isinstance(message, dict):
            raise RecoveryError(f"第 {index} 条消息不是 JSON 对象")

        role = message.get("role")
        if role == "tool":
            raise RecoveryError(
                f"第 {index} 条 tool 消息没有对应的 assistant tool_calls"
            )

        rebuilt.append(message)

        if role != "assistant":
            index += 1
            continue

        calls = message.get("tool_calls") or []
        if not calls:
            index += 1
            continue

        expected: list[str] = []
        for call in calls:
            if not isinstance(call, dict):
                raise RecoveryError("assistant tool_calls 格式不正确")
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                raise RecoveryError("assistant tool_calls 缺少有效 id")
            if call_id in expected:
                raise RecoveryError(f"tool_call id 重复: {call_id}")
            expected.append(call_id)

        existing: dict[str, dict[str, Any]] = {}
        next_index = index + 1
        while next_index < len(messages):
            candidate = messages[next_index]
            if (
                not isinstance(candidate, dict)
                or candidate.get("role") != "tool"
            ):
                break
            call_id = candidate.get("tool_call_id")
            if call_id not in expected:
                raise RecoveryError(
                    f"tool 消息 {call_id!r} 没有对应的 tool_call"
                )
            if call_id in existing:
                raise RecoveryError(
                    f"tool_call {call_id} 存在重复的 tool 结果"
                )
            existing[call_id] = candidate
            next_index += 1

        for call_id in expected:
            if call_id in existing:
                rebuilt.append(existing[call_id])
                continue

            if not allow_rebuild:
                raise RecoveryError(
                    f"tool_call {call_id} 缺少 Tool Result，"
                    "不能直接发送给 LLM"
                )

            rebuilt.append({
                "role": "tool",
                "tool_call_id": call_id,
                "content": _rebuilt_content(
                    records.get(call_id), call_id
                ),
            })

        index = next_index

    return rebuilt


def validate_messages(
    messages: list[dict[str, Any]],
) -> bool:
    """只校验完整性；缺少 Tool Result 时抛出 RecoveryError。"""
    _rebuild(messages, {}, allow_rebuild=False)
    return True


def rebuild_messages(
    messages: list[dict[str, Any]],
    records: dict[str, ToolRecord],
) -> list[dict[str, Any]]:
    """用工具日志补齐缺失的 Tool Result，返回新的消息列表。"""
    return _rebuild(messages, records, allow_rebuild=True)


def build_tool_result(record: ToolRecord, call_id: str) -> str:
    """把日志中的工具结果渲染为 tool 消息内容。

    执行状态不确定时抛 RecoveryError，调用方不得继续。
    """
    return _rebuilt_content(record, call_id)
