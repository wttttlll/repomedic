# RepoMedic Phase 2 实施报告

日期：2026-12-07

Phase 2 完成并停止，未进入 Phase 3。

> 当前项目目录仍不是 Git 仓库；没有初始化 `.git`。所有进程/租约/崩溃测试
> 使用独立临时 SQLite 与临时 Git fixture；未删除用户历史 SQLite 数据。
> Docker daemon 与真实 LLM API 仍不可用，相关能力标注为未验证。

---

## 1. 修改文件与模块职责

### 新增

| 文件 | 职责 |
| --- | --- |
| `state/lease.py` | `RunLease` / `LeaseManager` / `LeaseKeeper`：SQLite 租约、fencing token、续租、释放 |
| `workspace/lock.py` | `WorkspaceLock`：OS 级 Worktree 独占锁，阻止旧执行者继续操作文件 |
| `runtime/tool_specs.py` | `SideEffect` / `ReplayPolicy` / `IdempotencyStrategy` / `ToolSpec` |
| `runtime/idempotency.py` | operation_id / invocation_id / idempotency_key |
| `runtime/tool_executor.py` | 统一执行权检查、幂等查询、结果复用、执行状态阻塞 |
| `runtime/recovery_engine.py` | RecoveryProbe / RecoveryPlan / Recovery Matrix |
| `tests/test_phase2_runtime.py` | Lease、锁、幂等、Recovery、Evidence、并发 Resume、回归重叠 |
| `tests/test_phase2_fault_injection.py` | 真实子进程崩溃/租约接管 |
| `tests/fault_injection/worker.py` | 真实进程故障注入 worker |
| `benchmarks/runtime_reliability.py` | 确定性 Runtime Reliability 基准 |
| `docs/CONSISTENCY.md` | 一致性语义与不保证事项 |

### 修改

| 文件 | 变更 |
| --- | --- |
| `state/models.py` | `lease_owner`/`lease_token`、LeaseLost/LeaseConflict、恢复失败类型 |
| `state/store.py` | `run_leases` 表、租约校验、幂等唯一索引、operation_id 迁移、Patch 事务租约校验 |
| `state/manager.py` | 租约获取/续租/释放、Patch 事务持久化、lease-aware commit |
| `state/journal.py` | `ToolRecord.operation_id` |
| `state/recovery.py` | RecoveryAction 扩展：REUSE/RETRY_SAFE/RESUME_VERIFICATION/FINALIZE/ROLLBACK/ABORT |
| `core/runner.py` | Lease/Lock 生命周期、ToolExecutor、幂等复用、Recovery Engine、所有权检查、证据 |
| `core/patch_controller.py` | APPLYING/APPLIED/VERIFYING 恢复、pending patch 重建、验证继续 |
| `workspace/manager.py` | `execution_lock`、工作区列表、活跃工作区清理保护 |
| `workspace/patch.py` | 执行锁检查、真实 diff/回滚状态 |
| `verification/executor.py` | JUnit failed ids、Docker daemon 错误 INFRA、TestRun failed ids |
| `verification/baseline.py` | 回归基线允许已知目标失败，拒绝未解释失败 |
| `verification/results.py` | `failed_test_ids` |
| `verification/evidence.py` | 原子写、READY 标记、`is_complete()` |
| `repomedic_mcp/server.py` / `tools.py` | 当前 workspace、目标测试配置、统一 DockerPytestExecutor |
| `README.md`、`docs/ARCHITECTURE.md` | Phase 2 使用说明、状态机、租约/锁/恢复边界 |

---

## 2. Runtime 完整调用链

```text
run_agent
  -> StateManager.create
  -> WorkspaceSpec/GitWorktree（如启用）
  -> services_factory
  -> _start_execution
       -> LeaseManager.acquire(owner, ttl)      # SQLite，BEGIN IMMEDIATE
       -> LeaseKeeper.start()                   # 心跳续租
       -> WorkspaceLock.acquire()               # OS 独占锁
  -> _run_loop
       -> Baseline Gate
       -> LLM tool call
       -> ToolExecutor.prepare
            -> ownership/lease/lock 校验
            -> operation_id/idempotency_key
            -> Journal 查询/复用
       -> ToolDispatcher/Hook
       -> PatchController/PatchTransaction
       -> Checkpoint / Journal / Evidence
  -> finish/fail
  -> clear lease ownership（WAITING/INTERRUPTED）
  -> release lease + close WorkspaceLock
```

