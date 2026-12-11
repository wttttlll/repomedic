"""Phase 3: AST index, graph, BM25, traceback and hybrid retrieval tests."""
from __future__ import annotations

import json
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

from repo_index.evidence import EvidenceSelector
from repo_index.graph import DependencyGraph
from repo_index.indexer import RepositoryIndex
from repo_index.lexical import identifier_tokens, search_symbols
from repo_index.retrieval import HybridRetriever
from repo_index.stack_trace import parse_traceback
from repo_index.tools import RepositoryIndexTools
from verification.executor import LocalSubprocessExecutor
from workspace.manager import GitWorkspaceManager
from workspace.spec import WorkspaceSpec


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(textwrap.dedent(text).encode("utf-8"))


def _make_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir()
    _write(repo, "pkg/__init__.py", "")
    _write(repo, "pkg/base.py", """\
        class Base:
            def label(self):
                return "base"
    """)
    _write(repo, "pkg/calculators.py", """\
        def apply_discount(price):
            return price

        async def compute_total_async(price):
            return apply_discount(price)

        def outer(price):
            def inner(value):
                return value + 1
            return inner(price)
    """)
    _write(repo, "pkg/service.py", """\
        from .calculators import apply_discount
        from . import calculators as calc


        def order_total(price):
            return apply_discount(price) + 1


        def alias_total(price):
            return calc.apply_discount(price)
    """)
    _write(repo, "pkg/derived.py", """\
        from .base import Base


        class Derived(Base):
            def label(self):
                return "derived"
    """)
    _write(repo, "pkg/cycle_a.py", """\
        from .cycle_b import cycle_b


        def cycle_a():
            return cycle_b()
    """)
    _write(repo, "pkg/cycle_b.py", """\
        from .cycle_a import cycle_a


        def cycle_b():
            return cycle_a()
    """)
    _write(repo, "pkg/dynamic.py", """\
        from . import calculators

        def dynamic_call(price):
            return getattr(calculators, "apply_discount")(price)
    """)
    _write(repo, "pkg/side_effect.py", """\
        from pathlib import Path

        Path("INDEX_EXECUTED").write_text("executed", encoding="utf-8")

        def harmless():
            return 1
    """)
    _write(repo, "other/calculators.py", """\
        def apply_discount(price):
            return price - 1
    """)
    _write(repo, "tests/test_orders.py", """\
        from pkg.service import order_total
        from pkg.derived import Derived


        def test_order_total():
            assert order_total(100) == 90


        def test_derived_label():
            assert Derived().label() == "derived"
    """)
    _write(repo, "unrelated.py", """\
        def totally_unrelated(value):
            return value * 2
    """)
    _write(repo, "broken.py", "def broken(:\n    pass\n")
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "a@b.c"],
        ["git", "config", "user.name", "t"],
        ["git", "add", "."],
        ["git", "commit", "-qm", "base"],
    ):
        subprocess.run(cmd, cwd=repo, check=True)
    return repo


@pytest.fixture
def indexed(tmp_path):
    repo = _make_repo(tmp_path)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_orders.py::test_order_total",),
        regression_tests=(),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
    )
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "index-run")
    index = RepositoryIndex(
        ws, tmp_path / "art" / "index" / "repo_index.sqlite3"
    )
    try:
        yield repo, ws, index
    finally:
        manager.cleanup(ws)


def test_ast_symbols_include_module_classes_async_and_nested(indexed):
    _, _, index = indexed
    index.build()
    names = {symbol.qualified_name for symbol in index.all_symbols()}
    assert "pkg.calculators.apply_discount" in names
    assert "pkg.calculators.compute_total_async" in names
    assert "pkg.calculators.outer" in names
    assert "pkg.calculators.outer.inner" in names
    assert "pkg.derived.Derived.label" in names
    assert "pkg.base.Base" in names
    # 同名函数在不同文件中有不同身份。
    same = [
        symbol for symbol in index.all_symbols()
        if symbol.name == "apply_discount"
    ]
    assert len(same) == 2
    assert len({symbol.symbol_id for symbol in same}) == 2


def test_syntax_error_file_does_not_abort_index(indexed):
    _, _, index = indexed
    metrics = index.build()
    assert any("broken.py" in item for item in metrics.parse_errors)
    assert index.store.counts()["symbols"] > 0


