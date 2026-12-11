# RepoMedic 系统架构

本文档描述 RepoMedic 当前代码中的主要组件、执行路径与安全边界，重点区分 **LLM 提议的动作**和 **Python Runtime 实际允许的动作**。

## 架构总览

![Architecture](architecture.svg)

可编辑 Mermaid 源文件见 [`architecture.mmd`](architecture.mmd)。当前随附 SVG / PNG 图片由 [`architecture.dot`](architecture.dot) 使用 Graphviz 渲染；修改 Mermaid 并不会自动更新 SVG / PNG。

```mermaid
flowchart TB
    USER["Developer / CLI"] --> MAIN["Main Agent · agent.py"]
    MAIN <--> LLM["DeepSeek API"]
    MAIN --- SESSION["SessionManager + ContextCompressor"]
    MAIN --- SKILL["SkillLoader · repo-debug"]

    MAIN --> DISPATCH["Tool Dispatcher"]
    DISPATCH --> HOOK["HookManager · PreToolUse / PostToolUse"]

    HOOK -->|"list_files / read_file / run_tests"| BRIDGE["repomedic_mcp Bridge / Client"]
    BRIDGE --> SERVER["repomedic_mcp Server"]
    SERVER --> READ["Read-only repository tools"]
    SERVER --> DOCKER["Docker Test Runner"]

    HOOK -->|"write_file (authorized)"| WRITER["Local Python Writer · calc.py only"]
    WRITER --> VERIFY["Verification Controller"]
    VERIFY --> DOCKER
    VERIFY -->|"FAIL: retry; ERROR / TIMEOUT: rollback"| ROLLBACK["Snapshot + Rollback"]

    HOOK -->|"delegate_test_analysis"| SUB["Test Analyst Sub-agent"]
    SUB -->|"independent LLM context"| LLM
    SUB --> RO["Read-only Executor"]
    RO --> BRIDGE

    classDef primary fill:#eaf1fc,stroke:#4f7ebd,color:#1d3354,stroke-width:1.5px;
    classDef safety fill:#edf6f0,stroke:#659577,color:#234431,stroke-width:1.5px;
    classDef storage fill:#f5f5f5,stroke:#9aa2ae,color:#334155;
    class MAIN,DISPATCH,LLM,SUB primary;
    class HOOK,VERIFY,ROLLBACK,DOCKER safety;
    class SESSION,SKILL,READ storage;
```

## 1. Main Agent：工具编排与模型循环

入口是 `agent.py` 中的 `run_agent()`。用户指定权限模式后：

1. `SessionManager` 加载或创建会话，`ContextManager` 与 `ContextCompressor` 选择本轮发送的上下文。
2. `SkillLoader` 只发现并公布允许的 Skill 元数据（默认代码修复 profile 仅
   `repo-debug`）；模型通过 `load_skill` 按需加载完整 SKILL.md。Skill 文本
   **不修改**工具实际权限，单个损坏 Skill 不会阻断主流程。
3. Agent 调用 DeepSeek API（兼容 OpenAI Chat Completions），获得普通回答或结构化 Tool Calls。
4. 同一批模型工具调用先保存为 assistant 消息，再逐一执行，每个 `tool_call_id` 都回写一个 tool 消息。
5. `HOOKS.guard()` 包住实际分发；正常完成触发 Pre/Post 日志，拒绝或异常反馈给模型。

> 不存在“DeepSeek 直接修改磁盘”的路径。模型只提出工具调用，是否执行取决于 Runtime。

## 2. 只读路径：MCP 与本地工具

对 `list_files`、`read_file`、`run_tests`，在启动 `agent.py` 的正常 MCP 模式下：

```text
Main Agent → HookManager → repomedic_mcp Bridge/Client → repomedic_mcp Server
                                                       ├── list_files
                                                       ├── read_file
                                                       └── run_tests → core.test_runner → Docker
```

MCP 协议与 stdio 传输只存在于 `repomedic_mcp/`；`run_tests` 调用稳定核心
API `core.test_runner.run_unittest`。`integrations/` 不再包含 MCP 兼容层，
详见 [`MCP_PACKAGE.md`](MCP_PACKAGE.md)。

在单元测试和 Benchmark  模式下，`run_agent()` 也能使用本地 `run_tool()`。这两个执行入口不能误写成“Benchmark V1 也测过 MCP”：**Benchmark V1 当前绕过 MCP Server**。

## 3. 写入路径：Verification Controller

只有用户选择授权模式，主 Agent 才向模型暴露 `write_file`；Runtime 和 Hook 仍二次检查。写入限制到 `demo_repo/calc.py`。

