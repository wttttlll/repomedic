# RepoMedic 一致性语义（Phase 2）

本文档说明 RepoMedic 实际保证什么、不保证什么。任何“Exactly-once”表述都必须
限定在本文的定义范围内。

## 1. 运行执行权：SQLite Lease + fencing token

- 每个 Run 在 SQLite `run_leases` 表中最多有一个执行者。
- `owner_id` 标识进程/主机；`fencing_token` 对每个 Run 单调递增。
- 获取租约是短事务 `BEGIN IMMEDIATE`：活跃且不同 owner 时拒绝；过期后允许
  接管，token 增加。
- 所有关键状态提交（`agent_runs`、Tool Journal 终态、PatchTransaction）在同一
  SQLite 事务中校验 owner + token + expires_at；失效则抛 `LeaseLost`，不写库。
- 后台 `LeaseKeeper` 每 TTL/3 续租；续租失败设置 lost，执行入口在下一次副作用
  前 fail-closed。
- 租约过期不代表旧执行者已经停止。数据库 fencing 只保护参与校验的数据库写入，
  **不能阻止旧进程直接写文件**。因此还有 Workspace OS 锁：
  - `WorkspaceLock` 对 Worktree 父目录的锁文件使用 OS 级非阻塞锁。
  - 新执行者即使获得新 fencing token，也必须先获得工作区锁；旧执行者仍存活时
    锁被占用，新执行者拒绝接管（ResumeBlocked）。
  - 旧进程崩溃后 OS 释放锁，新执行者才可接管。
  - 这样“数据库接管”与“文件系统接管”不会无条件同时发生。

安全接管条件：

1. Lease 已过期且新 token 获取成功；
2. 工作区 OS 锁可获取；
3. Worktree 路径/base commit 与持久化状态一致；
4. Recovery Engine 的检查结果不是 `REQUIRE_APPROVAL` / `ABORT_CONFLICT`。

无法确认旧执行者是否停止时，只阻塞或进入人工审批，不盲目接管。

## 2. 工具副作用分类

| 类型 | 示例 | 重放语义 |
| --- | --- | --- |
| READ_ONLY | read_file/list/search/show_diff | 在版本与权限约束下可安全重放（at-least-once） |
| ISOLATED_EXECUTION | run_tests/子 Agent | 必须在隔离/清理策略下重跑；不能宣称测试程序本身无副作用 |
| IDEMPOTENT_WRITE | 内容寻址写入 | 相同幂等键成功结果复用 |
| TRANSACTIONAL_WRITE | apply_patch / legacy write_file | 单执行者、隔离 Worktree、内容哈希、Journal + 回滚 |
| EXTERNAL_WRITE | generate_ppt、未登记 MCP 写 | 结果未知时禁止自动重试，进入人工对账 |
| UNKNOWN | 未知工具 | 默认最保守，禁止自动重试 |

`run_tests` **不**被当作纯只读；它可能写缓存、启动子进程或访问环境。当前
实现将其标记为 `ISOLATED_EXECUTION`，需要执行权；重放决策为 `RECONCILE`。

## 3. 幂等键

- `run_id`：任务标识。
- `iteration_id`：Agent 迭代标识。
- `tool_call_id`：模型协议标识，可能因 LLM 重试变化。
- `operation_id`：执行引擎在模型工具调用被接受为一批时分配并随 Checkpoint
  持久化；恢复同一未完成调用时复用原 ID。新的模型调用即使参数完全相同也
  获得新 ID。
- `attempt_id`：同一逻辑操作的一次具体执行尝试。
- `invocation_id`：一次工具调用执行记录。
- 参数内容 SHA256 用于验证“同一 operation_id 的参数没有变化”，不是操作身份。
- `idempotency_key = SHA256(run_id, operation_id, target_version)`。
- 相同 operation_id 的 SUCCEEDED 结果复用；参数规范化后不一致则拒绝。
- FAILED 结果：只读/隔离执行允许新 attempt 安全重试；事务写/外部写不自动
  重试，避免重复副作用。
- 工作区/测试配置变化会改变 target_version，因此不会复用旧测试结果。
- 新逻辑操作相同参数会生成新 key，可以独立执行。
- 系统不能从自然语言或模型行为自动识别“语义上的重试”；同一 operation_id
  只在 Checkpoint/Journal 恢复链路中复用。

## 4. 本地补丁事务

对单机单执行者，本地 PatchSet 提供“限定故障模型下的有效一次提交效果”：

