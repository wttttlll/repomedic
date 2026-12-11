"""WAITING_APPROVAL 的人工处理与副作用校验。

人工确认不是“点一下按钮就重试”：能自动核对的工作区必须先校验；
`generate_ppt`、MCP 写工具、Shell/未知工具等无法可靠核对副作用的工具，
必须由调用方显式传入 `verified=True`。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .recovery import is_side_effect_tool


class ApprovalError(RuntimeError):
    """人工处理不满足安全条件时抛出。"""


def find_pending_call(
    checkpoint: Any, call_id: str
) -> dict[str, Any]:
    for call in checkpoint.pending_tool_calls:
        if isinstance(call, dict) and call.get("id") == call_id:
            return call
    raise ApprovalError(f"Checkpoint 中找不到待执行工具 {call_id}")


def parse_tool_call(
    call: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    function = call.get("function")
    if not isinstance(function, dict):
        raise ApprovalError("待执行工具缺少 function")

    name = function.get("name")
    arguments = function.get("arguments")
    if not isinstance(name, str) or not name:
        raise ApprovalError("待执行工具缺少工具名称")
    if not isinstance(arguments, str):
        raise ApprovalError("待执行工具参数不是字符串")

    try:
        args = json.loads(arguments)
    except (TypeError, ValueError) as exc:
        raise ApprovalError("待执行工具参数无法解析") from exc
    if not isinstance(args, dict):
        raise ApprovalError("待执行工具参数必须是 JSON 对象")
    return name, args


def _workspace_target(root: Any, path: str) -> Path:
    root_path = Path(root).resolve()
    target = (root_path / path).resolve()
    if (
        not target.is_relative_to(root_path)
        or target.is_symlink()
        or not target.is_file()
    ):
        raise ApprovalError("工作区目标文件不存在或不安全")
    return target


def _read_workspace_text(target: Path) -> str:
    try:
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ApprovalError(
            f"无法读取工作区文件：{exc}"
        ) from exc


def _normalize_text(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _validate_write_backup(result: str) -> None:
    marker = "备份位置:"
    if marker not in result:
        raise ApprovalError("写工具结果缺少备份路径，无法恢复 Repair 快照")
    tail = result.split(marker, 1)[1]
    raw = tail.split("。", 1)[0].strip()
    backup = Path(raw) if raw else None
    if (
        backup is None
        or not backup.is_absolute()
        or backup.is_symlink()
        or not backup.is_file()
        or backup.suffix != ".bak"
    ):
        raise ApprovalError("写工具备份路径无效，无法恢复 Repair 快照")

    verify_marker = "\n[Python 自动验证]\n"
    if verify_marker not in result:
        raise ApprovalError("写工具结果缺少验证信息，无法恢复 Repair 状态")
    raw_verify = result.rsplit(verify_marker, 1)[1]
    try:
        verified = json.loads(raw_verify)
    except (TypeError, ValueError) as exc:
        raise ApprovalError("写工具验证结果无法解析") from exc
    if not isinstance(verified, dict):
        raise ApprovalError("写工具验证结果格式错误")


def validate_executed(
    name: str,
    args: dict[str, Any],
    root: Any,
    result: str,
    *,
    verified: bool,
    success: bool,
) -> None:
    if not isinstance(result, str) or not result.strip():
        raise ApprovalError("补记结果不能为空")

    if name == "write_file":
        if success:
            path = args.get("path")
            content = args.get("content")
            if path != "calc.py" or not isinstance(content, str):
                raise ApprovalError("写工具参数不完整，无法校验工作区")
            target = _workspace_target(root, path)
            current = _read_workspace_text(target)
            if current != _normalize_text(content):
                raise ApprovalError(
                    "工作区内容与工具参数不一致，"
                    "不能确认该写工具已成功执行"
                )
            _validate_write_backup(result)
        return

    if is_side_effect_tool(name) and not verified:
        raise ApprovalError(
            f"工具 {name} 的副作用无法自动核对，"
            "必须显式 verified=True 后才能补记结果"
        )


def validate_not_executed(
    name: str,
    args: dict[str, Any],
    root: Any,
    *,
    verified: bool,
    expected_content: str | None,
) -> None:
    if name == "write_file":
        path = args.get("path")
        content = args.get("content")
        if path != "calc.py" or not isinstance(content, str):
            raise ApprovalError("写工具参数不完整，无法校验工作区")

        target = _workspace_target(root, path)
        current = _read_workspace_text(target)

        if current == _normalize_text(content):
            raise ApprovalError(
                "工作区内容已等于目标内容，写工具很可能已经执行，"
                "禁止按未执行自动重试"
            )

        if expected_content is not None:
            if not isinstance(expected_content, str):
                raise ApprovalError("expected_content 必须是字符串")
            if current != _normalize_text(expected_content):
                raise ApprovalError(
                    "工作区内容与 expected_content 不一致，禁止重试"
                )
            return

        if not verified:
            raise ApprovalError(
                "无法自动确认写工具未执行；"
                "请提供 expected_content 或显式 verified=True"
            )
        return

    if is_side_effect_tool(name) and not verified:
        raise ApprovalError(
            f"工具 {name} 的副作用无法自动核对，"
            "必须显式 verified=True 后才能按未执行重试"
        )