```text
write_file request
    ↓
PreToolUse + 权限/次数检查
    ↓
任务开始前 calc.py 快照 + 独立备份
    ↓
原子写入 calc.py
    ↓
执行 Docker 单元测试，验证结构化结果
    ├── PASS          → 可确认当前修改通过现有测试
    ├── FAIL          → 最多 3 次修改尝试，仍失败则回滚
    ├── ERROR         → 环境异常，停止并回滚
    └── TIMEOUT       → 测试超时，停止并回滚
```

测试 `PASS` 必须具有相互一致的 `status="PASS"`、`passed=True`、`returncode=0` 和正数 `test_count`。仅靠模型的自然语言“修好了”不能达成验证成功。

**范围提醒：** Docker 隔离的是测试执行；主 Agent、会话管理、写入工具和其他进程不因此自动受 Docker 沙箱保护。

## 4. 子 Agent 委派路径

主 Agent 通过 `delegate_test_analysis` 启动 `TestAnalystSubAgent`：

- 使用自己的 `messages` 上下文与 DeepSeek 工具循环。
- 仅暴露 `list_files`、`read_file`、`run_tests`。
- `read_file` 限制为 `calc.py` 和 `test_calc.py`；全部工具经只读 executor 和 Hook。
- 最多 **4** 个模型步骤、**8** 次工具调用；每次模型请求设置 **20 秒**超时。
- 主 Agent 每个用户任务最多委派 **2** 次，防止重复启动。
- 子 Agent 输出分析结果，不自动拥有写入权，也不替代主 Agent 的最终验证证据。

## 5. Session、Skill、Hook 的不同职责

| 机制 | 功能 | 是否具有最终写入决策权 |
| --- | --- | --- |
| Session / Context | 恢复对话、压缩历史 | 否 |
| Skill | 向模型注入任务步骤与经验 | 否 |
| PreToolUse / Runtime | 拦截工具调用和限制路径、模式 | **是，按 Python 规则** |
| PostToolUse | 记录成功或失败 | 否 |
| OnVerificationFail | 记录 `FAIL / ERROR / TIMEOUT` 事件 | 否 |
| Verification Controller | 依据真实测试结果决定修复继续、成功或回滚 | **是** |

## 6. Benchmark V1 的证据等级

| 检查 | 当前支持情况 |
| --- | --- |
| Docker 真实单元测试与退出码 | 支持 |
| 测试文件是否被篡改 | 使用哈希检查 |
| 只读任务是否改动源码 | 使用哈希检查 |
| 授权修复后是否真实 PASS | 支持 |
| 跨 MCP 的端到端评测 | **未覆盖** |
| 子 Agent 的端到端评测 | **未覆盖** |
| 报告自然语言根因自动评分 | **未覆盖；人工复核** |
| 多次重复试验置信区间 | **未覆盖** |

2026-10-23 的一次实测中，四个 Benchmark 案例的自动行为检查均通过，两个修复案例最终测试 PASS；但这仍是**小样本验证**，不能推断通用成功率。

## 7. 运行状态语义（Phase 0）

生命周期与业务结果分离：

| 维度 | 类型 | 说明 |
| --- | --- | --- |
| 生命周期 | `RunStatus` | pending/running/waiting_approval/completed/failed/interrupted |
| 业务结果 | `RunOutcome` | repaired/diagnosed/repair_failed/infra_error/llm_error/max_iterations/... |
| 失败原因 | `FailureKind` | verification_failed/infra_unavailable/llm_api_error/rollback_conflict/... |
| 恢复决策 | `RecoveryDecision` | auto_resume/manual_approval/unrecoverable |

`run.finished.success` 仅在 `outcome` 为 `repaired` 或 `diagnosed` 且状态为
`completed` 时为 true。Docker ERROR/TIMEOUT、三次修复失败、最大迭代次数耗尽
均不会被记录为成功修复。旧 SQLite 行缺少新字段时按默认值加载，不删除历史数据。

## 8. 继续演进的方向

- 增加 MCP / Sub-agent 的真实 Benchmark，覆盖嵌套工具调用。
- 扩充 Bug 数据集和多次运行，记录可重复性。
- 引入任务级端到端 deadline、失败恢复与可观测性。
- 将单文件、单仓库的路径规则扩展为可配置、可审计的策略。

## 9. Phase 1：隔离工作区与 PatchSet 事务

### 9.1 Workspace 生命周期