1. PREPARED 先持久化（补丁 diff、base commit、文件清单）。
2. 应用前 `git apply --check` 全量检查；应用使用 `git apply --index`。
3. 应用后记录实际 diff SHA；验证证据绑定该 SHA。
4. 失败时 `git reset --hard <base>` + `git clean -fd` 只作用于本 Run Worktree。
5. Worktree OS 锁确保旧执行者不能与新执行者同时应用补丁。
6. Resume 时用 PatchTransaction、Journal、实际 diff SHA、Evidence 进行对账；
   确认已应用则继续验证，不重复应用。

**强制不变量**：每次补丁尝试从 Worktree 的 base commit 开始；Phase 2 不支持
在已有任意用户补丁上做事务快照。新增/删除/修改文件的回滚依赖 Git reset/clean
在隔离 Worktree 内完成。忽略文件、测试缓存等可能由测试进程产生；应用前检查
Worktree 干净，测试执行使用只读挂载（生产 Docker）或禁用 bytecode/cache
（本地 fixture）。

## 5. Recovery Matrix

| 场景 | 决策 | 说明 |
| --- | --- | --- |
| PREPARED，执行前崩溃 | RETRY_SAFE | 没有副作用 |
| 工具执行后、Journal 提交前崩溃 | RECONCILE / REQUIRE_APPROVAL | 通过文件/补丁哈希/事务对账；未知外部副作用人工 |
| Journal SUCCEEDED、Checkpoint 未更新 | REUSE_RESULT | 复用日志结果，补齐消息 |
| Patch APPLYING/APPLIED，diff 与 Patch SHA 一致 | RESUME_VERIFICATION | 不重复应用 |
| Patch APPLYING/APPLIED，无 diff 且工作区干净 | RETRY_SAFE | 可安全重试 |
| Patch 部分应用/内容不一致 | REQUIRE_APPROVAL | 不猜测 |
| Patch VERIFYING，验证证据哈希一致 | FINALIZE_ARTIFACT | 继续产物 |
| Patch VERIFIED，Evidence 不完整 | FINALIZE_ARTIFACT | 不重新改源码 |
| Patch ARTIFACT_READY，READY 完整 | REUSE_RESULT | 已交付 |
| Patch ROLLING_BACK | ROLLBACK | 继续补偿 |
| Patch CONFLICT/FAILED | REQUIRE_APPROVAL | 人工对账 |
| 活跃其他 Lease | ABORT_CONFLICT | 不接管 |
| 未知外部工具 | REQUIRE_APPROVAL | 不盲目重试 |

## 6. Evidence Bundle 完成判定

- 每个文件原子写入（临时文件 + fsync + replace）。
- `manifest.json` 生成后写入 `READY`，包含 manifest SHA256、base commit、
  patch SHA256，以及每个必需证据文件的路径/大小/SHA256。
- 必需文件包括 manifest、report、trajectory、baseline、patch、target、
  regression、integrity 及其对应日志。
- `is_complete()` 校验 READY、manifest hash、路径边界、符号链接、文件大小、
  每个文件 SHA256 和 patch.diff 哈希。
- 单个文件原子替换不等于整个 Bundle 原子提交；READY 是集合完成标记。
- `finalize_from_persisted()` 可在 manifest/READY 缺失时从持久化验证证据重建；
  证据不足时拒绝并进入人工审批。
- 文件完整性、验证结果真实性、执行环境可信度、代码修复正确性是四个不同概念；
  SHA256 只证明文件未被修改，不能证明测试内容真实可信。

## 7. 明确不保证

- SQLite WAL / 数据库 fencing 不能保证外部副作用 Exactly-once。
- Git Worktree 不自动提供跨文件原子事务；Phase 2 的补丁事务依赖 Check + reset。
- 数据库 fencing token 不能阻止旧进程直接操作文件系统；依靠 Workspace OS 锁
  和“无法确认旧执行者即拒绝接管”。
- 不是所有崩溃都能自动恢复；未知副作用进入人工审批。
- 测试通过不等于代码绝对正确；同进程 pytest 仍可被操纵。
- 当前单机架构不具备分布式容错/跨机器调度能力。
- 相同参数的不同逻辑操作在缺少显式 logical_scope 时可能被内容寻址幂等规则合并。

## 8. 故障注入验证

`tests/fault_injection/worker.py` 使用真实子进程：

- `hold_lease`：持租约进程运行，第二进程被拒绝；杀死后过期接管 token 递增。
- `crash_after_side_effect`：副作用写入后 `os._exit(99)`，Journal 停留 EXECUTING；
  Recovery Engine 决策 RECONCILE，副作用计数不增加。

这些测试验证的是 Runtime 协议，不替代真实 Docker/LLM 端到端修复。
