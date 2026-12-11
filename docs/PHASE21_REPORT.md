# RepoMedic Phase 2.1 实施报告

日期：2026-12-07

Phase 2.1 完成并停止，未进入 Phase 3。

> 当前目录仍无 `.git` 历史；没有初始化 Git，没有删除历史 SQLite 数据。
> 所有真实进程测试使用临时 SQLite/临时 Git fixture；临时 venv 已删除。

---

## 1. 已确认的问题与实际触发条件

| 问题 | 实际触发 | 影响 | 修复 |
|---|---|---|---|
| operation_id 由内容 SHA 生成 | 同一补丁因失败回滚后重新尝试；不同逻辑操作参数相同；跨 attempt 失败复用 | 无法表达“同一逻辑操作恢复”与“新逻辑操作”的区别；失败结果被永久复用 | 执行引擎在 Checkpoint 分配并持久化 operation_id；内容 SHA 仅做参数一致性 |
| 同一 operation 参数变化未可靠区分 | 恢复/重试时同 key 不同 args | 可能错误执行或错误复用 | 记录 arguments_digest，参数变化直接拒绝 |
| FAILED 工具结果一律复用 | run_tests Docker/基础设施临时失败；恢复同一 pending | 临时失败无法安全重试 | READ_ONLY/ISOLATED_EXECUTION 的 FAILED 允许新 attempt；事务/外部写不自动重试 |
| RecoveryAction 只返回决策 | APPLIED/VERIFYING/FINALIZE 等状态 | 恢复没有真正继续验证/交付 | Resume 接入 RESUME_VERIFICATION/FINALIZE_ARTIFACT/ROLLBACK；实际控制器重建 pending patch |
| 补丁 recovery 只比较输入 diff 与 git diff | 输入 Unified Diff 与 git diff 哈希不同 | 已应用补丁被误判为不确定 | 持久化实际 applied diff SHA；恢复比较实际结果 |
| Evidence READY 只绑定 manifest/patch | 修改 baseline/target/regression/log | 被篡改证据仍可能显示完整 | READY 记录每个必需文件 path/size/SHA256；is_complete 全量校验 |
| Windows 文本模式写入 patch.diff | actual diff 含 `\n`，磁盘变 `\r\n` | patch.diff 哈希与 verification 不一致，READY 永远失败 | Evidence 原子写使用 `newline=""` |
| Benchmark 2600 decisions 被误解为恢复 | 13 场景 × 200 重复 | 决策正确率被当作实际恢复成功率 | 拆分 Level 1 decision / Level 2 execution |
| 无 Git 版本追踪 | 无 commit/tag | 无法对比历史基线 | 生成源码 SHA256 清单；文档说明；不伪造历史 |

---

## 2. 修复文件

- `runtime/idempotency.py`：operation_id/attempt_id/invocation_id/arguments_digest。
- `runtime/tool_executor.py`：显式 operation_id、参数冲突、FAILED 重试策略。
- `runtime/tool_specs.py`：write_file/delegate 等不再使用内容寻址身份。
- `core/runner.py`：Checkpoint pending 持久化 operation_id；恢复复用；Resume 接入
  RESUME_VERIFICATION/FINALIZE_ARTIFACT；FINALIZE 证据重建；Lease/Lock。
- `workspace/patch.py`：持久化 applied diff SHA；跨状态保留；执行锁。
- `core/patch_controller.py`：APPLYING/APPLIED/VERIFYING 恢复；finalize artifact；
  pending patch 重建。
- `verification/evidence.py`：全文件 size/SHA256 READY；finalize_from_persisted；
  原子写 `newline=""`；路径/符号链接边界。
- `state/store.py`：幂等唯一索引排除 FAILED 以允许安全重试；operation_id 迁移。
- `state/manager.py`：prepare_manual 人工审批的过期租约清理；lease-aware commit。
- `tests/fault_injection/worker.py`：真实 patch crash、journal crash、workspace lock
  hold 模式。
- `tests/test_phase2_runtime.py`、`test_phase2_fault_injection.py`：新增真实回归。
- `benchmarks/runtime_reliability.py`：Level 1/Level 2 拆分。
- `.gitignore`：数据库、日志、data、Worktree、artifact。
- `docs/version_manifest.json`：源码 SHA256 清单（140 个文件，无 Git 历史）。

---

## 3. 逻辑操作身份与幂等实际语义