def test_imports_calls_inheritance_and_test_references(indexed):
    _, ws, index = indexed
    index.build()
    edges = []
    with index.store.connect() as conn:
        edges = [dict(row) for row in conn.execute("SELECT * FROM edges")]
    relations = {edge["relation_type"] for edge in edges}
    assert "CONTAINS" in relations
    assert "IMPORTS" in relations
    assert "CALLS" in relations
    assert "INHERITS" in relations
    assert "TEST_REFERENCES" in relations

    service_id = next(
        symbol.symbol_id for symbol in index.all_symbols()
        if symbol.qualified_name == "pkg.service.order_total"
    )
    calc_id = next(
        symbol.symbol_id for symbol in index.all_symbols()
        if symbol.qualified_name == "pkg.calculators.apply_discount"
    )
    neighbors = index.store.neighbors(service_id, direction="out")
    assert any(
        item["target_symbol_id"] == calc_id
        and item["relation_type"] == "CALLS"
        for item in neighbors
    )


def test_incremental_index_updates_only_changed_file(indexed):
    repo, ws, index = indexed
    index.build()
    first = index.store.counts()
    target = ws.worktree_path / "pkg/service.py"
    target.write_text(
        target.read_text(encoding="utf-8")
        + "\n\ndef extra_function():\n    return 1\n",
        encoding="utf-8",
    )
    metrics = index.refresh()
    assert metrics.files_parsed == 1
    assert metrics.files_scanned >= 9
    assert index.store.counts()["symbols"] > first["symbols"]
    assert any(
        symbol.qualified_name == "pkg.service.extra_function"
        for symbol in index.all_symbols()
    )


def test_deleted_file_symbols_and_cross_references_are_removed(indexed):
    repo, ws, index = indexed
    index.build()
    (ws.worktree_path / "pkg/calculators.py").unlink()
    metrics = index.refresh()
    assert metrics.files_deleted >= 1
    assert not any(
        symbol.file_path == "pkg/calculators.py"
        for symbol in index.all_symbols()
    )
    with index.store.connect() as conn:
        leftover = conn.execute(
            "SELECT COUNT(*) AS c FROM edges WHERE target_symbol_id "
            "NOT IN (SELECT symbol_id FROM symbols)"
        ).fetchone()["c"]
    assert leftover == 0


def test_workspace_version_changes_and_separate_indexes(tmp_path):
    repo = _make_repo(tmp_path)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_orders.py::test_order_total",),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
    )
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws1 = manager.create(spec, "run-a")
    ws2 = manager.create(spec, "run-b")
    try:
        i1 = RepositoryIndex(ws1, tmp_path / "a.db")
        i2 = RepositoryIndex(ws2, tmp_path / "b.db")
        v1 = i1.build().workspace_version
        v2 = i2.build().workspace_version
        assert v1 == v2
        (ws1.worktree_path / "pkg/service.py").write_text(
            "BROKEN = 1\n", encoding="utf-8"
        )
        v1b = i1.ensure_current().workspace_version
        v2b = i2.ensure_current().workspace_version
        assert v1b != v2b
        assert i2.symbols_in_file("pkg/service.py")
    finally:
        manager.cleanup(ws1)
        manager.cleanup(ws2)


def test_bm25_identifier_tokenization_and_fallback(indexed):
    _, _, index = indexed
    index.build()
    assert "order" in identifier_tokens("calculateOrderTotal")
    assert "total" in identifier_tokens("calculate_order_total")
    hits = search_symbols(
        index.store, identifier_tokens("order_total"), limit=20
    )
    assert hits
    assert all(
        (index.store.get_symbol(hit.symbol_id) or None)
        is not None for hit in hits
    )
    assert [hit.normalized for hit in hits] == sorted(
        [hit.normalized for hit in hits], reverse=True
    )
    # 强制轻量降级也不应崩溃。
    index.store.fts_enabled = False
    fallback = search_symbols(
        index.store, ["order_total"], limit=20
    )
    assert isinstance(fallback, list)


def test_stack_trace_maps_docker_paths_and_filters_external(indexed):
    _, ws, index = indexed
    index.build()
    text = """\
Traceback (most recent call last):
  File "/workspace/tests/test_orders.py", line 5, in test_order_total
    assert order_total(100) == 90
  File "/workspace/pkg/service.py", line 5, in order_total
    return apply_discount(price) + 1
  File "/workspace/pkg/calculators.py", line 2, in apply_discount
    return price
  File "/usr/lib/python3.12/unittest/case.py", line 1, in run
AssertionError: assert 101 == 90
"""
    trace = parse_traceback(
        text,
        workspace_root=ws.worktree_path,
        known_files=set(
            item["path"] for item in index.store.list_files()
        ),
    )
    assert trace.exception_type == "AssertionError"
    assert trace.repo_frames
    assert trace.repo_frames[0].file_path == "tests/test_orders.py"
    assert any(
        frame.file_path == "pkg/calculators.py"
        for frame in trace.repo_frames
    )
    assert all(
        "unittest" not in frame.file_path
        for frame in trace.repo_frames
    )


