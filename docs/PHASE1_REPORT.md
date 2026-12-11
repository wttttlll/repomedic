# RepoMedic Phase 1 实施报告

日期：2026-12-06

## 1. 修改前后架构差异

Phase 0 的执行链：

```text
agent -> core.runner -> write_file -> 单文件快照/测试
```

Phase 1 的执行链：

```text
repomedic repair --repo ... --target-test ...
  -> WorkspaceSpec
  -> GitWorkspaceManager.create(run_id)
       -> Git Worktree (detached at base commit)
       -> PathPolicy / protected files
       -> AgentState.metadata["workspace"]
  -> Verifier.reproduce_baseline()
       -> target test must FAIL
       -> regression baseline must PASS
  -> Agent Loop
       -> list_tree / search_code / read_file / show_diff
       -> apply_patch (multi-file Unified Diff)
       -> PatchTransaction PREPARED/APPLYING/APPLIED
       -> target test / integrity / regression / hidden test
       -> VERIFIED / ARTIFACT_READY 或 ROLLED_BACK
  -> EvidenceWriter
       -> manifest.json / baseline / patch.diff / target / regression / integrity
  -> AgentState.finish(... outcome=repaired|repair_failed ...)
```

用户原始工作区只读；默认只交付补丁和证据，不自动 commit/push。

## 2. 新增和修改文件

### 新增

| 文件 | 职责 |
| --- | --- |
| `workspace/spec.py` | `WorkspaceSpec`：repo、base revision、目标/回归测试、路径范围、Docker 镜像、补丁限制 |
| `workspace/manager.py` | `GitWorkspaceManager` / `Workspace`：创建 detached Worktree、base commit 校验、脏工作区提示、生命周期、清理 |
| `workspace/paths.py` | `PathPolicy`：路径穿越、绝对路径、符号链接、敏感文件、受保护测试文件 |
| `workspace/patch.py` | `PatchSet` / `PatchState` / `PatchTransaction`：Unified Diff 解析、校验、应用、回滚、真实 diff |
| `verification/results.py` | `TestRun` / `TestStatus`：结构化测试结果 |
| `verification/executor.py` | `LocalSubprocessExecutor`（仅可信 fixture）与 `DockerPytestExecutor`（生产默认） |
| `verification/integrity.py` | 受保护文件哈希快照与变更检测 |
| `verification/baseline.py` | Baseline Reproduction Gate、目标/回归/隐藏验证、补丁哈希绑定 |
| `verification/evidence.py` | Evidence Bundle 写入与 manifest |
| `core/patch_controller.py` | PatchSet 事务控制、验证、回滚、Resume guard |
| `tools/repo_tools.py` | `list_tree` / `search_code` / `read_file` / `show_diff` / `run_tests` |
| `tests/test_phase1_workspace.py` | Phase 1 场景 A-H 测试 |
| `tests/test_phase1_mcp_workspace.py` | MCP 工作区隔离测试 |

### 修改

| 文件 | 变更 |
| --- | --- |
| `agent.py` | `repair` CLI；`run_agent`/`resume_agent` 支持 `workspace_spec`、`services_factory`、`test_executor`；工作区服务装配；PPT/代码技能仍隔离 |
| `core/runner.py` | Baseline Gate、`apply_patch` 分支、PatchSet 验证、Patch 证据、失败/回滚语义、Workspace 服务字段 |
| `core/repair.py` | 新增 PatchSet 计数、baseline/last_patch/target/regression/integrity 字段 |
| `core/tool_dispatcher.py` | 新工作区工具路由、`apply_patch`、SubAgent 无固定文件白名单 |
| `tools/local_tools.py` | 移除 `calc.py` 硬编码；PathPolicy 控制读写；read_file 分页；run_tests suite 参数 |
| `tools/definitions.py` | 新增 list_tree/search_code/show_diff/apply_patch；read_file 行范围；run_tests suite |
| `hooks/hook_manager.py` | apply_patch 权限；受保护文件最小防线 |
| `subagents/test_analyst.py` | 移除 `calc.py/test_calc.py` 固定白名单，路径由 Workspace 执行层校验 |
| `repomedic_mcp/bridge.py` | 启动 MCP Server 时传递当前 Run 的 `--repo` |
| `repomedic_mcp/server.py` | `main()` 支持 `--repo`，绑定当前工作区 |
| `state/models.py` | 新增 baseline/workspace/patch 相关 FailureKind、RunOutcome.BASELINE_FAILED |
| `state/manager.py` | Patch 事务持久化、新的失败语义 |
| `state/store.py` | `patch_transactions` 与 `patch_transaction_events` 表 |
| `state/recovery.py` | apply_patch / list_tree / search_code / show_diff 工具分类 |
| `pyproject.toml` | 打包 workspace/verification 包 |
| `README.md`、`docs/ARCHITECTURE.md` | Phase 1 使用方式、安全边界、状态机、威胁模型 |

