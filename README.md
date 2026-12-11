# RepoMedic

高可靠、证据驱动的自主代码诊断与修复 Agent。当前版本优先支持 Python Git 仓库和
unittest/pytest；Docker 是默认的不可信代码执行环境，Docker 不可用时返回基础设施
异常，不会静默降级到宿主机执行。

## 项目结构
- `benchmarks/` - 真实 Docker 基线与小样本 Agent 评测
- `context/` - 上下文选择、压缩与证据保护
- `core/` - Agent Loop、工具分发、验证与修复状态机
- `data/` - 运行状态与备份数据（运行产物）
- `docs/` - 架构、MCP 边界与 Phase 0 报告
- `hooks/` - 工具调用前后的权限与审计钩子
- `integrations/` - 可选外部集成（PPT）
- `repomedic_mcp/` - 独立 MCP 包（Server / Bridge / Client）
- `sandbox/` - Docker 测试沙箱
- `sessions/` - 会话存储
- `skills/` - 按需加载的 Skill
- `subagents/` - 只读 Test Analyst 子 Agent
- `repo_index/` - AST 符号索引、SQLite FTS5、依赖图、堆栈解析、混合检索
- `workspace/` - Git Worktree、WorkspaceSpec、路径策略、PatchSet 事务
- `verification/` - Baseline、目标/回归测试、完整性、Evidence Bundle
- `tests/` - 单元、集成与故障注入测试

## 安装与测试

```bash
# 核心依赖（不含 PPT）
pip install -e ".[test]"

# 可选：PPT 功能
pip install -e ".[test,ppt]"

# 核心单元测试（不需要 Docker）
python -m pytest tests -q -m "not docker"

# Docker 集成测试（需要 Docker daemon 与 python:3.12-slim）
python -m pytest tests -q -m docker
```

Docker daemon 不可用是环境限制，测试不会被伪造为通过；相关用例会失败或按
marker 排除。`docs/phase0_*_pytest.txt` 与 `docs/phase1_after_*` 保存真实结果。

## 隔离工作区修复（Phase 1）

```bash
repomedic repair \
  --repo /path/to/project \
  --issue "修复订单金额计算错误" \
  --target-test "tests/test_order.py::test_discount" \
  --regression-test "tests/"
```

- 目标仓库必须是 Git 仓库；每个 Run 从 `--base-revision`（默认 `HEAD`）创建
  detached Git Worktree。
- 用户未提交修改不会进入工作区；系统不会 stash/reset/checkout 用户分支。
- 默认不修改用户原始仓库，只交付 `patch.diff` 和 Evidence Bundle。
- 非 Git 仓库、Docker 不可用、Baseline 未复现都会 fail-closed。
- 目标测试与回归测试使用 `--test-image` 指定的镜像；镜像必须包含 pytest。
  默认 `REPOMEDIC_TEST_IMAGE` / `--test-image` 为 `repomedic-pytest:3.12`。

修复闭环：

```text
WorkspaceSpec -> Git Worktree -> Baseline Reproduction Gate
  -> code exploration -> apply_patch (multi-file PatchSet)
  -> target tests -> regression tests -> test integrity
  -> Evidence Bundle -> patch.diff / rollback
```

Evidence Bundle 位于 `data/artifacts/<run_id>/`（可通过 `--artifacts-root` 修改），
包含 `manifest.json`、`baseline.json`、`patch.diff`、`target_tests.json`、
`regression_tests.json`、`integrity.json`、`trajectory.jsonl`、`report.md`。

### 安全边界

- 路径策略在执行层拒绝绝对路径、`..`、符号链接逃逸、`.env`/私钥/凭证和受保护
  测试文件。
- `apply_patch` 只接受 Unified Diff，并受补丁大小/文件数限制。
- Docker 测试容器：只读工作区、无网络、cap-drop、非 root、CPU/内存/pids 限制，
  不传递宿主机 API Key/SSH Key，不挂载 Docker socket。
