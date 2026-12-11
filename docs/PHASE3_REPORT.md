# RepoMedic Phase 3 实施报告

日期：2026-12-08

Phase 3 完成并停止，未进入 Phase 4。

> 项目目录仍无 `.git` 历史；未初始化 Git。真实 Docker/LLM 仍不可用，未伪造结果。
> Phase 3 索引/检索 Benchmark 不调用 LLM，不依赖 Docker。

---

## 1. 修改前后架构差异

Phase 2.1：

```text
Workspace -> Runtime/Lease/Patch -> Verification/Evidence
```

Phase 3：

```text
Workspace
  -> Baseline Reproduction
  -> RepositoryIndex (SQLite/FTS5)
       scanner -> AST parser -> resolver -> graph
  -> traceback parser
  -> HybridRetriever (BM25 + stack + graph + test refs)
  -> EvidenceSelector (budgeted)
  -> Agent reasoning / tools
  -> PatchSet -> index refresh -> verification
  -> Evidence Bundle + localization/index artifacts
```

新增 `repo_index/` 模块：

- `models.py`：Symbol/Edge/BugQuery/Traceback/Candidate/Evidence。
- `scanner.py`：Git 优先扫描、PathPolicy、大小/数量预算、敏感/符号链接保护。
- `parser_python.py`：标准库 AST，模块/类/函数/async/嵌套/方法/签名/装饰器/
  docstring/导入/继承/调用/行号/源码哈希。
- `resolver.py`：导入、别名、相对导入、调用、self.method、继承、
  TEST_REFERENCES、置信度、unresolved。
- `store.py`：SQLite schema、FTS5 BM25、邻接边、unresolved、metadata。
- `indexer.py`：全量/增量索引、workspace version、指标。
- `graph.py`：正/反向 BFS、深度/节点上限、环检测、路径。
- `lexical.py`：标识符 tokenization、FTS5 查询/归一化、降级。
- `stack_trace.py`：pytest/unittest/普通 traceback、Docker 路径、repo/external。
- `retrieval.py`：HybridRetriever、RRF/加权融合、理由/图路径。
- `evidence.py`：预算证据选择、去重、stack-focused excerpt。
- `tools.py`：search_symbols/read_symbol/find_references/get_dependencies/locate_bug。

修改：

- `agent.py`：每个 workspace Run 创建 RepositoryIndex/IndexTools。
- `core/runner.py`：Baseline 后构建索引、初始定位证据注入、Patch 后 refresh、
  异常/回滚后 refresh、Evidence 记录 localization/index metadata。
- `core/tool_dispatcher.py`：索引工具路由。
- `runtime/tool_specs.py`：INDEX_MAINTENANCE 副作用分类。
- `tools/definitions.py`：索引工具 schema。
- `verification/evidence.py`：localization.json / retrieval_trace.jsonl /
  index_metadata.json 与 READY 完整性。
- `workspace/manager.py`：Worktree 使用 LF checkout（`core.autocrlf=false`），
  修复 Windows CRLF 下 git apply 的可靠性。
- `workspace/patch.py`：受控 `--unidiff-zero` fallback（仅当常规 check 失败）。
- `config.py` / README / ARCHITECTURE：索引工具与定位边界。

---

## 2. AST 符号身份

- `symbol_id = sha256(file_path, qualified_name, kind)[:20]`。
- qualified name 带模块前缀：`pkg.calculators.apply_discount`。
- 同名函数在 `a/calc.py` 与 `b/calc.py` 中具有不同 symbol_id。
- 类方法 `module.Class.method`；嵌套 `module.outer.inner`。
- 每个 Symbol 带 start/end line、signature、decorators、docstring、
  content_hash、source_text、module_name、parent_id。

不执行目标代码：索引只 `ast.parse` 和读取文本；测试用带模块级副作用写 marker
的 fixture 验证 marker 未生成。

---

## 3. SQLite schema 与增量

表：

```text
repositories, files, symbols, edges,
unresolved_references, index_metadata, symbols_fts(FTS5)
```

增量：

- 文件 SHA 检测新增/修改/删除。
- 未变化文件从 `files.parse_json` 恢复，不重复 AST parse。
- 修改文件重新 parse；删除文件清除 symbols/FTS。
- 任何变化后重新解析所有文件的 import/call/inherit 边，避免跨文件过期引用。
- workspace_version 完整提交后才写入；异常保留旧版本，下次 ensure_current 重建。
- Patch apply/rollback/恢复后 refresh；新索引实例检测 hash 差异增量更新。
- 不同 Run 独立索引 DB 文件，测试两个 Worktree 互不污染。

