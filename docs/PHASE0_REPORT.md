# RepoMedic Phase 0 实施报告

日期：2026-12-06

## 1. 范围与环境

本轮只处理正确性、状态语义、回滚安全、测试基线、依赖边界和工程基线，没有实现
Git Worktree 补丁事务、数据库租约、代码索引、BM25、并行补丁或完整 Policy Engine。

环境：

- Python 3.12.13
- pytest 9.2.0
- mcp 2.3.0
- python-pptx 1.0.2（仅本地验证；核心导入测试会主动屏蔽 pptx）
- Docker CLI 存在，但 Docker daemon 未启动
- 未配置真实 LLM API Key；Agent 行为测试使用 FakeClient
- 当前目录不是 Git 仓库，因此没有 `git diff`；改造前源码快照保存在临时目录，
  并用 `diff -ru` 核对改动

## 2. 已修复问题

### 2.1 运行状态语义（P0-1）

文件：`state/models.py`、`state/store.py`、`state/manager.py`、`core/runner.py`

- 新增 `RunOutcome`、`FailureKind`、`RecoveryDecision`，与 `RunStatus` 分离。
- `AgentState` 持久化 outcome / failure_kind / recovery_decision。
- `run.finished.success` 只在 outcome 为 `repaired` 或 `diagnosed` 且状态为
  `completed` 时为 true。
- 三次修复失败：`failed + repair_failed + verification_failed`。
- Docker ERROR/TIMEOUT：`failed + infra_error + infra_unavailable`。
- 最大轮数耗尽：`failed + max_iterations + max_steps_exhausted`。
- LLM API 异常（未验证写入已安全回滚）：`failed + llm_error + llm_api_error +
  unrecoverable`。
- 用户中断：`interrupted + interrupted + user_interrupted`；未验证写入回滚后
  recovery 为 `manual_approval`，自动 Resume 会 fail-closed 转为人工审批。
- 已验证补丁 + 后续异常/中断：保留补丁，outcome 仍记录 `repaired`，运行生命周期
  为 `interrupted`，failure_kind 记录 `llm_api_error` / `user_interrupted`，
  `run.finished.success` 不会被写成成功；可恢复决策为 `auto_resume`。
- 状态一致性冲突：记录 `state_conflict` 结果；终态持久化失败不会被静默改写为成功。
- 旧 SQLite state_json 缺少新字段时按默认值加载，不删除或重写历史数据；未做破坏性
  schema migration。

### 2.2 回滚安全（P0-2）

文件：`core/repair.py`、`core/runner.py`、`agent.py`

- `RepairState` 记录 `original_sha256`、`last_written_bytes`、`last_written_sha256`。
- `restore_file()` 在回滚前读取当前文件，与 Agent 最后一次写入比较；不一致时抛出
  `RollbackConflict`，不覆盖用户/外部进程修改。
- 回滚冲突会记录 `rollback_conflict`，最终结果标记为
  `repair_failed + rollback_conflict + unrecoverable`（终态 Run 不再宣称可自动
  Resume；错误信息明确要求人工检查工作区）。
- 已验证补丁不再因为后续 LLM API 异常或 Ctrl-C 被无条件回滚。
- 未验证写入在中断/异常时仍会安全回滚；由于 Journal 仍记录曾执行写入，恢复决策
  明确标记为 `manual_approval`，避免“声称可自动恢复”但实际被拒绝。
- 哈希检查是“读取后替换”的尽力检测，存在并发竞态；代码注释和文档均明确说明
  它不替代 Phase 1 的 Git Worktree 隔离。

### 2.3 测试与实现漂移（P0-6）

文件：`agent.py`、`tests/test_skill_loader.py`、`tests/test_refactor_regression.py`、
`tests/test_hooks_rollback.py`、`tests/test_state.py`（现有断言保留）

- `agent.py` 重新导出 `ResumeBlocked`、`ApprovalError`，修复 8 个恢复/人工确认测试。
- 按当前合理的 SkillLoader API 更新 `select` 旧测试：改为 `load_by_name()` +
  allowlist catalog；保留“显式加载、无关 Skill 不进入代码 profile、超大 Skill 拒绝、
  Skill 不授予权限”的行为断言。
- 旧测试不是靠删除或弱化断言通过；`test_state.py` 的 52 个测试全部通过。
- 新增状态、回滚、中断、已验证补丁保护测试。

### 2.4 PPT 与非核心 Skills 隔离（P0-8）

文件：`tools/local_tools.py`、`config.py`、`core/runner.py`、`skills/skill_loader.py`、
`pyproject.toml`、`tests/test_ppt.py`