def test_graph_forward_reverse_cycles_and_limit(indexed):
    _, _, index = indexed
    index.build()
    graph = DependencyGraph(index.store)
    service = next(
        s for s in index.all_symbols()
        if s.qualified_name == "pkg.service.order_total"
    )
    forward = graph.forward(service.symbol_id, depth=2, max_nodes=20)
    reverse = graph.reverse(service.symbol_id, depth=2, max_nodes=20)
    assert forward.distances
    assert reverse.distances
    limited = graph.forward(service.symbol_id, depth=5, max_nodes=2)
    assert len(limited.distances) <= 2
    assert isinstance(limited.truncated, bool)
    cycle_symbol = next(
        s for s in index.all_symbols()
        if s.qualified_name == "pkg.cycle_a.cycle_a"
    )
    assert graph.has_cycle(cycle_symbol.symbol_id)


def test_hybrid_retrieval_and_evidence_budget(indexed):
    _, ws, index = indexed
    index.build()
    retriever = HybridRetriever(index)
    trace_text = """\
tests/test_orders.py:5: in test_order_total
    assert order_total(100) == 90
pkg/service.py:5: in order_total
    return apply_discount(price) + 1
pkg/calculators.py:2: in apply_discount
    return price
E   assert 101 == 90
"""
    trace = retriever.locate(
        "订单金额计算错误",
        trace_text,
        target_tests=("tests/test_orders.py::test_order_total",),
    )
    assert trace.candidates
    assert trace.candidates[0].reasons
    assert all(
        "workspace_version" in c.to_dict() for c in trace.candidates
    )
    selection = EvidenceSelector(
        max_chars=1200, max_symbols=3
    ).select(trace.candidates)
    assert selection.items
    assert selection.used_chars <= 1200
    assert selection.estimated_tokens > 0
    assert all(
        item.file_path and item.start_line <= item.end_line
        for item in selection.items
    )
    assert len({item.symbol_id for item in selection.items}) == len(
        selection.items
    )


def test_index_tools_return_explainable_results(indexed):
    _, _, index = indexed
    index.build()
    tools = RepositoryIndexTools(index)
    found = json.loads(tools.execute(
        "search_symbols", {"query": "order_total", "limit": 10}
    ))
    assert found["results"]
    assert any(
        item["qualified_name"] == "pkg.service.order_total"
        for item in found["results"]
    )
    symbol_id = found["results"][0]["symbol_id"]
    read = json.loads(tools.execute(
        "read_symbol", {"symbol_id": symbol_id}
    ))
    assert "content" in read
    deps = json.loads(tools.execute(
        "get_dependencies", {"symbol_id": symbol_id}
    ))
    assert "dependencies" in deps
    refs = json.loads(tools.execute(
        "find_references", {
            "qualified_name": "pkg.calculators.apply_discount",
            "depth": 1,
        }
    ))
    assert refs.get("references") is not None