---

## 3. Run Lease、fencing 与实际保护范围

### 获取/续期/失效

- `run_leases(run_id, owner_id, fencing_token, acquired_at, expires_at,
  heartbeat_at)`。
- `acquire`：活跃且不同 owner → 拒绝；过期 → 接管并 token+1；同 owner 重新
  acquire 也递增 token。
- `LeaseKeeper`：每 TTL/3 续租；失败设置 lost；执行入口在下一次副作用前调用
  `assert_valid()` 并抛 `LeaseLost`。
- `StateStore.commit` 与 `record_patch_transaction` 在同一 SQLite 事务中校验
  owner/token/expiry；失效则拒绝写入。
- `release` 保留 fencing 行，将 expires_at 置 0；下一次接管继续递增 token。

### fencing token 的实际保护范围

- 保护：Agent 状态、Tool Journal、Checkpoint、PatchTransaction 的数据库提交。
- **不保护**：旧进程直接 `git apply`、写文件、启动子进程。
- 因此增加 `WorkspaceLock`：
  - 非阻塞 OS 文件锁；旧执行者未退出时新执行者拒绝接管；
  - 旧进程崩溃后 OS 释放锁；
  - 新执行者必须同时获得 Lease + WorkspaceLock 才能操作 Worktree。
- 无法确认旧执行者停止时：ResumeBlocked / 人工审批，不盲目接管。

---

## 4. 统一 ToolExecutor 与幂等

- `runtime/tool_executor.py` 统一：
  - `assert_ownership(spec)`：Lease + WorkspaceLock；
  - `prepare()`：计算稳定 operation/idempotency key；
  - 查找 Journal：成功/失败终态复用；EXECUTING/UNKNOWN 阻塞；PREPARED 可重试；
  - 参数规范化不一致 → 拒绝（idempotency conflict）。
- `SideEffect`：READ_ONLY / ISOLATED_EXECUTION / IDEMPOTENT_WRITE /
  TRANSACTIONAL_WRITE / EXTERNAL_WRITE / UNKNOWN。
- `run_tests` 不按纯只读处理：ISOLATED_EXECUTION，需要执行权，重放策略 RECONCILE。
- 幂等键：
  - `run_id + operation_id + target_version`；
  - `apply_patch`：补丁内容 SHA；
  - `write_file`：path+content SHA（legacy）；
  - `run_tests`：suite + 工作区 diff/status 版本；
  - 相同逻辑操作跨 tool_call_id/iteration 复用；不同补丁内容不同 key。
- SQLite 部分唯一索引覆盖 EXECUTING/UNKNOWN/SUCCEEDED/FAILED；PREPARED 可安全重试。

---

## 5. Recovery Matrix（实际实现）

| 实际状态 | 决策 |
| --- | --- |
| Patch PREPARED | RETRY_SAFE |
| Patch APPLYING/APPLIED，实际 diff SHA == patch SHA | RESUME_VERIFICATION |
| Patch APPLYING/APPLIED，无 diff 且工作区干净 | RETRY_SAFE |
| Patch 部分应用/内容不一致 | REQUIRE_APPROVAL |
| Patch VERIFYING，验证证据 SHA 匹配 | FINALIZE_ARTIFACT |
| Patch VERIFIED，Evidence 不完整 | FINALIZE_ARTIFACT |
| Patch ARTIFACT_READY，READY 完整 | REUSE_RESULT |
| Patch ROLLING_BACK | ROLLBACK |
| Patch CONFLICT/FAILED | REQUIRE_APPROVAL |
| Journal SUCCEEDED | REUSE_RESULT |
| Journal PREPARED/SKIPPED/MANUAL_RETRY | RETRY_SAFE |
| Journal EXECUTING apply_patch | RECONCILE |
| Journal EXECUTING run_tests | RECONCILE |
| 未知外部工具/未知状态 | REQUIRE_APPROVAL |
| 活跃其他 Lease | ABORT_CONFLICT |

