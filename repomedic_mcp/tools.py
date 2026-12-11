"""Read-only repository tools exposed by the RepoMedic MCP server.

Path boundaries, sensitive-file protection and pagination are enforced here;
test execution delegates to the stable core runner. The MCP server is bound to
the current Run workspace by ``server.main --repo``.
"""
from __future__ import annotations

from pathlib import Path
from typing import TypedDict

from mcp.server.mcpserver.exceptions import ToolError

from core.test_runner import run_unittest
from workspace.paths import PathPolicy, WorkspacePathError


MAX_READ_BYTES = 5 * 1024 * 1024
MAX_READ_LINES = 500
MAX_READ_CHARS = 256 * 1024


class TestResult(TypedDict):
    status: str
    passed: bool
    returncode: int | None
    test_count: int
    output: str


def list_files(root: Path) -> list[str]:
    """List entries in the repository root (directories get a trailing slash)."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise ToolError("工作区文件夹不存在")
    policy = PathPolicy(root)
    return sorted(
        p.name + ("/" if p.is_dir() else "")
        for p in root.iterdir()
        if not p.is_symlink()
        and not policy.is_ignored(p.name)
        and not policy.is_secret(p.name)
    )


def read_file(
    root: Path,
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
) -> str:
    """Paged UTF-8 read; no fixed 32 KiB rejection for large source files."""
    root = Path(root).resolve()
    policy = PathPolicy(root)
    try:
        target = policy.resolve_read(path)
    except WorkspacePathError as exc:
        message = str(exc)
        if "绝对路径" in message:
            raise ToolError("禁止使用绝对路径") from exc
        if "越界" in message or "穿越" in message:
            raise ToolError("禁止读取工作区之外的文件") from exc
        raise ToolError(message) from exc
    if not target.is_file():
        raise ToolError(f"文件不存在: {path}")
    if target.stat().st_size > MAX_READ_BYTES:
        raise ToolError("文件超过 MCP 分页读取上限 5 MiB")

    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError("只支持 UTF-8 文本文件") from exc

    lines = text.splitlines()
    # 保持旧接口对普通小文件的精确返回（包括末尾换行）。
    if (
        start_line == 1
        and end_line is None
        and len(lines) <= MAX_READ_LINES
        and len(text) <= MAX_READ_CHARS
    ):
        return text
    if start_line < 1:
        raise ToolError("start_line 必须 >= 1")
    if end_line is None:
        end_line = start_line + MAX_READ_LINES - 1
    if end_line < start_line:
        raise ToolError("end_line 必须 >= start_line")
    end_line = min(end_line, len(lines), start_line + MAX_READ_LINES - 1)
    body = "\n".join(lines[start_line - 1:end_line])
    truncated = end_line < len(lines) or len(body) > MAX_READ_CHARS
    if len(body) > MAX_READ_CHARS:
        body = body[:MAX_READ_CHARS]
    if truncated:
        next_line = end_line + 1
        body += (
            f"\n…[MCP read_file 已分页；下一段 start_line={next_line}]…"
        )
    return body


def run_tests(root: Path) -> TestResult:
    """Run the fixed repository test suite through the shared core runner."""
    return run_unittest(Path(root))


def run_workspace_tests(
    root: Path,
    targets: tuple[str, ...],
    *,
    image: str | None = None,
    timeout: float = 120.0,
) -> TestResult:
    """通过统一 DockerPytestExecutor 执行目标/回归测试。"""
    from workspace.manager import Workspace
    from workspace.paths import PathPolicy
    from workspace.spec import WorkspaceSpec
    from verification.executor import DockerPytestExecutor

    root = Path(root).resolve()
    if not root.is_dir():
        raise ToolError("工作区文件夹不存在")
    spec = WorkspaceSpec(
        repo_path=root,
        target_tests=tuple(targets),
        regression_tests=(),
        worktree_root=root.parent,
        test_image=image or "repomedic-pytest:3.12",
        test_timeout=timeout,
    )
    ws = Workspace(
        run_id="mcp",
        repo_path=root,
        base_revision="HEAD",
        base_commit="HEAD",
        worktree_path=root,
        spec=spec,
        policy=PathPolicy(root),
        dirty_user_tree=False,
        user_status_before="",
    )
    result = DockerPytestExecutor(image=spec.test_image).run(
        ws, tuple(targets), timeout=timeout
    )
    return {
        "status": result.status.value,
        "passed": result.passed,
        "returncode": result.exit_code,
        "test_count": len(result.test_ids),
        "output": result.output,
        "test_ids": list(result.test_ids),
        "failed_test_ids": list(result.failed_test_ids),
        "duration_seconds": result.duration_seconds,
    }