- `python-pptx`/Pillow 从核心依赖移到 `.[ppt]` optional extra。
- `tools/local_tools.py` 不再顶层导入 PPT 生成器；PPT 分支内延迟加载，缺依赖时
  返回明确错误。
- 核心 `import agent` 不再需要 pptx；已用子进程屏蔽 `sys.modules['pptx']` 验证。
- 默认代码修复 profile 的 Skill catalog 只包含 `repo-debug`；PPT、论文、升学等
  Skill 不注入默认系统提示词。
- `REPOMEDIC_ENABLE_PPT=1` 时才暴露 PPT 工具并追加 PPT 提示词；PPT 文件与功能保留。
- SkillLoader 对单个损坏/超大 Skill 做异常隔离，记录 `errors`，不再让整个 Agent
  启动失败。

### 2.5 上下文超预算崩溃（P0-5）

文件：`context/context_compressor.py`

- 在 Selector 预算检查前增加 `_fit_messages_for_selector()`：只裁剪 tool 消息的
  content，不删除消息、不改变 `assistant.tool_calls` 与 `tool_call_id`。
- 逐级尝试 8000/4000/2000/1000/500/250/100/0 字符；原始完整输出仍保存在 Session。
- 若裁剪后仍超预算（例如单个 user 消息本身过大），显式抛 `ContextBudgetError`，
  不静默丢消息。
- 新增 50KB 当前轮工具输出测试，验证消息配对和原文不变。

### 2.6 CI、Benchmark 与文档（P0-6）

文件：`.github/workflows/mcp-ci.yml`、`benchmarks/benchmark_v1.py`、`README.md`、
`docs/ARCHITECTURE.md`、`state/checkpoint.py`

- CI 新增核心单元测试 job（`pytest -m "not docker"`）、MCP job、Docker 集成 job。
- Docker 测试使用 `@pytest.mark.docker`，本地无 daemon 时可明确排除，不会伪造通过。
- Benchmark 的 `run_real_agent()` 使用临时 workdir 内独立 `SQLiteStateStore`，并
  patch `agent.STATE_MANAGER`，不再污染真实状态数据库。
- `tests/test_refactor_regression.py`、`tests/test_hooks_rollback.py` 也将
  `agent.STATE_MANAGER` 指向临时数据库，避免普通测试写入用户真实运行记录。
- 更新 README 的状态语义、异常导出、PPT optional、测试命令和 Benchmark 说明。
- ARCHITECTURE 修正 SkillLoader 描述、Checkpoint 过期说明，新增状态语义表。

## 3. 新增/更新测试

新增：

- `tests/test_phase0_status.py`（12 个测试）
  - 三次修复失败不是 success
  - Docker ERROR 与 TIMEOUT 分类
  - 诊断完成是 success
  - 最大轮数不是 success
  - 已验证补丁在 API 异常后保留
  - 已验证补丁在 KeyboardInterrupt 后保留
  - 未验证中断回滚后转人工审批
  - 用户外部修改导致回滚冲突且不覆盖
  - 旧 state_json 兼容加载
  - 状态一致性冲突降级为失败
  - finish 持久化业务 outcome
- `tests/test_optional_dependencies.py`（4 个测试）
  - 无 pptx 时 `import agent`
  - 无 pptx 时 `import tools.local_tools`
  - 默认 Skill catalog 排除非代码 Skill
  - 默认不暴露 PPT 工具
- `tests/test_benchmark_isolation.py`（1 个测试）
  - Benchmark 使用临时状态数据库
- `tests/test_context_compressor.py` 新增 1 个测试
  - 50KB 当前轮工具输出在 Selector 前被安全裁剪，tool 配对完整，Session 原文不变

更新：

- `tests/test_skill_loader.py`：`select` → `load_by_name` / allowlist catalog，
  新增损坏 Skill 隔离、allowlist 过滤测试
- `tests/test_refactor_regression.py`、`tests/test_hooks_rollback.py`：
  去掉不存在的 `select` patch；hooks fake writer 改为字节写入，避免 Windows
  文本模式换行转换造成假冲突
- `tests/test_mcp_v2.py`：共享 Runner 测试标记为 `docker`
- `tests/test_ppt.py`：无 pptx 时 `importorskip`
- `pyproject.toml`：注册 `docker` marker

## 4. 真实测试结果

改造前基线（完整依赖，Docker 未启动）：

```text
35 failed, 124 passed, 3 skipped, 1 warning, 12 subtests passed
```

原始日志：`docs/phase0_baseline_pytest.txt`

改造后（完整套件）：

```text
2 failed, 174 passed, 3 skipped, 1 warning, 14 subtests passed
```