def test_path_policy_blocks_sensitive_and_symlink(indexed):
    _, ws, _ = indexed
    policy = ws.policy
    (ws.worktree_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    with pytest.raises(Exception):
        policy.resolve_read(".env")
    outside = ws.worktree_path.parent / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    link = ws.worktree_path / "linked.py"
    try:
        link.symlink_to(outside)
    except OSError:
        return
    with pytest.raises(Exception):
        policy.resolve_read("linked.py")


def test_agent_main_chain_uses_repo_index_and_invalidates_after_patch(
    indexed, tmp_path, monkeypatch
):
    import copy
    import json as _json
    from types import SimpleNamespace
    import agent
    from state import SQLiteStateStore, StateManager
    from verification.executor import LocalSubprocessExecutor

    repo, _, _ = indexed
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_orders.py::test_order_total",),
        regression_tests=(),
        worktree_root=tmp_path / "agent-wt",
        artifacts_root=tmp_path / "agent-art",
        test_timeout=60,
    )
    manager = GitWorkspaceManager(worktree_root=tmp_path / "agent-wt")
    store = SQLiteStateStore(tmp_path / "agent-state.db")
    state_manager = StateManager(store)
    monkeypatch.setattr(agent, "STATE_MANAGER", state_manager)

    class Sessions:
        def __init__(self):
            self.data = [{"role": "system", "content": "system"}]
        def load(self, sid):
            return copy.deepcopy(self.data)
        def save(self, sid, messages):
            self.data = copy.deepcopy(messages)

    class Client:
        def __init__(self, *responses):
            self.responses = list(responses)
            self.requests = []
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self.create)
            )
        def create(self, **kwargs):
            self.requests.append(kwargs)
            return self.responses.pop(0)

    def reply(calls, text=None):
        return SimpleNamespace(
            choices=[SimpleNamespace(
                finish_reason="tool_calls" if calls else "stop",
                message=SimpleNamespace(
                    content=text,
                    tool_calls=[
                        SimpleNamespace(
                            id=f"c{i}",
                            function=SimpleNamespace(
                                name=name,
                                arguments=_json.dumps(args),
                            ),
                        )
                        for i, (name, args) in enumerate(calls, 1)
                    ] or None,
                ),
            )],
            usage=None,
        )

    patch = """\
diff --git a/pkg/calculators.py b/pkg/calculators.py
--- a/pkg/calculators.py
+++ b/pkg/calculators.py
@@ -1,2 +1,2 @@
 def apply_discount(price):
-    return price
+    return price * 0.9
diff --git a/pkg/service.py b/pkg/service.py
--- a/pkg/service.py
+++ b/pkg/service.py
@@ -5,2 +5,2 @@
 def order_total(price):
-    return apply_discount(price) + 1
+    return apply_discount(price)
"""
    client = Client(
        reply([(
            "locate_bug",
            {
                "description": "订单金额折扣错误",
                "traceback": "",
                "target_tests": [
                    "tests/test_orders.py::test_order_total"
                ],
                "max_chars": 2000,
            },
        )]),
        reply([("apply_patch", {"diff": patch})]),
        reply([], "修复完成"),
    )
    answer = agent.run_agent(
        "修复订单金额", client, Sessions(), "agent-index",
        allow_write=True,
        workspace_spec=spec,
        workspace_manager=manager,
        test_executor=LocalSubprocessExecutor(),
    )
    assert "PatchSet 验证成功" in answer
    tool_names = [
        call["function"]["name"]
        for request in client.requests
        for call in (request.get("messages") or [])
        if call.get("role") == "assistant"
        for call in (call.get("tool_calls") or [])
    ]
    assert "locate_bug" in tool_names
    run = store.list_runs(session_id="agent-index")[0]
    evidence = tmp_path / "agent-art" / run.run_id
    assert (evidence / "localization.json").is_file()
    assert (evidence / "retrieval_trace.jsonl").is_file()
    assert (evidence / "index_metadata.json").is_file()
    manifest = _json.loads(
        (evidence / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["localization"] == "localization.json"
    assert manifest["index_metadata"] == "index_metadata.json"
    # 补丁后索引已经刷新，且用户仓库未修改。
    assert (repo / "pkg/calculators.py").read_text().splitlines()[1] == (
        "    return price"
    )


def test_patch_apply_and_rollback_invalidate_index(indexed):
    from workspace.patch import PatchTransaction

    _, ws, index = indexed
    index.build()
    original = next(
        s for s in index.all_symbols()
        if s.qualified_name == "pkg.calculators.apply_discount"
    )
    patch_text = """\
diff --git a/pkg/calculators.py b/pkg/calculators.py
--- a/pkg/calculators.py
+++ b/pkg/calculators.py
@@ -1,2 +1,2 @@
 def apply_discount(price):
-    return price
+    return price * 0.9
"""
    tx = PatchTransaction(ws)
    patch = tx.prepare(patch_text)
    tx.apply(patch)
    index.refresh()
    changed = next(
        s for s in index.all_symbols()
        if s.qualified_name == "pkg.calculators.apply_discount"
    )
    assert changed.content_hash != original.content_hash
    tx.rollback(patch, reason="test")
    index.refresh()
    restored = next(
        s for s in index.all_symbols()
        if s.qualified_name == "pkg.calculators.apply_discount"
    )
    assert restored.content_hash == original.content_hash


def test_new_index_instance_detects_workspace_change(indexed, tmp_path):
    repo, ws, index = indexed
    index.build()
    target = ws.worktree_path / "pkg/service.py"
    target.write_bytes(
        target.read_bytes() + b"\n\ndef resumed_marker():\n    return 2\n"
    )
    reopened = RepositoryIndex(ws, index.db_path)
    metrics = reopened.ensure_current()
    assert metrics.files_parsed == 1
    assert any(
        symbol.qualified_name == "pkg.service.resumed_marker"
        for symbol in reopened.all_symbols()
    )


def test_dynamic_calls_are_recorded_unresolved(indexed):
    _, _, index = indexed
    index.build()
    unresolved = index.unresolved()
    assert any(
        "apply_discount" in item["expression"] or
        "getattr" in item["expression"]
        for item in unresolved
    )


def test_indexing_never_executes_target_modules(indexed):
    _, ws, index = indexed
    marker = ws.worktree_path / "INDEX_EXECUTED"
    if marker.exists():
        marker.unlink()
    index.build()
    assert not marker.exists()
