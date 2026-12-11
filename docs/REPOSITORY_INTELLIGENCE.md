# Repository Intelligence Engine

## 目标

面向真实 Python Git 仓库的 Graph-guided Code Retrieval。它不是向量数据库 RAG，
而是 AST 符号索引 + SQLite FTS5 BM25 + 静态依赖图 + traceback 定位 + 预算证据。

## 索引流程

```text
Workspace
  -> scanner (Git tracked/untracked Python, PathPolicy, size/budget)
  -> ast parser (module/class/function/async/nested)
  -> SQLite files/symbols/edges/unresolved/FTS5
  -> resolver (imports/calls/inheritance/test refs)
  -> workspace_version bound metadata
```

索引器只读取源码，不 import/exec 目标仓库代码。

## 符号身份

- `symbol_id = sha256(file_path, qualified_name, kind)[:20]`。
- qualified name 包含模块前缀，例如 `pkg.calculators.apply_discount`。
- 同名函数在不同文件/类中身份不同。
- 嵌套函数 `module.outer.inner`；类方法 `module.Class.method`。

## SQLite schema

```text
repositories(workspace_key, root, base_commit, workspace_version)
files(path, module_name, content_hash, parse_json, parse_error)
symbols(symbol_id, file_path, qualified_name, kind, start_line,
        end_line, signature, content_hash, parent_id, module_name,
        docstring, source_text)
edges(source, target, relation, source_file, source_line,
      confidence, resolution_method)
unresolved_references(source, expression, file, line, reason)
symbols_fts(symbol_id UNINDEXED, file_path UNINDEXED, name,
            qualified_name, signature, docstring, source) FTS5
index_metadata(key, value)
```

## 增量索引

- 以文件内容 SHA 检测新增/修改/删除。
- 未变化文件从 `files.parse_json` 恢复 ParsedFile，不重复 AST 解析。
- 变化文件重新 parse；删除文件移除 symbols/FTS。
- 每次变更后重新解析所有已解析文件的导入/调用边（跨文件引用刷新）。
- `workspace_version` 只在完整提交后写入；索引异常保留旧版本，下一次
  `ensure_current()` 检测并重建。
- PatchSet 应用/回滚/恢复后立即 refresh；Resume 新实例通过 workspace hash
  发现差异并增量更新。
- 不同 Run 使用不同索引数据库文件，避免未提交修改污染。

## 依赖图

边类型：CONTAINS / IMPORTS / CALLS / INHERITS / REFERENCES（预留）/
TEST_REFERENCES。每条边记录 confidence 和 resolution_method。

解析边界：

- 绝对/相对导入、alias、模块属性调用；
- 同文件/类方法/self.method/静态可解析调用；
- 继承；
- 测试文件到生产代码的静态 TEST_REFERENCES；
- 动态 getattr/反射/运行时绑定无法确认时写入 unresolved_references，不猜测。
- TEST_REFERENCES 是静态引用，不是运行时测试覆盖率。

图查询：正向/反向、1-2 跳、关系过滤、max_nodes、环检测、路径与置信度。

## BM25

- FTS5 `bm25()`；SQLite 返回越小越相关，对外分数取 `-bm25`。
- 标识符 tokenization：CamelCase/snake_case/路径/异常名。
- 支持 Top-K、路径/kind 过滤、异常 FTS 查询容错。
- FTS5 不可用时使用可测试的轻量 source_text 匹配降级，不伪造 BM25。

## Traceback

解析 pytest/unittest/普通 traceback、chained exceptions、Docker `/workspace`
路径映射；repo frames 与第三方 frames 区分；pytest 断言位置也映射到文件/行。
最后帧不假定为根因；依赖图从 stack/test 节点扩展。

## Hybrid Retrieval

```text
score = 0.38*lexical_norm + 0.30*traceback + 0.15*graph
      + 0.10*test_reference + 0.07*exact_symbol
```

- 测试符号和模块符号不作为候选根因；目标测试引用提升生产符号。
- 图分数 = 1/(1+distance) * edge_confidence；限制 max_nodes 防爆炸。
- 每条候选输出 score_breakdown、reasons、graph_paths、content_hash、
  workspace_version。
- 分数是可疑度/相关性，不是 Bug 概率。

## 预算证据

EvidenceSelector 按 max_chars/max_symbols 选择；去重 content hash 和重叠范围；
堆栈命中优先取附近行；超长函数截取 stack-focused excerpt；估算
`estimated_tokens=chars/4`，明确不是真实 tokenizer。

## 接入 Agent

Baseline 成功后：build/refresh index -> HybridRetriever.locate -> EvidenceSelector
-> 作为显式“仓库定位证据”消息注入 Agent，同时记录
`localization.json`、`retrieval_trace.jsonl`、`index_metadata.json`。

工具：`search_symbols`、`read_symbol`、`find_references`、
`get_dependencies`、`locate_bug`。全部经过 ToolExecutor；索引维护属于有副作用
的内部工具，失败时允许降级文件探索，但不会绕过 PathPolicy。

## 已验证限制

- 当前只支持 Python AST；动态调用、反射、运行时 monkeypatch 不能完整解析。
- unresolved references 数量在大型仓库可能较高。
- 测试断言失败时 pytest 可能只给测试文件帧，stack 信息有限，依赖 test refs/graph。
- 小 fixture benchmark 的 B0 文件级 Hit@5 容易偏高，不能代表大型仓库。
- 真实 LLM/Docker 尚未验收；定位指标不等于修复成功率。