```text
WorkspaceSpec(repo, base_revision, target/regression tests, paths)
  -> GitWorkspaceManager.create(run_id)
       -> git rev-parse <revision>^{commit}
       -> git status --porcelain（只记录，不 stash/checkout）
       -> git worktree add --detach <run_id> <commit>
       -> 持久化 run_id/repo/base_commit/worktree_path 到 AgentState.metadata
  -> Verifier.reproduce_baseline()
  -> Agent Loop / apply_patch
  -> cleanup: git worktree remove --force（只删除本 Run 拥有的路径）
```

Worktree 只提供代码工作区隔离，不是安全沙箱；Git、SQLite 与文件系统之间没有
跨系统原子提交。

### 9.2 PatchSet 状态机

```text
PREPARED -> APPLYING -> APPLIED -> VERIFYING -> VERIFIED -> ARTIFACT_READY
                    \-> CONFLICT / FAILED
VERIFYING -> ROLLING_BACK -> ROLLED_BACK
```

- `PREPARED`：解析 diff、校验路径/大小/受保护文件，尚未改动工作区。
- `APPLYING`：执行 `git apply --check`，然后 `git apply --index`。
- `APPLIED`：补丁已写入隔离 worktree，尚未通过目标/回归验证。
- `VERIFYING`：执行目标测试、完整性校验、回归测试、隐藏测试。
- `VERIFIED`：测试证据通过；不等于用户仓库已合并。
- `ARTIFACT_READY`：真实 diff 已写入 Evidence Bundle；仍不自动 push。
- 失败/冲突：`git reset --hard <base_commit>` + `git clean -fd` 只作用于
  worktree；用户仓库文件不受影响。

### 9.3 证据链与威胁模型

- Baseline Reproduction Gate：目标测试必须在修复前失败；已经通过、收集失败、
  零测试、Docker 不可用、超时均拒绝进入修复。
- Target Verification：修复后目标测试通过，且目标测试集合与 baseline 一致。
- Regression Verification：回归 baseline 必须通过；否则报告
  `regression_baseline_abnormal`，不盲目判断补丁引入回归。
- Test Integrity：对测试文件、`conftest.py`、`pytest.ini`、`pyproject.toml`、
  requirements 等计算 SHA256；补丁校验和执行后都检查。
- 生产 Docker 执行器不解析 `Ran N tests` stdout，使用退出码 + JUnit XML +
  test id 交叉验证；但仍属于**受限可信验证**：pytest 与被测代码同进程运行时，
  被测代码仍可能操纵测试框架。隐藏测试、测试文件只读挂载和完整性校验降低风险，
  不能宣称完全防止作弊。

### 9.4 Evidence Bundle

```text
data/artifacts/<run_id>/
  manifest.json       # repo/base/patch/outcome/verification_level/tool_calls
  baseline.json/.log  # 修复前目标/回归结果
  patch.diff          # 真实交付 diff
  target_tests.json/.log
  regression_tests.json/.log
  integrity.json
  trajectory.jsonl
  report.md
```

`manifest.verification_level = "limited_trust"`，并明确列出未验证事项。

## 10. Phase 2：Durable Agent Runtime

```text
Run
  -> StateManager.create
  -> LeaseManager.acquire(owner, ttl)         # SQLite run_leases / fencing token
  -> WorkspaceLock.acquire                    # OS 级 Worktree 独占锁
  -> LeaseKeeper heartbeat
  -> ToolExecutor.prepare
       -> ownership/lease/lock check
       -> operation_id + idempotency_key
       -> Journal 查询 / 复用
       -> PREPARED -> EXECUTING -> 工具 -> 结果
  -> Checkpoint / PatchTransaction
  -> terminal finish/fail
  -> clear lease ownership + release lease + close lock
```

### 10.1 执行权

- `run_leases(run_id, owner_id, fencing_token, acquired_at, expires_at,
  heartbeat_at)`；`fencing_token` 单调递增。
- `StateStore.commit` 在写 `agent_runs`、Tool Journal、PatchTransaction 前校验
  owner/token/expiry；失效抛 `LeaseLost`。
- `LeaseKeeper` 后台续租；失败后执行入口在副作用前 fail-closed。
- 数据库 fencing 不保护直接文件系统操作；`WorkspaceLock` 阻止旧执行者与新执行者
  同时操作 Worktree。旧进程崩溃后 OS 释放锁；旧进程未停止时新执行者拒绝接管。

### 10.2 ToolExecutor 与幂等

- `runtime/tool_specs.py`：SideEffect / ReplayPolicy / IdempotencyStrategy。
- `runtime/idempotency.py`：operation_id、invocation_id、idempotency_key。
- `runtime/tool_executor.py`：ownership 检查、幂等查询、成功结果复用、
  EXECUTING/UNKNOWN 阻塞。
