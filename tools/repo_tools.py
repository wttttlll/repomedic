"""真实仓库探索工具：路径边界由 Workspace PathPolicy 强制执行。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from verification.executor import TestExecutor
from workspace.manager import Workspace
from workspace.paths import WorkspacePathError


MAX_READ_LINES = 500
MAX_READ_CHARS = 64 * 1024
MAX_SEARCH_RESULTS = 200
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_CHARS = 200_000


class RepoWorkspaceTools:
    def __init__(
        self,
        workspace: Workspace,
        *,
        executor: TestExecutor | None = None,
    ):
        self.workspace = workspace
        self.policy = workspace.policy
        self.executor = executor

    def execute(self, name: str, args: dict, *, allow_write: bool) -> str:
        if name in {"list_files", "list_tree", "read_file", "search_code",
                    "show_diff", "run_tests"}:
            handler = getattr(self, f"_{name}")
            return json.dumps(
                handler(args), ensure_ascii=False
            )
        raise ValueError(f"未知工作区工具：{name}")

    # ------------------------------------------------------------- list
    def _list_files(self, args: dict) -> Any:
        if args:
            raise ValueError("list_files 不接受参数")
        root = self.workspace.worktree_path
        entries = []
        for item in sorted(root.iterdir(), key=lambda p: p.name):
            if item.is_symlink():
                continue
            rel = item.name
            if self.policy.is_ignored(rel) or self.policy.is_secret(rel):
                continue
            entries.append(rel + ("/" if item.is_dir() else ""))
        return entries

    def _list_tree(self, args: dict) -> Any:
        allowed = {"path", "max_depth", "max_entries"}
        if not set(args).issubset(allowed):
            raise ValueError("list_tree 参数不正确")
        rel = str(args.get("path", "."))
        max_depth = int(args.get("max_depth", 3))
        max_entries = int(args.get("max_entries", 500))
        if not 1 <= max_depth <= 8:
            raise ValueError("max_depth 必须在 1..8")
        if not 1 <= max_entries <= 2000:
            raise ValueError("max_entries 必须在 1..2000")
        base = self.policy.resolve_read(rel)
        if not base.is_dir():
            raise ValueError("list_tree 目标是目录")
        result: list[str] = []
        truncated = False

        def walk(folder: Path, depth: int) -> None:
            nonlocal truncated
            for item in sorted(folder.iterdir(), key=lambda p: p.name):
                if len(result) >= max_entries:
                    truncated = True
                    return
                if item.is_symlink():
                    continue
                try:
                    item_rel = self.policy.relative(item)
                except WorkspacePathError:
                    continue
                if (
                    self.policy.is_ignored(item_rel)
                    or self.policy.is_secret(item_rel)
                ):
                    continue
                if item.is_dir():
                    result.append(item_rel + "/")
                    if depth < max_depth:
                        walk(item, depth + 1)
                elif item.is_file():
                    result.append(item_rel)
                if len(result) >= max_entries:
                    truncated = True
                    return

        walk(base, 1)
        return {
            "path": rel,
            "entries": result,
            "truncated": truncated,
        }

    # ------------------------------------------------------------- read
    def _read_file(self, args: dict) -> Any:
        allowed = {"path", "start_line", "end_line"}
        if not set(args).issubset(allowed) or "path" not in args:
            raise ValueError("read_file 需要 path，可选 start_line/end_line")
        path = self.policy.resolve_read(str(args["path"]))
        if not path.is_file():
            raise ValueError("文件不存在")
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("仅支持 UTF-8 文本文件") from exc
        lines = text.splitlines()
        total = len(lines)
        start = int(args.get("start_line", 1))
        end = int(args.get("end_line", start + MAX_READ_LINES - 1))
        if start < 1 or end < start:
            raise ValueError("行号范围不合法")
        end = min(end, total, start + MAX_READ_LINES - 1)
        chunk = lines[start - 1:end]
        body = "\n".join(chunk)
        char_truncated = len(body) > MAX_READ_CHARS
        if char_truncated:
            body = body[:MAX_READ_CHARS]
        line_truncated = end < total
        return {
            "path": self.policy.relative(path),
            "start_line": start,
            "end_line": end,
            "total_lines": total,
            "content": body,
            "truncated": line_truncated or char_truncated,
            "next_start_line": end + 1 if line_truncated else None,
        }

    # ------------------------------------------------------------- search
    def _search_code(self, args: dict) -> Any:
        allowed = {"query", "path", "max_results", "case_sensitive"}
        if not set(args).issubset(allowed) or "query" not in args:
            raise ValueError("search_code 需要 query")
        query = args["query"]
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query 不能为空")
        if len(query) > 200:
            raise ValueError("query 过长")
        max_results = int(args.get("max_results", 50))
        if not 1 <= max_results <= MAX_SEARCH_RESULTS:
            raise ValueError("max_results 必须在 1..200")
        case_sensitive = bool(args.get("case_sensitive", False))
        needle = query if case_sensitive else query.casefold()
        base = self.policy.resolve_read(str(args.get("path", ".")))

        files: list[Path]
        if base.is_file():
            files = [base]
        elif base.is_dir():
            files = sorted(
                p for p in base.rglob("*")
                if p.is_file() and not p.is_symlink()
            )
        else:
            raise ValueError("搜索路径不存在")

        results = []
        truncated = False
        for path in files:
            if len(results) >= max_results:
                truncated = True
                break
            try:
                rel = self.policy.relative(path)
            except WorkspacePathError:
                continue
            if self.policy.is_ignored(rel) or self.policy.is_secret(rel):
                continue
            try:
                if path.stat().st_size > MAX_SEARCH_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                haystack = line if case_sensitive else line.casefold()
                if needle in haystack:
                    results.append({
                        "path": rel,
                        "line": number,
                        "text": line[:400],
                    })
                    if len(results) >= max_results:
                        truncated = True
                        break
        return {
            "query": query,
            "results": results,
            "truncated": truncated,
        }

    # ------------------------------------------------------------- diff/tests
    def _show_diff(self, args: dict) -> Any:
        if args:
            raise ValueError("show_diff 不接受参数")
        diff = self.workspace.diff(staged=True)
        truncated = len(diff) > MAX_OUTPUT_CHARS
        return {
            "diff": diff[:MAX_OUTPUT_CHARS],
            "truncated": truncated,
        }

    def _run_tests(self, args: dict) -> Any:
        if not set(args).issubset({"suite"}):
            raise ValueError("run_tests 参数不正确")
        suite = args.get("suite", "target")
        if suite not in {"target", "regression"}:
            raise ValueError("suite 必须是 target 或 regression")
        if self.executor is None:
            raise ValueError("当前 Run 没有配置测试执行器")
        targets = (
            self.workspace.spec.target_tests
            if suite == "target"
            else self.workspace.spec.regression_tests
        )
        if not targets:
            raise ValueError(f"没有配置 {suite} 测试")
        result = self.executor.run(
            self.workspace,
            targets,
            timeout=self.workspace.spec.test_timeout,
        )
        return {
            "suite": suite,
            **result.to_dict(),
        }
