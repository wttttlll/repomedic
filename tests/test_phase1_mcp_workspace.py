"""Phase 1：MCP Server 必须绑定当前 Run 的工作区。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mcp import Client

from repomedic_mcp.server import create_server


class MCPWorkspaceIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root1 = base / "run1"
        self.root2 = base / "run2"
        self.root1.mkdir()
        self.root2.mkdir()
        (self.root1 / "only_run1.py").write_text(
            "RUN = 1\n", encoding="utf-8"
        )
        (self.root2 / "only_run2.py").write_text(
            "RUN = 2\n", encoding="utf-8"
        )
        self.server1 = create_server(self.root1)
        self.server2 = create_server(self.root2)

    async def test_each_server_reads_its_own_workspace(self):
        async with Client(self.server1) as client:
            listed = await client.call_tool("list_files", {})
            text = "\n".join(
                block.text for block in listed.content
                if getattr(block, "type", None) == "text"
            )
            self.assertIn("only_run1.py", text)
            self.assertNotIn("only_run2.py", text)

            read = await client.call_tool(
                "read_file", {"path": "only_run1.py"}
            )
            self.assertFalse(read.is_error)
            self.assertIn("RUN = 1", read.content[0].text)

            missing = await client.call_tool(
                "read_file", {"path": "only_run2.py"}
            )
            self.assertTrue(missing.is_error)

        async with Client(self.server2) as client:
            read = await client.call_tool(
                "read_file", {"path": "only_run2.py"}
            )
            self.assertFalse(read.is_error)
            self.assertIn("RUN = 2", read.content[0].text)

    async def test_mcp_path_traversal_is_rejected(self):
        async with Client(self.server1) as client:
            result = await client.call_tool(
                "read_file", {"path": "../run2/only_run2.py"}
            )
            self.assertTrue(result.is_error)



    async def test_configured_run_tests_uses_unified_executor(self):
        server = create_server(
            self.root1,
            target_tests=("tests/test_x.py::test_x",),
            test_image="definitely-not-a-repomedic-image:latest",
            test_timeout=10,
        )
        async with Client(server) as client:
            result = await client.call_tool("run_tests", {})
        text = chr(10).join(
            block.text for block in result.content
            if getattr(block, "type", None) == "text"
        )
        self.assertIn('"status"', text)
        self.assertIn("INFRA", text)


if __name__ == "__main__":
    unittest.main()
