"""Focused regression tests for the standalone ``repomedic_mcp`` package.

Uses the MCP SDK's in-process transport: no DeepSeek, Docker, or subprocess.
Covers initialization, tool discovery, successful calls, invalid arguments,
and tool error handling.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp import Client

import core
import repomedic_mcp
from repomedic_mcp.server import (
    SERVER_INSTRUCTIONS,
    SERVER_NAME,
    create_server,
)

CALC = "def add(a, b):\n    return a + b\n"
EXPECTED_TOOLS = {
    "list_files": ("列出当前工作区根目录中的文件和文件夹。", set(), None),
    "read_file": (
        "分页读取当前工作区内的 UTF-8 文本文件。",
        {"path", "start_line", "end_line"},
        ["path"],
    ),
    "run_tests": (
        "运行当前配置的目标测试；未配置时使用旧固定 unittest runner。",
        set(),
        None,
    ),
}


def content_text(result) -> str:
    return "\n".join(
        block.text for block in result.content
        if getattr(block, "type", None) == "text"
    )


class MCPServerPackageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "calc.py").write_text(CALC, encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "latin1.txt").write_bytes(b"\xff\xfe")
        (self.root / "big.txt").write_bytes(b"x" * (32 * 1024 + 1))
        self.server = create_server(self.root)

    async def test_initialization_exposes_server_metadata(self):
        self.assertEqual(self.server.name, SERVER_NAME)
        self.assertEqual(self.server.instructions, SERVER_INSTRUCTIONS)

    async def test_tool_discovery_matches_legacy_names_and_schemas(self):
        async with Client(self.server) as client:
            listed = await client.list_tools()

        tools = {tool.name: tool for tool in listed.tools}
        self.assertEqual(set(tools), set(EXPECTED_TOOLS))
        for name, (description, properties, required) in EXPECTED_TOOLS.items():
            tool = tools[name]
            self.assertEqual(tool.description, description, name)
            schema = tool.input_schema
            self.assertEqual(schema["type"], "object")
            self.assertEqual(set(schema.get("properties", {})), properties)
            self.assertEqual(schema.get("required"), required)

    async def test_list_files_success(self):
        async with Client(self.server) as client:
            result = await client.call_tool("list_files", {})

        self.assertFalse(result.is_error)
        self.assertEqual(
            result.structured_content,
            {"result": ["big.txt", "calc.py", "latin1.txt", "sub/"]},
        )

    async def test_read_file_success(self):
        async with Client(self.server) as client:
            result = await client.call_tool("read_file", {"path": "calc.py"})

        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content, {"result": CALC})
        self.assertEqual(content_text(result), CALC)

    async def test_run_tests_success_is_structured(self):
        expected = {
            "status": "PASS",
            "passed": True,
            "returncode": 0,
            "test_count": 1,
            "output": "Ran 1 test in 0.001s\nOK",
        }
        with patch("repomedic_mcp.tools.run_unittest", return_value=expected):
            async with Client(self.server) as client:
                result = await client.call_tool("run_tests", {})

        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content, expected)

    async def test_missing_required_argument_is_tool_error(self):
        async with Client(self.server) as client:
            result = await client.call_tool("read_file", {})

        self.assertTrue(result.is_error)
        self.assertIn("path", content_text(result))

    async def test_absolute_path_is_rejected(self):
        async with Client(self.server) as client:
            result = await client.call_tool(
                "read_file", {"path": str(self.root / "calc.py")}
            )

        self.assertTrue(result.is_error)
        self.assertIn("禁止使用绝对路径", content_text(result))

    async def test_path_traversal_is_rejected(self):
        async with Client(self.server) as client:
            result = await client.call_tool("read_file", {"path": "../agent.py"})

        self.assertTrue(result.is_error)
        self.assertIn("禁止读取工作区之外的文件", content_text(result))

    async def test_directory_is_not_readable(self):
        async with Client(self.server) as client:
            result = await client.call_tool("read_file", {"path": "sub"})

        self.assertTrue(result.is_error)
        self.assertIn("文件不存在: sub", content_text(result))

    async def test_large_text_file_is_paged_not_rejected(self):
        async with Client(self.server) as client:
            result = await client.call_tool("read_file", {"path": "big.txt"})

        self.assertFalse(result.is_error)
        self.assertEqual(
            len(content_text(result)), 32 * 1024 + 1
        )

    async def test_non_utf8_file_is_rejected(self):
        async with Client(self.server) as client:
            result = await client.call_tool("read_file", {"path": "latin1.txt"})

        self.assertTrue(result.is_error)
        self.assertIn("只支持 UTF-8 文本文件", content_text(result))

    async def test_symlink_is_rejected(self):
        link = self.root / "link.txt"
        try:
            os.symlink(self.root / "calc.py", link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        async with Client(self.server) as client:
            result = await client.call_tool("read_file", {"path": "link.txt"})

        self.assertTrue(result.is_error)
        self.assertIn("禁止读取符号链接", content_text(result))

    async def test_unknown_tool_is_reported(self):
        async with Client(self.server) as client:
            result = await client.call_tool("delete_everything", {})

        self.assertTrue(result.is_error)
        self.assertIn("Unknown tool", content_text(result))

    async def test_unexpected_tool_crash_is_reported(self):
        with patch(
            "repomedic_mcp.tools.run_unittest",
            side_effect=RuntimeError("boom"),
        ):
            async with Client(self.server) as client:
                result = await client.call_tool("run_tests", {})

        self.assertTrue(result.is_error)
        self.assertIn("Error executing tool run_tests", content_text(result))

    async def test_missing_repository_root_is_reported(self):
        server = create_server(self.root / "missing")
        async with Client(server) as client:
            result = await client.call_tool("list_files", {})

        self.assertTrue(result.is_error)
        self.assertIn("工作区文件夹不存在", content_text(result))


class PackageBoundaryTests(unittest.TestCase):
    """Guard the dependency direction required by the refactor."""

    def test_mcp_package_does_not_import_cli_or_integrations(self):
        package_dir = Path(repomedic_mcp.__file__).resolve().parent
        for path in sorted(package_dir.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            with self.subTest(module=path.name):
                self.assertNotRegex(
                    source,
                    r"(?m)^\s*(?:from|import)\s+(?:agent|integrations)\b",
                )

    def test_core_does_not_import_mcp_package(self):
        core_dir = Path(core.__file__).resolve().parent
        for path in sorted(core_dir.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            with self.subTest(module=path.name):
                self.assertNotRegex(
                    source,
                    r"(?m)^\s*(?:from|import)\s+repomedic_mcp\b",
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
