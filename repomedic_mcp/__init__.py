"""Standalone MCP package for RepoMedic.

This package owns the MCP protocol and transport concerns:

- ``repomedic_mcp.server``  -- stdio server entry point and tool registration
- ``repomedic_mcp.tools``   -- read-only tools exposed over MCP
- ``repomedic_mcp.bridge``  -- client-side adapter used by the Agent loop
- ``repomedic_mcp.client``  -- manual smoke-test client

Core behavior (Agent loop, verification, Docker test execution, domain
configuration) stays in ``core/`` and ``config.py``. This package must not
import ``agent`` or unrelated ``integrations`` modules.

Deliberately not named ``mcp``: a top-level ``mcp`` package would shadow the
installed Model Context Protocol SDK, which is imported as ``mcp``.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