实际索引指标（RepoMedic 自身 110 个 Python 文件，无 Git 历史，rglob 回退）：

```text
duration = 5.47s
files = 110
symbols = 1250
edges = 3462
unresolved = 5681
database = 11,763,712 bytes
```

Fixture benchmark 平均（20 个小仓库）：

```text
full index = 0.198s
incremental = 0.133s
db = 97,894 bytes
symbols = 8.0
edges = 8.8
```

---

## 4. 依赖图与解析边界

边：CONTAINS / IMPORTS / CALLS / INHERITS / TEST_REFERENCES。

- 支持绝对/相对导入、alias、模块属性调用、self.method、继承。
- 测试文件对生产代码的静态边标记 TEST_REFERENCES；明确不是运行时覆盖率。
- 无法静态确定的目标写入 unresolved_references，而不是猜测同名函数。
- 图查询支持正向/反向、1-2 跳、关系过滤、max_nodes、环检测、路径/置信度。
- 动态 getattr 在测试中实际留下 unresolved 记录。

实际 unresolved 在 RepoMedic 自身 5681 条，说明静态解析边界仍然明显；
这些不被当作确定调用图。

---

## 5. BM25 与混合检索

- SQLite FTS5 `bm25()`；返回负值，越小越相关；对外取 `-bm25` 并归一化。
- CamelCase/snake_case/路径/异常名 tokenization。
- FTS5 不可用时用 source_text 轻量匹配降级，行为可测试。
- 权重：

```text
0.38 lexical + 0.30 traceback + 0.15 graph
+ 0.10 test_reference + 0.07 exact_symbol
```

- 测试符号和模块符号不作为根因候选；目标测试静态引用提升生产符号。
- 图分数 `1/(1+distance) * edge_confidence`，max_nodes 限制。
- 每条候选有 score_breakdown、reasons、graph_paths、content_hash、
  workspace_version。
- 分数是相关性/可疑度，不是 Bug 概率。

---

## 6. Traceback 与证据选择

- 解析 `File "...", line N, in func`、pytest `path:line: in func`、
  pytest 断言位置 `path:line: Exception`、chained exceptions。
- Docker `/workspace/` 映射到 workspace 相对路径；第三方 site-packages/
  unittest 帧标记 external，不进入 repo frames。
- 证据选择预算 6000 chars / 8 symbols；去重 content hash 和重叠范围；
  堆栈命中优先附近行；超长函数截取 stack-focused excerpt；
  `estimated_tokens = chars/4` 明确为估算，不是真实 tokenizer。

---

## 7. Agent 主链路实际调用

`tests/test_repo_index.py::test_agent_main_chain_uses_repo_index_and_invalidates_after_patch`：

1. 真实 Worktree baseline（目标测试失败）。
2. Runner 自动构建 RepositoryIndex。
3. FakeClient 调用 `locate_bug`，索引工具返回候选/证据。
4. FakeClient 提交多文件 `apply_patch`。
5. PatchSet 验证 PASS。
6. Runner 在 patch 后 refresh index。
7. Evidence 生成 `localization.json`、`retrieval_trace.jsonl`、
   `index_metadata.json`，manifest 绑定它们。
8. 用户原始仓库未修改。

测试真实执行通过。

---

## 8. 跨文件故障定位实例

Benchmark case `multi_file_bug`（gold: `calculator.py`, `service.py`）：

- B1 BM25 只返回 `service.py`；
- B3/B4 通过 stack/test graph 返回 `service.py` 与 `calculator.py`，
  符号为 `service.order_total`、`calculator.apply_discount`；
- B4 证据预算选择给 Agent 的代码字符显著少于直接返回 Top-K 完整源码。

Case `cross_file_root_symptom`（ZeroDivision 在 calculator，根因 service 传 0）：
B1 返回 service 第一，B3/B4 因 stack/graph 将 calculator 排第一。这是一个
实际失败案例，说明“最后/所有 stack 帧 + 图扩展”仍不能自动判断 root vs
symptom；报告不修改 gold label，也不删除该不利案例。

---

## 9. Localization Benchmark 实际数据

20 个独立 Python Git fixture，3 个家族（commerce/library/accounts），
每个 case 有真实 pytest 失败日志；无 LLM/Docker。

