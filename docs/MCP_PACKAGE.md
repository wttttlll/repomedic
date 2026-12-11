# MCP 包边界（repomedic_mcp）

## 目标

把 MCP 协议与传输层从 `integrations/` 中拆出，核心业务继续留在 `core/`，
不复制扫描器、分析器、验证器或 Docker 执行逻辑。

## Before（历史结构）

```text
agent.py (CLI)
  └── integrations/mcp_bridge.py
        ├── mcp SDK Client / StdioServerParameters
        ├── MCP_REMOTE_TOOLS（与 config.py 重复定义）
        └── 启动 integrations/mcp_server.py

integrations/mcp_server.py
  ├── mcp.server.MCPServer
  ├── integrations/test_runner.py ──► sandbox/docker_runner.py
  └── demo_repo 路径策略

integrations/mcp_client.py ──► integrations/mcp_server.py
core / agent / benchmarks ──► integrations/test_runner.py
```

问题：MCP 的客户端、服务端、工具、共享测试入口都堆在 integration 层；
MCP Server 依赖 integration 内的共享执行器；测试入口也位于 integration 层。

## After

```text
repomedic_mcp/                 独立 MCP 包
  ├── server.py                stdio 入口 + create_server() + 工具注册
  ├── tools.py                 只读工具适配器（list_files / read_file / run_tests）
  ├── bridge.py                客户端适配器（发现、Schema 转换、结果解析）
  ├── client.py                手动 smoke-test 客户端
  ├── __main__.py              python -m repomedic_mcp
  └── __init__.py              包说明（刻意不命名为 mcp，避免遮蔽 SDK）

core/test_runner.py            共享测试执行 API（Docker only）
  └── sandbox/docker_runner.py
config.py                      ROOT / MAX_FILE_BYTES / MCP_REMOTE_TOOLS
agent.py                       CLI；仅 main() 延迟导入 repomedic_mcp.bridge
```

`integrations/` 不再包含 MCP 兼容层；旧的 `mcp_server.py`、`mcp_bridge.py`、
`mcp_client.py` 和 `test_runner.py` 已删除。

依赖方向：`agent → repomedic_mcp → core/config/sandbox`。`core` 不导入
`repomedic_mcp`，MCP 包不导入 `agent` 或 `integrations`，因此不存在环。

## 入口

| 用途 | 命令 |
| --- | --- |
| 启动 MCP Server | `python -m repomedic_mcp` |
| 直接脚本启动 | `python repomedic_mcp/server.py` |
| 安装后的 console script | `repomedic-mcp` |
| 冒烟测试客户端 | `python -m repomedic_mcp.client` |
| 在代码中构建 Server | `from repomedic_mcp.server import create_server` |

`create_server(repo_root)` 允许测试绑定临时仓库；省略时使用 `config.ROOT`。

## 兼容性

- 工具名、描述、输入 Schema、输出结构与错误消息保持不变。
- `run_tests` 仍委托 `core.test_runner.run_unittest`，最终执行 Docker。
- 旧路径 `integrations.mcp_server` / `mcp_bridge` / `mcp_client` /
  `test_runner` 已移除；同时删除了历史迁移脚本 `tests/upgrade_mcp_v2.py`。
- 新代码统一使用 `repomedic_mcp.*` 与 `core.test_runner`。

## 测试

`tests/test_mcp_package.py` 使用 MCP SDK 的进程内 transport，覆盖：

- Server 初始化元数据；
- 工具发现（名称、描述、Schema）；
- `list_files` / `read_file` / `run_tests` 成功调用；
- 缺少参数、绝对路径、路径穿越、目录、超大文件、非 UTF-8、符号链接；
- 未知工具与工具内部异常；
- 依赖方向（MCP 包不导入 `agent`/`integrations`，`core` 不导入 MCP 包）。

`tests/test_mcp_v2.py` 的 `test_shared_runner_*` 是真实 Docker 集成测试，
需要可用的 Docker daemon 与 `python:3.12-slim` 镜像；没有 Docker 时会得到
`ERROR` 而不是宿主机回退，这是预期的 fail-closed 行为。