- 测试文件、`conftest.py`、`pytest.ini`、`pyproject.toml` 等受保护文件不允许
  被补丁修改；运行后还会校验哈希完整性。
- **受限可信验证**：pytest 与被测 Python 代码同进程运行，仍可能操纵测试框架；
  当前机制能抵御明显的删测试/改断言/伪造 stdout/零测试，但不宣称完全防止作弊。
- Phase 1 报告与 Evidence 示例见 [docs/PHASE1_REPORT.md](docs/PHASE1_REPORT.md)、
  `docs/phase1_example_evidence/`；Phase 2 一致性语义见
  [docs/CONSISTENCY.md](docs/CONSISTENCY.md)，Phase 2 报告见
  [docs/PHASE2_REPORT.md](docs/PHASE2_REPORT.md)，Phase 2.1 可靠性闭环报告见
  [docs/PHASE21_REPORT.md](docs/PHASE21_REPORT.md)。

## MCP

MCP 协议与传输层独立在 `repomedic_mcp/`，核心业务仍在 `core/`。
详细边界见 [docs/MCP_PACKAGE.md](docs/MCP_PACKAGE.md)。

```bash
# 启动 stdio MCP Server（也可用 python repomedic_mcp/server.py）
python -m repomedic_mcp

# 连接本机 Server 并发现/调用工具
python -m repomedic_mcp.client
```

MCP Server 当前只暴露 `list_files`、`read_file`、`run_tests` 三个只读工具。
MCP 相关实现统一位于 `repomedic_mcp/`，共享测试入口为 `core.test_runner`。

## 运行状态与 Resume

运行生命周期、业务结果和失败原因分开存储：

- `RunStatus`：`pending / running / waiting_approval / completed / failed / interrupted`
- `RunOutcome`：`repaired / diagnosed / repair_failed / infra_error / llm_error /
  max_iterations / interrupted / waiting_approval / state_conflict / abandoned /
  error`
- `FailureKind`：验证失败、基础设施不可用、LLM API 错误、最大轮数、用户中断、
  人工审批、状态冲突、回滚冲突等
- `RecoveryDecision`：自动恢复、人工审批、不可恢复

`run.finished` 只有在 `outcome` 为 `repaired` 或 `diagnosed` 且生命周期为
`completed` 时 `success=true`。失败修复、Docker ERROR/TIMEOUT、最大轮数耗尽
不会记录为成功。

状态、Checkpoint 与工具执行日志保存在 `data/state_data/agent_state.db`。
每次运行拥有独立 `run_id`，中断后可用同一个 `run_id` 继续。

```python
from agent import (
    ApprovalError,
    ResumeBlocked,
    abandon_resume,
    confirm_tool_executed,
    confirm_tool_not_executed,
    resume_agent,
)

# 使用原 Run 的 run_id、同一个 client / sessions 继续执行
answer = resume_agent(run_id, client, sessions)

# WAITING_APPROVAL：人工确认工具已执行，并补记真实结果
confirm_tool_executed(run_id, call_id, result, verified=True)

# 或确认工具未执行，允许 Resume 安全重试
confirm_tool_not_executed(
    run_id, call_id, expected_content=original_content
)

# 放弃恢复：不改动工作区，保留审计数据
abandon_resume(run_id, "人工确认放弃")
```

- `write_file` 的恢复会校验目标文件内容、备份路径和验证结果；文件不匹配时拒绝恢复。
- 回滚前会检查当前内容是否仍等于 Agent 最后一次写入；用户或其他进程修改过文件时
  拒绝覆盖并报告回滚冲突。该检查不是完整并发隔离，Phase 1 将引入 Git Worktree。
- `generate_ppt`、未知工具等无法可靠核对副作用的工具，默认阻止自动重试，必须由
  人工显式确认。
- 已完成/失败 Run 默认最多保留 5 个 Checkpoint；未完成 Run 的恢复数据不会被清理。

## Durable Runtime（Phase 2）

- SQLite `run_leases`：owner + 单调递增 fencing token + TTL + 心跳续租；
  所有关键状态提交校验 owner/token/expiry。