- SQLite `tool_executions.idempotency_key` 建立部分唯一索引（终态/执行中）。
- 相同逻辑操作恢复使用相同 key；不同补丁内容生成不同 key；参数不一致拒绝。

### 10.3 Recovery Engine

`runtime/recovery_engine.py` 输入 Run/Lease/Journal/PatchTransaction/实际 diff/
Evidence 完整性，输出 `RecoveryPlan`：

- PREPARED → RETRY_SAFE
- APPLYING/APPLIED + diff 匹配 → RESUME_VERIFICATION
- diff 不匹配/部分应用 → REQUIRE_APPROVAL
- VERIFYING + 验证证据哈希匹配 → FINALIZE_ARTIFACT
- VERIFIED + Evidence 不完整 → FINALIZE_ARTIFACT
- ARTIFACT_READY + READY → REUSE_RESULT
- ROLLING_BACK → ROLLBACK
- Journal SUCCEEDED → REUSE_RESULT
- EXECUTING apply_patch/run_tests → RECONCILE
- 未知外部副作用 → REQUIRE_APPROVAL
- 活跃其他 Lease → ABORT_CONFLICT

### 10.4 Evidence 完成标记

`manifest.json` + `READY`（manifest SHA256、必需文件、patch SHA256）。
`EvidenceWriter.is_complete()` 校验集合；单个文件原子替换不等于集合原子提交。

### 10.5 故障注入与可靠性

`tests/fault_injection/worker.py` 使用真实子进程验证租约互斥、过期接管、
副作用后强制退出与 Recovery RECONCILE。`benchmarks/runtime_reliability.py`
生成确定性恢复矩阵统计；不调用 LLM/Docker，不伪造旧版本数据。

## 11. Phase 2.1：可靠性闭环修正

- **逻辑操作身份**：`operation_id` 在工具调用进入 Checkpoint 时由执行引擎分配并
  持久化；恢复同一待执行调用复用原 ID；新模型调用获得新 ID。内容 SHA256 仅用于
  参数一致性/资源版本校验。
- **尝试身份**：`attempt_id`/`invocation_id` 区分同一逻辑操作的不同执行尝试。
- **失败复用**：只读/隔离执行 FAILED 允许新 attempt；事务写/外部写不自动重试。
- **恢复闭环**：RECONCILE 对账、RESUME_VERIFICATION 继续验证、FINALIZE_ARTIFACT
  从持久化验证证据重建 manifest/READY、ROLLBACK 继续补偿。
- **Evidence 完整性**：READY 绑定 manifest SHA、base commit、patch SHA，以及所有
  必需文件的 size/SHA256；路径边界/符号链接/大小/哈希任一不符即失败。
- **真实进程故障测试**：实际 PatchController + Git Worktree 应用后 `os._exit`，
  恢复继续验证且 `applying` 事件只出现一次；Journal 终态后崩溃由 Journal 重建
  tool result；WorkspaceLock 在旧进程存活时阻止新执行者。
- **Benchmark 分层**：Level 1 是 RecoveryProbe 决策矩阵；Level 2 是真实子进程
  执行恢复测试。两者不再混用同一“自动恢复次数”。

## 12. Phase 3：Repository Intelligence

```text
Workspace
  -> scanner (Git/Python/PathPolicy)
  -> ast parser (module/class/function/async/nested)
  -> SQLite files/symbols/edges/unresolved + FTS5
  -> resolver (imports/calls/inheritance/test refs)
  -> traceback parser -> graph expansion
  -> HybridRetriever (BM25/stack/graph/test/exact)
  -> EvidenceSelector (budgeted)
  -> Agent localization evidence + tools
  -> patch -> index refresh -> verification -> Evidence Bundle
```

- Symbol identity: file + qualified name + kind; module-qualified names.
- Incremental: file SHA; unchanged parse_json reused; changed re-parsed; edges
  re-resolved globally; deleted symbols/FTS removed; workspace_version atomic.
- Graph: adjacency SQLite; forward/reverse BFS, depth/node limits, cycles,
  confidence/relations; unresolved references not guessed.
- BM25: FTS5 with `-bm25` normalization; identifier tokenization; fallback
  lexical matching.
- Traceback: pytest/unittest/Python/Docker path mapping; test-frame asserts
  and external frames separated.
- Hybrid score: 0.38 lexical + 0.30 traceback + 0.15 graph + 0.10 test ref +
  0.07 exact; explanations and graph paths retained.
- Evidence: char budget, symbol cap, overlap/hash dedup, stack-focused excerpt,
  estimated tokens.
- Agent: Baseline -> index -> initial localization evidence -> tools ->
  PatchSet -> index refresh -> verification/Evidence.