Resume 时：
- Patch `APPLIED`/`VERIFYING` 会重建 PatchSet，继续验证，不重复 apply；
- `APPLYING` 且 diff 匹配时推进为 APPLIED 后验证；
- `ROLLING_BACK` 继续回滚后要求人工决定；
- EXECUTING/UNKNOWN 的 pending 工具在验证对账下使用恢复 replay，不盲目重放。

---

## 6. PatchTransaction 恢复与 Evidence 完成判定

- Patch 事务事件持久化 diff/base/f SHA/files；Resume 可重建 PatchSet。
- 强制不变量：每次尝试从 Worktree base commit 开始；`git apply --check` 后
  `git apply --index`；失败 `reset --hard` + `clean -fd` 仅作用于本 Run Worktree。
- 已验证补丁不因后续 API 异常/中断被回滚（Phase 1 回归保留）。
- Evidence：
  - 每个文件临时文件 + fsync + `os.replace`；
  - `manifest.json` 后写 `READY`，包含 manifest SHA256、必需文件、patch SHA256；
  - `is_complete()` 校验集合；不完整 Bundle 不能视为已交付。
- 单文件原子替换不等于整个 Bundle 原子提交；READY 是集合完成标记。

---

## 7. 补偿机制及限制

已实现：

- PatchSet 回滚（reset/clean 隔离 Worktree）。
- Worktree 清理所有权校验；活跃 Run 清理被拒绝。
- Docker/本地测试超时与容器/子进程终止。
- Lease/Lock 主动释放与进程崩溃后的 OS 锁释放。
- Evidence 不完整不标记 READY。

限制：

- 未实现任意外部 API 的补偿协议；未知外部写默认人工审批。
- 未实现跨系统补偿事务；不宣称所有外部副作用可逆。
- 未自动清理所有历史 Worktree；需要显式清理，默认保留失败现场。

---

## 8. 真实进程/多进程测试结果

`tests/test_phase2_fault_injection.py`：

- 两个真实进程：A 持租约，B `try_acquire` 被拒绝；A 被 kill 且租约过期后，
  B 获得更大 fencing token。
- 真实 `os._exit(99)`：副作用写入后退出，Journal 停留 `executing`，
  Recovery Engine 决策 `RECONCILE`，副作用计数仍为 1。
- 结果：`2 passed`。

`tests/test_phase2_runtime.py`：

- 并发 Resume 时 LeaseConflict → ResumeBlocked，原 lease 仍有效。
- 相同逻辑补丁被幂等复用，不重复 apply；Patch 事务状态只产生一组。
- Patch APPLIED/VERIFYING 恢复继续验证并生成 Evidence。
- 回归基线允许已知目标失败，未解释失败仍拒绝。
- 结果：`test_phase2_runtime.py` 与 `test_phase2_fault_injection.py` 合计 29 passed。

---

## 9. Runtime Reliability Benchmark 实际数据

脚本：`benchmarks/runtime_reliability.py`
结果：`benchmarks/results/runtime_reliability.json`

固定 13 个故障场景 × 200 次 = 2600 decisions；无 LLM/Docker。

| 策略 | 正确率 | 自动恢复 | 安全阻塞 | 重复副作用 | 回滚率 |
| --- | ---: | ---: | ---: | ---: | ---: |
| B1 Phase 1 式保守策略（等价实现，非旧二进制） | 15.38% | 0 | 2000 | 200 | 0% |
| B2 Recovery Reconciliation | 92.31% | 2000 | 400 | 0 | 100% |
| B3 B2 + Lease-aware | 100.00% | 2000 | 600 | 0 | 100% |

- B1 对 `run_tests` EXECUTING 采用 RETRY，产生 200 次潜在重复副作用；
- B2 使用 RECONCILE，重复副作用 0；
- B3 对活跃其他 lease 返回 ABORT_CONFLICT，避免错误接管。
- Lease 并发实验 200 次：200 次并发拒绝、200 次过期安全接管、
  旧 token 失效。
- 基准总耗时约 2.34s，Python peak memory 约 150.6 KiB。