## 3. 完整真实调用链

```text
agent.main
  -> agent._repair_cli
  -> agent.run_agent(workspace_spec=...)
  -> core.runner.run_agent
       -> StateManager.create
       -> GitWorkspaceManager.create
            -> git worktree add --detach <path> <commit>
       -> services_factory -> agent._build_services(workspace, state, executor)
            -> PatchTransaction / PatchController / RepoWorkspaceTools / EvidenceWriter
       -> core.runner._run_loop
            -> Verifier.reproduce_baseline
            -> LLM tool call
            -> ToolDispatcher / HookManager
                 -> RepoWorkspaceTools (read/search/list/diff/tests)
                 -> PatchController.apply_patch
                      -> PatchTransaction.prepare/apply
                      -> StateStore.record_patch_transaction
            -> process_batch apply_patch
                 -> PatchController.verify_applied
                      -> Verifier.verify_patch
                           -> target / integrity / regression / hidden
                      -> PatchTransaction.artifact_ready 或 rollback
                 -> repair 状态同步
            -> finish
                 -> StateManager.finish(outcome/failure/recovery)
                 -> EvidenceWriter.write_manifest
```

## 4. Workspace 生命周期

```text
WorkspaceSpec.validate
  -> repo 必须是 Git root
  -> git rev-parse --verify <revision>^{commit}
  -> git status --porcelain（只记录，不 stash/reset/checkout）
  -> worktree_root 必须不在用户仓库内部
  -> git worktree add --detach <worktree_root>/<run_id> <commit>
  -> AgentState.metadata["workspace"] = {repo, base_commit, worktree, tests, ...}
  -> Run 结束
       -> 默认保留 worktree 供审查
       -> GitWorkspaceManager.cleanup 只删除本 Run 路径
```

- 非 Git 仓库明确拒绝。
- 脏用户仓库：使用指定 revision 的提交作为修复基线，未提交修改不带入；不会自动
  stash/checkout。
- 用户仓库前后对比：测试覆盖已暂存、未暂存、未跟踪文件，状态和哈希不变。
- Worktree 只隔离代码文件，不是安全沙箱。

## 5. PatchSet 状态机与一致性边界

```text
PREPARED -> APPLYING -> APPLIED -> VERIFYING -> VERIFIED -> ARTIFACT_READY
                    \-> CONFLICT / FAILED
VERIFYING -> ROLLING_BACK -> ROLLED_BACK
```

- `PREPARED`：解析 Unified Diff、检查路径/大小/文件数/受保护文件，持久化事务。
- `APPLYING`：先 `git apply --check`，再 `git apply --index`；一次应用全部文件。
- `APPLIED`：已写入隔离 worktree，但尚未验证。
- `VERIFYING`：目标测试、完整性、回归、隐藏测试。
- `VERIFIED`：测试证据通过；不代表已合并到用户仓库。
- `ARTIFACT_READY`：真实 `patch.diff` 已生成；默认不 push/commit。
- 任何失败/冲突：`git reset --hard <base_commit>` + `git clean -fd`，只作用于
  隔离 worktree。