两个失败均为 `tests/test_mcp_v2.py` 的真实 Docker Runner 测试，原因是 Docker daemon
未启动，返回 `ERROR` 而不是 `FAIL` 或 PASS。这是环境限制，未被伪造为通过。

改造后（排除 Docker marker）：

```text
174 passed, 3 skipped, 2 deselected, 1 warning, 14 subtests passed
```

不安装 `python-pptx`（模拟 CI 核心环境，排除 Docker marker）：

```text
172 passed, 4 skipped, 2 deselected, 1 warning, 14 subtests passed
```

原始日志：`docs/phase0_after_pytest.txt`、`docs/phase0_after_pytest_nodocker.txt`、
`docs/phase0_after_nopttx.txt`

其他验证：

```text
python -m pytest tests/test_state.py -q        -> 52 passed
python -m pytest tests/test_mcp_package.py \
  tests/test_mcp_docker_integration.py -q      -> 22 passed, 1 skipped
python -c "import core.test_runner, repomedic_mcp.bridge, repomedic_mcp.server"
                                               -> imports ok
python -c "import sys; sys.modules['pptx']=None; import agent"
                                               -> agent ok without pptx
```

## 5. 尚未验证/未解决

- **Docker 真实集成未执行**：本机 Docker daemon 未启动。`test_mcp_v2` 的 2 个
  Docker 测试失败是环境限制；CI 已单独配置 Docker job，但尚未在 GitHub 上实际跑过。
- **真实 LLM 未调用**：没有 API Key；所有 Agent 行为验证使用 FakeClient。真实模型
  的工具选择、Token 用量和失败模式尚未验证。
- **Benchmark 未重跑**：需要 Docker 与 API Key；本轮只验证了状态库隔离路径。
- **状态终态持久化失败**：如果最终 `finish` 写入本身因数据库不可用失败，进程内会
  记录冲突并降级，但无法在数据库中留下终态；这是旁路状态存储的既有边界，Phase 2
  的租约/事务硬化应处理。
- **并发隔离**：回滚哈希检查不是原子并发隔离；真正隔离留给 Phase 1 Git Worktree。
- **测试证据可信边界**：本轮没有修复 stdout 可伪造、测试代码 monkeypatch unittest
  等验证边界；这属于后续 Phase 1/2 的证据通道与隐藏测试设计。
- **CI 未实际执行**：工作流文件已更新并通过本地命令等价验证，但未在 GitHub Actions
  上运行。

## 6. 兼容性影响

- 旧 SQLite 记录可加载；缺少 outcome/failure/recovery 字段时默认 `none`。
- `StateManager.finish()`/`fail()` 新增关键字参数，旧的 `success`/`interrupted`
  调用仍然可用。
- `AgentServices` 新增 `enable_ppt` 字段；`agent._build_services()` 已更新；
  测试中直接构造 `AgentServices` 的代码需要补该字段（当前仓库没有）。
- `AgentServices` 仍是内部 dataclass，不是稳定公共 API。
- `restore_original` 新增可选 `expected_current` 参数；旧的一参数调用仍可用。
- PPT 功能保留，但需要安装 `.[ppt]` 并设置 `REPOMEDIC_ENABLE_PPT=1` 才进入默认
  Agent 工具集。
- 默认 Skill catalog 只含 `repo-debug`；直接调用 `SkillLoader(root)` 仍可发现全部
  合法 Skill，兼容旧用法。

## 7. Phase 1 入口与剩余依赖

Phase 1 从以下入口开始：

1. `workspace/`：Git Worktree、PatchSet、Manifest、事务应用/回滚。
2. `verification/reproduce.py`：修复前 baseline 复现 gate。
3. `verification/integrity.py`：测试文件 manifest、隐藏测试、独立结果通道。
4. `tools/patch.py`：多文件 Unified Diff 工具，替换单文件 `write_file` 的默认路径。
5. `core/runner.py`：把“每次写入后测试”改为“PatchSet 应用后测试”。

Phase 1 前必须保留的约束：

- Worktree 本身不等于原子事务或 Exactly-once；仍需补丁标识、内容哈希、提交记录和
  恢复校验。
- 数据库租约需要 fencing token；Phase 2 前不宣称多进程安全。
- 幂等键不能只用 tool_call_id；需要稳定逻辑操作标识。
- 路径安全、符号链接、敏感文件、测试文件保护必须在 Phase 1 同步实现。
- 用户工作区一致性验收必须考虑已暂存、未暂存和未跟踪文件，不能只用 `git diff`。
- 测试报告文件/XML 不是天然可信；需要明确可信验证边界和威胁模型。
- 不能声称“测试通过 = 代码绝对正确”或“完全防止作弊”。
- 测试执行可能产生文件/进程副作用，不能无条件当作只读可重放工具。