- `WorkspaceLock`：OS 级 Worktree 独占锁；旧执行者仍存活时新执行者拒绝接管，
  旧进程崩溃后 OS 释放锁。数据库 fencing 不能替代文件系统锁。
- `ToolExecutor`：执行引擎在 Checkpoint 中持久化 `operation_id`；参数 SHA 只
  用于一致性校验，不替代逻辑操作身份。新模型调用即使参数相同也获得新 ID；
  恢复同一未完成调用复用原 ID。`run_tests` 结果绑定工作区版本。
- Recovery Engine：PREPARED/APPLYING/APPLIED/VERIFYING/ARTIFACT_READY/
  ROLLING_BACK/未知外部副作用的对账决策；未知状态进入人工审批。
- Evidence Bundle 的 `READY` 记录每个必需文件的路径/大小/SHA256；不完整或
  被篡改的产物不能视为已交付；可从持久化验证证据重建。
- MCP `run_tests` 已接入统一 DockerPytestExecutor（配置 target tests 时）。

一致性边界、fencing 保护范围、恢复矩阵和不保证事项见
[docs/CONSISTENCY.md](docs/CONSISTENCY.md)。

```bash
# 确定性 Runtime Reliability 基准（不调用 LLM/Docker）
python benchmarks/runtime_reliability.py
# 真实子进程崩溃/租约测试
python -m pytest tests/test_phase2_fault_injection.py -q
```

Phase 2 仍为单机执行；不提供跨机器分布式调度、Redis/Kafka 或完整
Exactly-once 外部副作用保证。

## Repository Intelligence（Phase 3）

- 真实 Workspace 的 Python Git 仓库索引：AST 模块/类/函数/async/嵌套/方法，
  SQLite symbols/files/edges/unresolved + FTS5 BM25。
- 基于内容哈希的增量索引；PatchSet 应用/回滚/Resume 后自动失效并刷新。
- 静态依赖图：CONTAINS/IMPORTS/CALLS/INHERITS/TEST_REFERENCES，带置信度、
  路径与 unresolved；不猜测无法解析的动态调用。
- traceback 解析（pytest/unittest/Docker 路径）映射到符号；最后帧不假定为根因。
- HybridRetriever：BM25 + traceback + graph + test refs + exact，输出
  score_breakdown/reasons/graph_paths/workspace_version。
- 预算证据选择；`estimated_tokens = chars/4` 明确为估算。

Agent 工具：`locate_bug`、`search_symbols`、`read_symbol`、
`find_references`、`get_dependencies`。索引在 Baseline 成功后构建，Patch 后刷新；
定位证据写入 `localization.json`、`retrieval_trace.jsonl`、`index_metadata.json`。

```bash
python benchmarks/localization_benchmark.py
# 结果：benchmarks/results/localization_v1.{json,csv,md}
```

设计与边界见 [docs/REPOSITORY_INTELLIGENCE.md](docs/REPOSITORY_INTELLIGENCE.md)，
Phase 3 报告见 [docs/PHASE3_REPORT.md](docs/PHASE3_REPORT.md)。

## PPT（可选）

PPT 依赖（`python-pptx`、`Pillow`）位于 `.[ppt]` optional extra，不在核心导入链中。
默认代码修复模式不注入 PPT 指令，也不向模型暴露 PPT 工具。设置
`REPOMEDIC_ENABLE_PPT=1` 可启用 PPT 工具与提示词；PPT Skill 仍保留在 `skills/`。
核心 Agent 的 Skill catalog 默认只包含 `repo-debug`。

## Benchmark

```bash
python benchmarks/benchmark_v1.py --baseline-only --all
python benchmarks/benchmark_v1.py --all   # 需要 API Key 与 Docker
```

每个案例使用独立临时仓库、Session 和 SQLite 状态库，不会写入用户真实运行状态。
当前 Benchmark 仍是小样本行为验证，不能推断通用修复成功率。