- 一个 PatchSet 消耗一次修复机会；不再每写一个文件就测试。
- Git、SQLite、文件系统没有跨系统原子提交；单执行者下通过事务状态 + 内容哈希 +
  worktree reset 保证安全检查。多进程租约/fencing token 留到 Phase 2。
- 状态不确定（APPLYING/APPLIED/VERIFYING/ROLLING_BACK/CONFLICT/FAILED）时
  Resume 直接阻塞，不盲目重复应用补丁。

## 6. 验证流程与威胁模型

### Baseline Reproduction Gate

修复前必须满足：

- 目标测试确实执行；
- 状态是 FAIL；
- 收集到目标测试 id；
- 回归测试基线通过；
- 测试文件完整性快照成功。

拒绝：目标测试本来通过、收集失败、零测试、Docker 不可用、超时、
回归基线异常。基础设施异常不会当成 Bug 复现。

### Target / Regression / Integrity

- 修复后目标测试必须 PASS；
- 目标测试 id 集合必须与 baseline 一致；
- 测试文件、conftest.py、pytest.ini、pyproject.toml、requirements 等哈希不变；
- 回归测试必须 PASS；
- 隐藏测试路径存在时执行并必须 PASS；
- 交付 diff 的 SHA256 绑定到 manifest。

### 可信边界

当前验证等级是 **limited_trust**：

- 生产 Docker 执行器不依赖 `Ran N tests` stdout；使用退出码 + JUnit XML +
  test id 交叉验证。
- Docker 默认无网络、只读工作区、非 root、cap-drop、CPU/内存/pids 限制，
  不传递宿主机 API Key/SSH Key，不挂载 Docker socket。
- 测试文件不能通过 PatchSet 修改；运行后还会做哈希完整性检查。
- 但 pytest 与被测 Python 代码同进程运行，被测代码仍可能操纵测试框架或结果
  文件；XML/JSON/stdout 不是天然可信。当前机制不能宣称完全防止测试作弊。
- 真实 Docker 端到端尚未执行（本机 daemon 不可用）；测试使用
  `LocalSubprocessExecutor` 作为可信 fixture 执行器。

## 7. Evidence Bundle 实际示例

示例位于：

`docs/phase1_example_evidence/`

关键 manifest 字段（来自实际运行，不是手写）：

```json
{
  "run_id": "833a0ea0-b1d0-4f75-beff-a7b28650a9bd",
  "base_commit": "ed8734fcd7519e002be4ea7b3ffe9b2bb9748e76",
  "patch_id": "0195fc5f9c99d846",
  "patch_sha256": "2f7a2b0e2ecd899276226f3b9004899a77401b8863ce56502118e2fb713c8c62",
  "files": ["calculator.py", "service.py"],
  "outcome": "repaired",
  "verification_level": "limited_trust",
  "rollback_state": "artifact_ready",
  "tool_calls": 1
}
```

同一目录包含：

```text
baseline.json / baseline.log
patch.diff
target_tests.json / target_tests.log
regression_tests.json / regression_tests.log
integrity.json
trajectory.jsonl
report.md
manifest.json
workspace.json
```

## 8. 多文件修复测试案例

场景 A：`calculator.py` 的折扣计算和 `service.py` 的调用链必须同时修改。

- baseline：目标测试失败（`order_total(100)` 返回 101）；
- 单个 PatchSet 同时修改两个文件；
- 目标测试 PASS；
- 回归测试 PASS；
- 测试文件完整性 PASS；
- 用户仓库 `git status` 前后不变；
- 生成真实 `patch.diff` 和完整 Evidence Bundle。

其他场景：

- B：部分补丁冲突 → `git apply --check` 失败，worktree 无部分修改。
- C：目标通过但回归失败 → 回滚并拒绝交付。
- D：用户仓库有已暂存/未暂存/未跟踪文件 → 前后状态和哈希不变。
- E：修改/删除测试、conftest、伪造 stdout、零测试、目标已通过 → 拒绝。
- F：路径穿越、绝对路径、符号链接、敏感文件、超大补丁 → 拒绝。
- G：两个 Run 两个 Worktree → MCP 只读取各自工作区。
- H：事务状态 APPLYING/APPLIED 时 Resume → fail-closed 转人工审批。