- `operation_id`：工具调用进入待执行 Checkpoint 时由 Runtime 分配并持久化。
- 恢复同一个 pending 调用：复用原 operation_id，不重复执行 SUCCEEDED 操作。
- 新的模型调用即使参数完全相同：新 operation_id，可以独立执行。
- `arguments_digest`：同一 operation_id 参数变化 → 拒绝。
- `attempt_id`/`invocation_id`：每次尝试独立；不把 tool_call_id 当逻辑身份。
- `idempotency_key = SHA256(run_id, operation_id, target_version)`。
- `run_tests` target_version 包含工作区 diff/status；工作区变化不复用旧测试结果。
- 只读/隔离执行 FAILED 允许新 attempt；事务写/外部写不自动重试。
- 系统不能自动识别“模型语义上的重试”；只有 Checkpoint/Journal 恢复链路复用
  operation_id。这是明确限制。

新增测试：

- 同一逻辑操作恢复复用成功结果。
- 不同 operation_id 相同参数生成不同 key 且可独立执行。
- 已回滚补丁可在新 attempt 重新应用。
- run_tests FAILED 不永久复用；target_version 改变生成新 key。
- 同 operation_id 参数变化拒绝。
- 工作区版本变化不复用旧测试结果。

---

## 4. Recovery Engine 真实闭环

修复后的执行路径：

```text
RecoveryProbe
  -> RecoveryPlan
  -> Resume
       -> restore PatchSet / pending patch
       -> RESUME_VERIFICATION: controller.recover_pending()
       -> FINALIZE_ARTIFACT: EvidenceWriter.finalize_from_persisted()
       -> ROLLBACK: transaction rollback
       -> REUSE_RESULT: Journal/Checkpoint 复用
       -> REQUIRE_APPROVAL/ABORT: WAITING_APPROVAL
```

实际恢复轨迹（真实进程）：

1. 父进程创建 Git Worktree，运行 baseline，记录 Evidence。
2. 子进程通过真实 PatchTransaction 应用多文件补丁，持久化 PREPARED/APPLYING/
   APPLIED，写 marker 后 `os._exit(99)`。
3. 父进程确认 Worktree diff 已存在，强制租约过期，获取新 Lease + WorkspaceLock。
4. 新 PatchController 从持久化 patch transaction 重建 PatchSet。
5. `recover_pending()` 继续 VERIFYING，不重复 apply。
6. 目标测试/回归测试 PASS，生成 patch/verification/READY。
7. `applying` 事务事件只出现 1 次；用户原始仓库不变。

Journal 终态后崩溃：子进程提交 tool.finished 后退出，Checkpoint 没有 tool result；
恢复从 Journal 重建 `PERSISTED_RESULT`，不重复执行工具。

---

## 5. 真实进程/子进程测试

`tests/test_phase2_fault_injection.py` 实际 5 个真实进程场景：

1. 持租约进程阻塞第二进程；kill + 过期后安全接管，token 递增。
2. 副作用写入后 `os._exit(99)`，Journal EXECUTING，RecoveryEngine RECONCILE，
   副作用计数仍 1。
3. 真实 PatchController + Git Worktree 应用多文件补丁后退出；恢复继续验证，
   applying 仅 1 次，evidence complete。
4. Journal SUCCEEDED 后、Checkpoint 更新前退出；恢复重建 tool result，不重复执行。
5. 旧进程持有 WorkspaceLock，新进程无法获取；旧进程退出后新进程才能获取。

结果：

```text
5 passed in 9.65s
```

---

## 6. Evidence Bundle 完整性

- READY 记录 manifest SHA256、base commit、patch SHA256。
- 每个必需证据文件记录 path/size/SHA256：manifest、report、trajectory、baseline、
  patch、target、regression、integrity 及日志。
- `is_complete()` 校验：
  - READY/manifest 存在；
  - manifest hash；
  - 路径非绝对/无 `..`/非符号链接/在 artifact 目录内；
  - 每个文件 size/SHA256；
  - patch.diff SHA 与 manifest/verification 绑定。
- 任意必需文件被修改/删除 → false。
- `finalize_from_persisted()` 可从持久化 verification/patch/baseline 重建
  manifest/READY；证据不足拒绝并进入人工审批。
- 示例：`docs/phase21_example_evidence/`（12 个文件全部绑定 hash）。
- 验证等级仍为 `limited_trust`；哈希只证明文件完整性，不证明测试内容真实性。

---

## 7. 修正后的 Benchmark

### Level 1：Recovery Decision Benchmark

13 个独立故障场景 × 200 次 = 2600 decisions；这是**决策矩阵**，不是 2600 次
真实崩溃恢复。

| 策略 | 正确率 | 决策标注 auto | 安全阻塞 | 错误决策 | 重复副作用风险 |
|---|---:|---:|---:|---:|---:|
| B1 Phase 1 式保守策略（simulated baseline） | 15.38% | 0 | 2000 | 600 | 200 |
| B2 Recovery Reconciliation | 92.31% | 2000 | 400 | 200 | 0 |
| B3 B2 + Lease-aware | 100.00% | 2000 | 600 | 0 | 0 |

