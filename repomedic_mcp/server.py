"""RepoMedic MCP Server: read-only tools using local stdio.

Canonical entry points:
    python -m repomedic_mcp
    python repomedic_mcp/server.py
    repomedic-mcp            (console script, when installed)

The package only depends on ``config`` and ``core``; it never imports the CLI
(``agent``) or unrelated ``integrations`` modules.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Direct script execution (``python repomedic_mcp/server.py``) does not put the
# project root on sys.path, so absolute core imports would fail.
if __package__ in (None, ""):
    _PROJECT_ROOT = Path(__file__).resolve().parent.parent
    if str(_PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(_PROJECT_ROOT))
    from config import ROOT as DEFAULT_REPO_ROOT
    from repomedic_mcp import tools
else:
    from config import ROOT as DEFAULT_REPO_ROOT
    from . import tools

from mcp.server import MCPServer

SERVER_NAME = "RepoMedic Files"
SERVER_INSTRUCTIONS = (
    "可以读取当前 Run 工作区文件并运行配置的测试；禁止写入。"
)


def create_server(
    repo_root: Path | None = None,
    *,
    target_tests: tuple[str, ...] = (),
    regression_tests: tuple[str, ...] = (),
    test_image: str | None = None,
    test_timeout: float = 120.0,
) -> MCPServer:
    """Build an ``MCPServer`` bound to the current Run workspace."""
    root = Path(DEFAULT_REPO_ROOT if repo_root is None else repo_root).resolve()
    server = MCPServer(SERVER_NAME, instructions=SERVER_INSTRUCTIONS)

    @server.tool()
    def list_files() -> list[str]:
        """列出当前工作区根目录中的文件和文件夹。"""
        return tools.list_files(root)

    @server.tool()
    def read_file(
        path: str,
        start_line: int = 1,
        end_line: int | None = None,
    ) -> str:
        """分页读取当前工作区内的 UTF-8 文本文件。"""
        return tools.read_file(root, path, start_line, end_line)

    @server.tool()
    def run_tests() -> tools.TestResult:
        """运行当前配置的目标测试；未配置时使用旧固定 unittest runner。"""
        if target_tests:
            return tools.run_workspace_tests(
                root,
                target_tests,
                image=test_image,
                timeout=test_timeout,
            )
        return tools.run_tests(root)

    return server


# Module-level server used by ``main()`` and the console script.
mcp = create_server()


def main() -> None:
    """Run the stdio MCP server for the current Run workspace."""
    import argparse

    parser = argparse.ArgumentParser(prog="repomedic-mcp")
    parser.add_argument(
        "--repo", type=Path,
        help="当前 Run 的隔离工作区；省略时使用 config.ROOT（兼容旧模式）",
    )
    parser.add_argument("--target-test", action="append", default=[])
    parser.add_argument("--regression-test", action="append", default=[])
    parser.add_argument("--test-image", default=None)
    parser.add_argument("--test-timeout", type=float, default=120.0)
    args = parser.parse_args()
    server = create_server(
        args.repo,
        target_tests=tuple(args.target_test),
        regression_tests=tuple(args.regression_test),
        test_image=args.test_image,
        test_timeout=args.test_timeout,
    ) if args.repo is not None or args.target_test else mcp
    server.run()


if __name__ == "__main__":
    main()