**限制**：B0 原始 Phase 1 可执行版本未保留，B1 是等价策略实现，不是历史二进制；
这些是确定性 RecoveryProbe 指标，不是真实 LLM 修复成功率。

---

## 10. 修改前后测试基线

Phase 1 结束（非 Docker）：

```text
196 passed, 3 skipped, 2 deselected
```

Phase 2 完成后（安装 PPT 依赖）：

```text
完整套件：2 failed, 226 passed, 3 skipped
排除 Docker：226 passed, 3 skipped, 2 deselected
```

不安装 python-pptx（排除 Docker）：

```text
224 passed, 4 skipped, 2 deselected
```

两个失败仍是 `tests/test_mcp_v2.py` 的真实 Docker Runner 测试；Docker daemon
未启动，返回 ERROR，未伪造通过。

日志：

- `docs/phase2_baseline_pytest.txt`
- `docs/phase2_after_pytest.txt`
- `docs/phase2_after_nodocker.txt`
- `docs/phase2_after_nopttx.txt`

---

## 11. 已实现能力

- SQLite Run Lease + 单调 fencing token + 心跳/过期/接管。
- 关键数据库写入 fencing 校验；旧 token 不能提交。
- Worktree OS 独占锁；旧执行者未停止时拒绝接管。
- 统一 ToolExecutor/幂等键/Journal 成功复用。
- Recovery Matrix A-H 的可解释决策。
- Patch APPLYING/APPLIED/VERIFYING 恢复继续验证，不重复 apply。
- Evidence READY 完成判定。
- 真实子进程崩溃/租约接管测试。
- Reliability Benchmark 实际 JSON。
- 回归基线目标测试重叠处理。
- MCP 配置目标测试后走统一 DockerPytestExecutor。
- Worktree 列表/活跃清理保护。

---

## 12. 尚未验证/已知风险

- **真实 Docker 未执行**：daemon 不可用；`DockerPytestExecutor` 只做代码路径和
  错误分类验证；CI Docker job 未在 GitHub 实跑。
- **真实 LLM 未调用**：无 API Key；所有 Agent 流程使用 FakeClient，不能证明
  真实模型修复能力。
- **Recovery 自动对账有限**：EXECUTING apply_patch 在没有持久化 patch diff/
  验证证据时仍可能进入人工审批；这不是完整的任意崩溃自动恢复。
- **Evidence FINALIZE_ARTIFACT**：已验证补丁的 manifest 恢复主要依赖已有证据；
  完整从持久化 Verification JSON 重建 manifest 仍有限。
- **外部副作用**：没有真实外部写工具；未知/不可逆外部操作必须人工审批，
  不宣称 Exactly-once。
- **单机范围**：没有分布式调度、跨机器 fencing 或 Redis/Kafka。
- **内容寻址幂等**：相同参数的不同逻辑操作在缺少显式 logical_scope 时可能被
  视为同一操作；这是明确的语义限制。
- **MCP**：read/list 绑定当前 workspace；配置目标测试走统一 executor，但完整
  本地/ MCP 证据报告合并仍可增强。
- **Worktree 清理**：默认保留，需显式清理；没有自动 GC。
- **测试可信边界**：pytest 同进程可被操纵，verification_level 仍为
  `limited_trust`。

---

## 13. Phase 3 入口

Phase 3 应从以下位置开始：

1. `runtime/recovery_engine.py`：把 RECONCILE/FINALIZE 从“决策”推进到可执行的
   自动对账（patch diff 持久化、验证证据重建 manifest）。
2. `state/lease.py` + `workspace/lock.py`：跨进程调试、锁超时/接管策略、
   资源清理与 fence 迁移测试。
3. `runtime/tool_executor.py`：外部工具幂等协议、补偿注册表。
4. `verification/`：固定 Docker 镜像 digest、隐藏测试、结果通道可信边界。
5. `workspace/`：自动 GC、失败现场保留策略、多 Worktree 生命周期。
6. `benchmarks/runtime_reliability.py`：更多真实崩溃窗口和资源泄漏指标。

Phase 2 已停止，不自动进入 Phase 3。