| Variant | Hit@1 | Hit@5 | Hit@10 | Symbol Hit@5 | Recall@10 | MRR(file) | MRR(symbol) |
|---|---:|---:|---:|---:|---:|---:|---:|
| B0 keyword (file) | 0.45 | 1.00 | 1.00 | 0.00 | 1.00 | 0.6958 | 0.0000 |
| B1 BM25 | 0.60 | 0.75 | 0.75 | 0.75 | 0.725 | 0.6750 | 0.6167 |
| B2 BM25+Stack | 0.50 | 0.75 | 0.75 | 0.75 | 0.725 | 0.6250 | 0.5667 |
| B3 BM25+Stack+Graph | 0.50 | 0.90 | 0.90 | 0.90 | 0.900 | 0.6917 | 0.6000 |
| B4 Hybrid+Evidence | 0.50 | 0.90 | 0.90 | 0.90 | 0.900 | 0.6917 | 0.5958 |

关键真实结论：

- B0 文件级 Hit@5 1.0 是因为 fixture 很小、关键词统计容易覆盖；它不能给出
  符号级证据（Symbol Hit@5=0）。
- B3 graph 将 Hit@5/Recall 从 0.75 提升到 0.90，说明依赖图扩展对召回有效。
- B2 未提升 Hit@1；pytest 断言失败日志经常只包含测试文件帧，stack 信息有限。
- B4 未在所有指标上优于 B3；test reference 可能把 symptom 的服务层排前。
  这是实际算法问题，保留数据和案例，不删除不利结果。
- 这些是定位指标，不是真实 LLM 修复成功率。

文件：

- `benchmarks/results/localization_v1.json`
- `benchmarks/results/localization_v1.csv`
- `benchmarks/results/localization_v1.md`

---

## 10. 测试结果

Phase 3 开始（实际执行，无 PPT，非 Docker）：

```text
233 passed, 4 skipped, 2 deselected
```

Phase 3 完成后（安装 PPT）：

```text
完整套件：2 failed, 252 passed, 3 skipped
排除 Docker：252 passed, 3 skipped
```

不安装 PPT（排除 Docker）：

```text
250 passed, 4 skipped
```

两个失败仍为 `tests/test_mcp_v2.py` 真实 Docker Runner；daemon 未启动。

新增测试覆盖：

- AST 模块/类/async/嵌套/方法、同名符号；
- 相对导入、alias、继承、调用、TEST_REFERENCES；
- 动态调用 unresolved、语法错误不阻断；
- 不执行目标源码（模块级副作用 marker 未生成）；
- 增量新增/修改/删除、跨文件引用刷新；
- Patch apply/rollback 后索引失效与恢复；
- 两个 Run 索引隔离、新索引实例检测 workspace 变化；
- BM25 排序方向、FTS fallback、路径/敏感/符号链接；
- Docker 路径 traceback 映射；
- 图正向/反向/环/上限；
- 混合检索理由、证据预算/去重；
- 索引工具返回值；
- Agent 主链路 locate_bug + apply_patch + index refresh + Evidence。

---

## 11. 未解决 / 已知风险

- 动态调用、反射、monkeypatch 无法完整静态解析；RepoMedic 自身 5681 unresolved。
- pytest 断言失败 stack 往往缺失生产帧；需要更完整失败证据/静态 test refs。
- B2/B4 未提升 Hit@1；test reference 可能把 symptom 排前；需改进 root-cause
  scoring（caller/callee 方向、异常类型、测试断言表达式）。
- B0 小仓库 Hit@5 偏高；需要大型真实开源仓库数据集。
- Benchmark 全部为人工 fixture，不是开源真实 bug 数据集；无 gold 修复补丁。
- Index DB size 对大型仓库可能较高；当前无增量边局部更新，变更时重解析全部边。
- FTS5 依赖 SQLite 构建；有降级但不是完整 BM25 等价。
- 真实 Docker/LLM 仍未验收；Phase 3 定位指标不能宣称修复成功率。
- Agent 自动注入定位证据增加上下文；Token 预算仍是字符估算。

---

## 12. Phase 4 入口

Phase 4 应聚焦自适应上下文调度：
- 用真实 Tokenizer 替换 chars/4 估算；
- 按任务阶段动态分配代码证据、历史、工具结果预算；
- Evidence 外置 artifact + 按需 read；
- 多轮压缩不丢定位证据/约束；
- Function Calling 消息完整性；
- 清理当前重解析全部边的索引增量成本。

Phase 3 已停止，未进入 Phase 4。