- 2600 = correct + incorrect；auto/safe 是决策标签，不是实际执行成功。
- B1 是等价策略实现，不是原始 Phase 1 二进制；B0 未保留。
- B1 对 run_tests EXECUTING 使用 RETRY，因此记录 200 次潜在重复副作用风险；
  B2/B3 使用 RECONCILE，风险 0。

### Level 2：Execution Recovery Benchmark

真实 Runtime/SQLite/Worktree/子进程：

```text
real_process_scenarios = 5
pytest_returncode = 0
passed = true
duration = 12.3s
```

5/5 真实进程场景通过。它们验证实际执行与保护，但样本量小，不能推断总体
成功率；不把 Level 1 的 2000 次 auto 标签称为实际恢复成功。

结果文件：`benchmarks/results/runtime_reliability.json`。

---

## 8. 测试基线对比

Phase 2.1 开始（实际执行，无 PPT，非 Docker）：

```text
224 passed, 4 skipped, 2 deselected
```

Phase 2.1 完成后（安装 PPT）：

```text
完整套件：2 failed, 235 passed, 3 skipped
排除 Docker：235 passed, 3 skipped
```

不安装 PPT（排除 Docker）：

```text
233 passed, 4 skipped
```

两个失败仍为 `test_mcp_v2` 真实 Docker Runner；daemon 未启动，返回 ERROR；
未伪造通过。

日志：

- `docs/phase21_baseline.txt`
- `docs/phase21_after_pytest.txt`
- `docs/phase21_after_nodocker.txt`
- `docs/phase21_after_nopttx.txt`

---

## 9. Docker / 真实 LLM 验收状态

已检查并保存（不输出密钥）：

- Docker CLI：存在（`C:\Program Files\Docker\Docker\resources\bin\docker.EXE`）。
- Docker daemon：不可用（`docker info` / `docker images` 返回 1）。
- `apikey` / `DEEPSEEK_API_KEY`：未配置。
- `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` / `OPENAI_API_KEY`：未配置。
- 未读取或输出任何密钥明文；未将密钥写入仓库或 Evidence。
- 环境记录：`docs/phase21_environment.json`。

因此：

- **真实 Docker 验收：未执行**（daemon 不可用）。
- **真实 LLM 验收：未执行**（无 API Key）。
- FakeClient/本地 fixture 只证明 Runtime 协议，不冒充真实 LLM 验收。

用户环境可用后执行：

```bash
# 1) 启动 Docker Desktop / daemon，并准备包含 pytest 的镜像
docker pull python:3.12-slim
# 若使用默认 repomedic-pytest:3.12，需要本地构建该镜像并包含 pytest

# 2) 设置 API Key（不要写入仓库/日志）
export apikey=...
export DEEPSEEK_BASE_URL=...
export DEEPSEEK_MODEL=...

# 3) 真实 CLI 修复
python -m agent repair \
  --repo /path/to/python-git-repo \
  --issue "修复跨文件订单金额计算错误" \
  --target-test "tests/test_order.py::test_discount" \
  --regression-test "tests/" \
  --test-image repomedic-pytest:3.12

# 4) 查看 Evidence
ls data/artifacts/<run_id>/
```

---

## 10. 未解决风险 / 限制

- 真实 Docker 与真实 LLM 未验收；不能宣称端到端生产可用。
- RECONCILE 的自动对账依赖可确认的 patch diff/证据；无法确认时仍人工审批。
- FINALIZE_ARTIFACT 从持久化证据重建已验证补丁；未验证的补丁不会伪造。
- 外部副作用没有真实集成；未知/不可逆操作不自动重试。
- 同参数的新逻辑操作靠 operation_id 区分；模型语义重试不能自动识别。
- 单机架构；无跨机器 fencing/分布式调度。
- Worktree 默认保留，需显式清理；无自动 GC。
- 验证等级 limited_trust；测试同进程可被操纵。

---

## 11. 是否满足进入 Phase 3 的条件

**部分满足**：

- 单机 Runtime 的幂等、Lease/Lock、Journal/Checkpoint 恢复、Patch 恢复、
  Evidence 完整性和真实进程故障测试已形成闭环，非 Docker 测试 235 passed。
- **不满足真实端到端验收**：Docker daemon 与 API Key 缺失，真实 Docker/LLM
  修复未执行。因此不应把 Phase 2.1 标记为生产级完成。

建议：Phase 3 的主题应回到**仓库级代码理解、结构化索引和混合检索**；在开始
Phase 3 前，优先补一次真实 Docker + 真实 LLM 的跨文件修复验收。若环境持续
不可用，Phase 3 可以基于现有确定性/真实进程测试继续开发，但必须保留
“真实端到端未验证”的标记。

Phase 2.1 已停止，未进入 Phase 3。