## 9. 测试基线对比

Phase 0 结束基线（非 Docker）：

```text
174 passed, 3 skipped, 2 deselected
```

Phase 1 完成后（安装 PPT 依赖，非 Docker）：

```text
196 passed, 3 skipped, 2 deselected, 1 warning, 15 subtests passed
```

完整套件（含 Docker marker）：

```text
2 failed, 196 passed, 3 skipped
```

两个失败均为 `tests/test_mcp_v2.py` 的真实 Docker Runner 测试，原因是本机 Docker
daemon 未启动，返回 ERROR 而不是 PASS/FAIL；没有伪造通过。

不安装 python-pptx（模拟 CI 核心环境，非 Docker）：

```text
194 passed, 4 skipped, 2 deselected
```

日志：

- `docs/phase1_baseline_pytest.txt`
- `docs/phase1_after_pytest.txt`
- `docs/phase1_after_nodocker.txt`
- `docs/phase1_after_nopttx.txt`

## 10. 已实现能力

- 动态目标仓库 + Git revision + detached Worktree。
- 单 Run 独立 Workspace，用户仓库不被修改。
- 多文件 PatchSet，一次应用、一次验证、一次回滚。
- Baseline / Target / Regression / Integrity / Hidden Test 证据链。
- 测试文件与验证配置保护。
- 路径穿越、符号链接、敏感文件、补丁大小限制。
- `list_tree` / `search_code` / `read_file` 分页 / `show_diff` / `apply_patch` /
  `run_tests`。
- MCP Server 绑定当前 Run workspace（read tools）。
- Evidence Bundle 与 manifest。
- Resume 事务状态 guard（单执行者）。
- 失败语义与 Phase 0 状态机保持兼容。

## 11. 尚未验证 / 已知风险

- **真实 Docker 未执行**：daemon 未启动；`DockerPytestExecutor` 代码路径未做真实
  容器端到端验证。CI Docker job 已配置但未在 GitHub 实跑。
- **真实 LLM 未调用**：没有 API Key；所有 Agent 流程使用 FakeClient。
- CLI 生产路径默认 Docker；本机无法完成真实端到端修复。
- Docker 镜像必须包含 pytest；默认 `repomedic-pytest:3.12`，需要用户构建或通过
  `--test-image` 指定。
- 测试结果仍是 limited trust：同进程操纵 pytest 的风险未完全消除。
- PatchSet 状态持久化与文件系统操作不是跨系统原子事务；单执行者下依靠状态
  guard 和 reset；多进程租约/fencing 未实现。
- MCP `run_tests` 仍复用旧 unittest Runner（只读工具已绑定 workspace）；完整
  MCP 测试配置传递留到后续。
- Worktree 默认保留；清理需要显式调用 `GitWorkspaceManager.cleanup`；没有自动
  GC/保留策略。
- 非 Git 仓库明确拒绝。
- Evidence Bundle 中的命令可能包含本机绝对路径；公开报告前需要脱敏。

## 12. Phase 2 入口

Phase 2 应从以下位置继续：

1. `state/lease.py`（新增）：数据库租约、owner、expires_at、fencing token。
2. `runtime/tool_executor.py`（新增/提取）：把 `core.runner.process_batch` 的
   工具执行、幂等键、副作用分类下沉。
3. `state/store.py`：唯一幂等键约束、租约 CAS、冲突恢复。
4. `workspace/patch.py`：跨进程补丁事务恢复与 fencing token 校验。
5. `verification/executor.py`：Docker 镜像构建/固定 digest、隐藏测试隔离、
   外部结果通道。
6. `tests/fault_injection/`：在 Checkpoint、Tool Journal、Patch Apply、Verify
   之间注入崩溃点。

Phase 2 前不要宣称多进程 Exactly-once；当前只保证单执行者下的 fail-closed 检查。
