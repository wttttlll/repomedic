"""本地 Python 工具。工具副作用和路径约束在此统一管理。"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Callable


def _load_ppt_generator():
    """延迟导入可选 PPT 插件，核心代码不依赖 python-pptx/Pillow。"""
    try:
        from integrations.ppt.generator import (
            generate_presentation,
            inspect_template,
        )
    except ImportError as exc:
        raise ValueError(
            "PPT 功能未安装；请使用 pip install 'repomedic[ppt]'"
        ) from exc
    return inspect_template, generate_presentation


def run_tool(
    name: str,
    args: dict,
    allow_write: bool = False,
    *,
    root: Path,
    base: Path,
    max_file_bytes: int,
    execute_tests: Callable[[], dict],
) -> str:
    """执行本地工具；保留原有 JSON 字符串返回接口。"""
    if name == "inspect_ppt_template":
        if not set(args).issubset({"template"}):
            raise ValueError("模板检查参数不正确")
        inspect_template, _ = _load_ppt_generator()
        result = inspect_template(base,template=args.get("template"),)

        return json.dumps(result, ensure_ascii=False)
    if name == "list_files":
        if args:
            raise ValueError("list_files 不接受参数")
        if not root.is_dir():
            raise ValueError("工作区目录不存在")
        from workspace.paths import PathPolicy
        policy = PathPolicy(root)
        return json.dumps(
            sorted(
                p.name + ("/" if p.is_dir() else "")
                for p in root.iterdir()
                if not p.is_symlink()
                and not policy.is_ignored(p.name)
                and not policy.is_secret(p.name)
            ),
            ensure_ascii=False,
        )

    if name == "read_file":
        if not set(args).issubset({"path", "start_line", "end_line"}):
            raise ValueError("read_file 参数不正确")
        if not isinstance(args.get("path"), str):
            raise ValueError("read_file 需要字符串参数 path")
        from workspace.paths import PathPolicy
        policy = PathPolicy(root)
        target = policy.resolve_read(args["path"])
        if not target.is_file():
            raise ValueError("文件不存在")
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("仅支持 UTF-8 文本文件") from exc
        lines = text.splitlines()
        start = int(args.get("start_line", 1))
        end = int(args.get("end_line", start + 499))
        end = min(end, len(lines), start + 499)
        return json.dumps({
            "path": policy.relative(target),
            "start_line": start,
            "end_line": end,
            "total_lines": len(lines),
            "content": "\n".join(lines[start - 1:end]),
            "truncated": end < len(lines),
            "next_start_line": end + 1 if end < len(lines) else None,
        }, ensure_ascii=False)

    if name == "run_tests":
        if not set(args).issubset({"suite"}):
            raise ValueError("run_tests 参数不正确")
        if args.get("suite", "target") != "target":
            raise ValueError("兼容模式没有配置 regression 测试")
        return json.dumps(execute_tests(), ensure_ascii=False)

    if name == "write_file":
        if not allow_write:
            raise PermissionError("当前是只读模式，禁止修改文件")
        if set(args) != {"path", "content"}:
            raise ValueError("write_file 参数不完整")
        path = args["path"]
        content = args["content"]
        from workspace.paths import PathPolicy, WorkspacePathError
        policy = PathPolicy(root)
        try:
            target = policy.resolve_write(path)
        except WorkspacePathError as exc:
            text = str(exc)
            if "受保护" in text or "敏感" in text:
                raise PermissionError(text) from exc
            raise
        if not isinstance(content, str):
            raise ValueError("content 必须是字符串")
        data = content.encode("utf-8")
        if len(data) > max_file_bytes:
            raise ValueError("文件内容超过限制")
        if target.is_symlink() or not target.is_file():
            raise ValueError("目标必须是存在的普通文件")

        backup_dir = base / "data" / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        safe_name = target.name.replace("/", "_")
        backup = backup_dir / f"{safe_name}_{uuid.uuid4().hex}.bak"
        shutil.copy2(target, backup)

        temp = root / f".write_{uuid.uuid4().hex}.tmp"
        try:
            temp.write_bytes(data)
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)
        return (
            f"成功修改 {path}。"
            f"备份位置: {backup}"
            "。请立即运行 run_tests 验证修改。"
        )

    if name == "generate_ppt":
        if not allow_write:
            raise PermissionError("生成 PPT 需要写入授权")

        required = {"filename", "slides"}
        optional = {
            "palette",
            "template",
            "template_mode",
            "preview",
        }

        if not required.issubset(args):
            raise ValueError("缺少 filename 或 slides 参数")

        if not set(args).issubset(required | optional):
            raise ValueError("存在不支持的 PPT 参数")

        if not isinstance(args["filename"], str):
            raise ValueError("filename 必须是字符串")

        if not isinstance(args["slides"], list):
            raise ValueError("slides 必须是数组")

        _, generate_presentation = _load_ppt_generator()
        result = generate_presentation(
            base,
            filename=args["filename"],
            slides=args["slides"],
            palette=args.get("palette", "ocean"),
            template=args.get("template"),
            template_mode=args.get("template_mode","reference_fill"if args.get("template") == "base.pptx"else "replace",),
            preview=args.get("preview", True),
        )
        return json.dumps(result, ensure_ascii=False)

    raise ValueError(f"未知工具: {name}")
