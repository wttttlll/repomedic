"""Phase 1：Workspace、PatchSet、Verification、Evidence 与安全边界。"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent
from state import SQLiteStateStore, StateManager
from verification.executor import LocalSubprocessExecutor
from workspace.manager import GitWorkspaceManager, WorkspaceError
from workspace.patch import (
    PatchApplyError,
    PatchState,
    PatchTransaction,
    PatchValidationError,
)
from workspace.paths import PathPolicy, WorkspacePathError
from workspace.spec import WorkspaceSpec


# ---------------------------------------------------------------- fixtures
def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stdout}")
    return result.stdout


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(textwrap.dedent(text), encoding="utf-8")


def make_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir()
    _write(repo, "calculator.py", """\
        def apply_discount(price):
            return price
    """)
    _write(repo, "service.py", """\
        from calculator import apply_discount


        def order_total(price):
            return apply_discount(price) + 1
    """)
    _write(repo, "tests/test_order.py", """\
        from service import order_total


        def test_discount():
            assert order_total(100) == 90
    """)
    _write(repo, "tests/test_regression.py", """\
        from service import order_total


        def test_regression_smoke():
            assert order_total(10) > 0
    """)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "RepoMedic Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    return repo


def make_spec(base: Path, repo: Path, **overrides) -> WorkspaceSpec:
    values = {
        "repo_path": repo,
        "target_tests": ("tests/test_order.py::test_discount",),
        "regression_tests": ("tests/test_regression.py",),
        "worktree_root": base / "worktrees",
        "artifacts_root": base / "artifacts",
        "test_timeout": 60.0,
    }
    values.update(overrides)
    return WorkspaceSpec(**values)


GOOD_DIFF = """\
diff --git a/calculator.py b/calculator.py
--- a/calculator.py
+++ b/calculator.py
@@ -1,2 +1,2 @@
 def apply_discount(price):
-    return price
+    return price * 0.9
diff --git a/service.py b/service.py
--- a/service.py
+++ b/service.py
@@ -4 +4 @@
-    return apply_discount(price) + 1
+    return apply_discount(price)
"""

BAD_DIFF = GOOD_DIFF.replace(
    "@@ -1,2 +1,2 @@",
    "@@ -99,2 +99,2 @@",
)


class FakeSessions:
    def __init__(self):
        self.data = [{"role": "system", "content": agent.SYSTEM_PROMPT}]

    def load(self, session_id):
        return copy.deepcopy(self.data)

    def save(self, session_id, messages):
        self.data = copy.deepcopy(messages)


class FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self.create)
        )

    def create(self, **kwargs):
        self.requests.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def tool_reply(calls):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="tool_calls",
            message=SimpleNamespace(
                content=None,
                tool_calls=[
                    SimpleNamespace(
                        id=f"call_{index}",
                        function=SimpleNamespace(
                            name=name,
                            arguments=json.dumps(args),
                        ),
                    )
                    for index, (name, args) in enumerate(calls, 1)
                ],
            ),
        )],
        usage=None,
    )


def text_reply(text="完成"):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content=text, tool_calls=None),
        )],
        usage=None,
    )


def run_workspace_agent(
    tmp_path, monkeypatch, *, diff=GOOD_DIFF, responses=None,
) -> tuple[str, object, object, object]:
    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(
        worktree_root=tmp_path / "worktrees",
        artifacts_root=tmp_path / "artifacts",
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    state_manager = StateManager(store)
    monkeypatch.setattr(agent, "STATE_MANAGER", state_manager)
    if responses is None:
        responses = [
            tool_reply([("apply_patch", {"diff": diff})]),
            text_reply("修复完成"),
        ]
    client = FakeClient(*responses)
    sessions = FakeSessions()
    answer = agent.run_agent(
        "修复订单金额",
        client,
        sessions,
        "session",
        allow_write=True,
        workspace_spec=spec,
        workspace_manager=manager,
        test_executor=LocalSubprocessExecutor(),
    )
    run = store.list_runs(session_id="session")[0]
    return answer, run, store, manager, repo, spec


def _status(repo: Path) -> str:
    return _git(repo, "status", "--porcelain=v1", "--untracked-files=all")


# ---------------------------------------------------------------- Workspace
def test_workspace_uses_detached_base_commit_and_cleanup(tmp_path):
    repo = make_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").strip()
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(
        worktree_root=tmp_path / "worktrees",
        artifacts_root=tmp_path / "artifacts",
    )
    ws = manager.create(spec, "run-abc")
    try:
        assert ws.base_commit == base
        assert ws.worktree_path.is_dir()
        assert _git(ws.worktree_path, "rev-parse", "HEAD").strip() == base
        assert ws.is_clean()
        assert "def apply_discount" in (
            ws.worktree_path / "calculator.py"
        ).read_text()
        assert (tmp_path / "artifacts" / "run-abc" / "workspace.json").is_file()
    finally:
        manager.cleanup(ws)
    assert not ws.worktree_path.exists()
    assert not (repo / "calculator.py").read_text().startswith("def apply_discount(price):\n    return price * 0")


def test_workspace_rejects_non_git_repo(tmp_path):
    repo = tmp_path / "plain"
    repo.mkdir()
    (repo / "x.py").write_text("x = 1\n", encoding="utf-8")
    spec = make_spec(tmp_path, repo)
    with pytest.raises(WorkspaceError):
        GitWorkspaceManager(worktree_root=tmp_path / "wt").create(
            spec, "run-1"
        )


# ---------------------------------------------------------------- Patch
def test_multifile_patchset_applies_and_verifies(tmp_path):
    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-patch")
    try:
        verifier = __import__(
            "verification.baseline", fromlist=["Verifier"]
        ).Verifier(ws, LocalSubprocessExecutor())
        baseline = verifier.reproduce_baseline()
        assert baseline.ok and baseline.reproduced
        states = []
        tx = PatchTransaction(
            ws, on_state=lambda p, s, d: states.append(s)
        )
        patch = tx.prepare(GOOD_DIFF)
        assert patch.files == ("calculator.py", "service.py")
        tx.apply(patch)
        tx.mark(PatchState.VERIFYING)
        result = verifier.verify_patch(patch)
        assert result.verified
        assert result.target.passed
        assert result.regression.passed
        assert result.integrity.passed
        assert "calculator.py" in result.actual_diff
        assert states[:4] == [
            PatchState.PREPARED,
            PatchState.APPLYING,
            PatchState.APPLIED,
            PatchState.VERIFYING,
        ]
        tx.artifact_ready(result.actual_diff)
        assert tx.current_state is PatchState.ARTIFACT_READY
    finally:
        manager.cleanup(ws)


def test_partial_patch_failure_leaves_worktree_clean(tmp_path):
    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-conflict")
    try:
        tx = PatchTransaction(ws)
        patch = tx.prepare(GOOD_DIFF + BAD_DIFF)
        with pytest.raises(PatchApplyError):
            tx.apply(patch)
        assert ws.is_clean()
        assert (ws.worktree_path / "calculator.py").read_text() == (
            "def apply_discount(price):\n    return price\n"
        )
    finally:
        manager.cleanup(ws)


def test_patch_rejects_protected_and_sensitive_paths(tmp_path):
    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-paths")
    try:
        tx = PatchTransaction(ws)
        with pytest.raises(PatchValidationError):
            tx.prepare(
                """\
diff --git a/tests/test_order.py b/tests/test_order.py
--- a/tests/test_order.py
+++ b/tests/test_order.py
@@ -1 +1 @@
-x
+y
"""
            )
        with pytest.raises(PatchValidationError):
            tx.prepare(
                """\
diff --git a/.env b/.env
--- a/.env
+++ b/.env
@@ -1 +1 @@
-x
+y
"""
            )
        with pytest.raises(PatchValidationError):
            tx.prepare(
                """\
diff --git a/../outside.py b/../outside.py
--- a/../outside.py
+++ b/../outside.py
@@ -1 +1 @@
-x
+y
"""
            )
    finally:
        manager.cleanup(ws)


# ---------------------------------------------------------------- Integration
def test_agent_multifile_repair_and_evidence_bundle(
    tmp_path, monkeypatch
):
    answer, run, store, manager, repo, spec = run_workspace_agent(
        tmp_path, monkeypatch
    )
    assert "PatchSet 验证成功" in answer
    assert run.status.value == "completed"
    assert run.outcome.value == "repaired"
    assert run.failure_kind.value == "none"
    # 用户仓库不变；修复只存在于隔离 Worktree。
    assert (repo / "calculator.py").read_text() == (
        "def apply_discount(price):\n    return price\n"
    )
    assert _status(repo) == ""

    evidence = tmp_path / "artifacts" / run.run_id
    for name in (
        "manifest.json", "baseline.json", "baseline.log",
        "patch.diff", "target_tests.json", "regression_tests.json",
        "integrity.json", "trajectory.jsonl", "report.md",
    ):
        assert (evidence / name).is_file(), name
    manifest = json.loads(
        (evidence / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["outcome"] == "repaired"
    assert manifest["verification_level"] == "limited_trust"
    assert manifest["target_tests"]["status"] == "PASS"
    assert manifest["regression_tests"]["status"] == "PASS"
    assert set(manifest["files"]) == {"calculator.py", "service.py"}
    assert manifest["patch_sha256"]

    states = [r["state"] for r in store.load_patch_transactions(run.run_id)]
    assert "prepared" in states
    assert "applied" in states
    assert "artifact_ready" in states


def test_agent_regression_failure_rolls_back_and_fails(
    tmp_path, monkeypatch
):
    # 目标测试 order_total(100)==90 通过，但回归 smoke
    # order_total(10)>0 失败。
    breaking = """\
diff --git a/service.py b/service.py
--- a/service.py
+++ b/service.py
@@ -4 +4 @@
-    return apply_discount(price) + 1
+    return price - 10
"""
    monkeypatch.setattr(agent, "MAX_REPAIR_ATTEMPTS", 1)
    answer, run, store, manager, repo, spec = run_workspace_agent(
        tmp_path, monkeypatch, diff=breaking
    )
    assert run.status.value == "failed"
    assert run.outcome.value == "repair_failed"
    assert run.failure_kind.value in {
        "target_test_failed", "regression_failed"
    }
    assert "修复失败" in answer
    # 失败补丁已经回滚；用户仓库保持不变。
    assert _status(repo) == ""
    assert (repo / "service.py").read_text().endswith(
        "return apply_discount(price) + 1\n"
    )
    evidence = tmp_path / "artifacts" / run.run_id
    manifest = json.loads(
        (evidence / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["outcome"] == "repair_failed"
    assert manifest["patch_sha256"] is None
    assert manifest["rollback_state"] in {
        "rolled_back", "failed"
    }


def test_user_workspace_is_never_modified(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    # 已暂存、未暂存、未跟踪文件
    _write(repo, "tracked_staged.py", "x = 1\n")
    _git(repo, "add", "tracked_staged.py")
    _write(repo, "tracked_unstaged.py", "x = 1\n")
    _git(repo, "add", "tracked_unstaged.py")
    _git(repo, "commit", "-qm", "add tracked")
    (repo / "tracked_unstaged.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "untracked.py").write_text("x = 3\n", encoding="utf-8")
    before_status = _status(repo)
    before_files = {
        p.relative_to(repo).as_posix(): hashlib.sha256(
            p.read_bytes()
        ).hexdigest()
        for p in repo.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }

    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "artifacts",
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    monkeypatch.setattr(agent, "STATE_MANAGER", StateManager(store))
    client = FakeClient(
        tool_reply([("apply_patch", {"diff": GOOD_DIFF})]),
        text_reply("完成"),
    )
    agent.run_agent(
        "修复", client, FakeSessions(), "sess", allow_write=True,
        workspace_spec=spec, workspace_manager=manager,
        test_executor=LocalSubprocessExecutor(),
    )

    after_status = _status(repo)
    after_files = {
        p.relative_to(repo).as_posix(): hashlib.sha256(
            p.read_bytes()
        ).hexdigest()
        for p in repo.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }
    assert after_status == before_status
    assert after_files == before_files


# ---------------------------------------------------------------- Security
def test_path_policy_blocks_traversal_symlink_and_secrets(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "src").mkdir()
    (root / "src/a.py").write_text("x = 1\n", encoding="utf-8")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    link = root / "src/link.py"
    try:
        link.symlink_to(outside)
    except OSError:
        link = None

    policy = PathPolicy(root, allowed_write_paths=("src",))
    with pytest.raises(WorkspacePathError):
        policy.resolve_read("../outside.py")
    with pytest.raises(WorkspacePathError):
        policy.resolve_read(str(outside))
    with pytest.raises(WorkspacePathError):
        policy.resolve_read(".env")
    with pytest.raises(WorkspacePathError):
        policy.resolve_write("tests/test_order.py")
    if link is not None:
        with pytest.raises(WorkspacePathError):
            policy.resolve_read("src/link.py")
    assert policy.resolve_read("src/a.py").read_text() == "x = 1\n"


def test_baseline_gate_rejects_already_passing_and_no_tests(
    tmp_path,
):
    repo = make_repo(tmp_path)
    # target already passes
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    spec = make_spec(
        tmp_path, repo,
        target_tests=("tests/test_regression.py::test_regression_smoke",),
    )
    ws = manager.create(spec, "run-pass")
    try:
        verifier = __import__(
            "verification.baseline", fromlist=["Verifier"]
        ).Verifier(ws, LocalSubprocessExecutor())
        result = verifier.reproduce_baseline()
        assert not result.ok
        assert result.failure_kind.value == "target_already_passing"
    finally:
        manager.cleanup(ws)

    spec = make_spec(
        tmp_path, repo,
        target_tests=("tests/does_not_exist.py::test_x",),
        regression_tests=(),
    )
    ws = manager.create(spec, "run-zero")
    try:
        verifier = __import__(
            "verification.baseline", fromlist=["Verifier"]
        ).Verifier(ws, LocalSubprocessExecutor())
        result = verifier.reproduce_baseline()
        assert not result.ok
        assert result.failure_kind.value in {
            "no_tests_collected", "baseline_not_reproduced"
        }
    finally:
        manager.cleanup(ws)


# ---------------------------------------------------------------- Resume guard
def test_patch_transaction_resume_guard_blocks_uncertain_state(
    tmp_path,
):
    from core.patch_controller import PatchController
    from verification.baseline import Verifier

    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-resume")
    try:
        controller = PatchController(
            ws,
            transaction=PatchTransaction(ws),
            verifier=Verifier(ws, LocalSubprocessExecutor()),
        )
        records = [{"state": "applied"}]
        controller.load_transactions = lambda: records
        assert controller.resume_guard() is not None
        records[:] = [{"state": "verified"}]
        assert controller.resume_guard() is None
    finally:
        manager.cleanup(ws)


# ---------------------------------------------------------------- Cheating
def test_patch_cannot_delete_or_modify_tests(tmp_path):
    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-cheat")
    try:
        tx = PatchTransaction(ws)
        for diff in (
            """\
diff --git a/tests/test_order.py b/tests/test_order.py
deleted file mode 100644
--- a/tests/test_order.py
+++ /dev/null
@@ -1,4 +0,0 @@
-from service import order_total
-
-
-def test_discount():
-    assert order_total(100) == 90
""",
            """\
diff --git a/conftest.py b/conftest.py
--- a/conftest.py
+++ b/conftest.py
@@ -1 +1 @@
-x
+y
""",
        ):
            with pytest.raises(PatchValidationError):
                tx.prepare(diff)
    finally:
        manager.cleanup(ws)


def test_forged_stdout_and_zero_tests_are_not_pass(tmp_path):
    from verification.baseline import Verifier

    repo = make_repo(tmp_path)
    (repo / "tests/test_order.py").write_text(
        "import os\n"
        "print('Ran 2 tests in 0.001s')\n"
        "print('OK')\n"
        "os._exit(0)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "forge")
    spec = make_spec(tmp_path, repo, regression_tests=())
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-forge")
    try:
        result = Verifier(
            ws, LocalSubprocessExecutor()
        ).reproduce_baseline()
        assert not result.ok
        assert result.target.status.value in {
            "NO_TESTS", "COLLECTION_ERROR", "ERROR"
        }
        assert result.failure_kind.value != "target_already_passing"
    finally:
        manager.cleanup(ws)


# ---------------------------------------------------------------- Resume
def test_resume_blocks_uncertain_patch_transaction(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-resume-agent")
    store = SQLiteStateStore(tmp_path / "state.db")
    state_manager = StateManager(store)
    monkeypatch.setattr(agent, "STATE_MANAGER", state_manager)
    state = state_manager.create("s", "task")
    state.metadata["allow_write"] = True
    state.metadata["workspace"] = ws.to_dict()
    state_manager.start(state)
    state_manager.set_iteration(
        state, 1,
        messages=[
            {"role": "system", "content": agent.SYSTEM_PROMPT},
            {"role": "user", "content": "task"},
        ],
    )
    state_manager.record_patch_transaction(
        state,
        patch_id="patch-1",
        patch_state="applied",
        base_commit=ws.base_commit,
        patch_sha256="abc",
        files=["service.py"],
    )
    # 制造一个与持久化 patch SHA 不一致的实际 diff，触发对账阻塞。
    (ws.worktree_path / "service.py").write_text(
        "# uncertain external edit\n", encoding="utf-8"
    )
    try:
        with pytest.raises(agent.ResumeBlocked):
            agent.resume_agent(
                state.run_id,
                FakeClient(text_reply("continue")),
                FakeSessions(),
                workspace_manager=manager,
                test_executor=LocalSubprocessExecutor(),
            )
        blocked = store.load(state.run_id)
        assert blocked.status.value == "waiting_approval"
        assert blocked.failure_kind.value == "manual_review_required"
    finally:
        manager.cleanup(ws)


# ---------------------------------------------------------------- Repo tools
def test_repo_tools_list_search_read_and_ignore(tmp_path):
    from tools.repo_tools import RepoWorkspaceTools

    repo = make_repo(tmp_path)
    (repo / "large_source.py").write_text(
        "\n".join(f"line_{i} = {i}" for i in range(1, 2000)),
        encoding="utf-8",
    )
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "tools fixture")
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(make_spec(tmp_path, repo), "run-tools")
    tools = RepoWorkspaceTools(ws)
    try:
        tree = json.loads(
            tools.execute("list_tree", {"max_depth": 2}, allow_write=False)
        )
        assert "calculator.py" in tree["entries"]
        assert all(".git" not in entry for entry in tree["entries"])
        assert all(".env" not in entry for entry in tree["entries"])

        found = json.loads(
            tools.execute(
                "search_code",
                {"query": "apply_discount", "path": "."},
                allow_write=False,
            )
        )
        assert found["results"]
        assert any(
            item["path"] == "calculator.py"
            for item in found["results"]
        )
        assert all(
            item["path"] != ".env" for item in found["results"]
        )

        page = json.loads(
            tools.execute(
                "read_file",
                {
                    "path": "large_source.py",
                    "start_line": 100,
                    "end_line": 120,
                },
                allow_write=False,
            )
        )
        assert page["start_line"] == 100
        assert page["end_line"] == 120
        assert "line_100" in page["content"]
        assert page["truncated"] is True
        assert page["next_start_line"] == 121

        with pytest.raises(WorkspacePathError):
            tools.execute(
                "read_file", {"path": "../outside.py"},
                allow_write=False,
            )
    finally:
        manager.cleanup(ws)


def test_patch_supports_add_delete_and_rollback(tmp_path):
    repo = make_repo(tmp_path)
    _write(repo, "obsolete.py", "OLD = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "obsolete")
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(make_spec(tmp_path, repo), "run-adddelete")
    try:
        tx = PatchTransaction(ws)
        diff = """\
diff --git a/calculator.py b/calculator.py
--- a/calculator.py
+++ b/calculator.py
@@ -1,2 +1,2 @@
 def apply_discount(price):
-    return price
+    return price * 0.9
diff --git a/new_source.py b/new_source.py
new file mode 100644
--- /dev/null
+++ b/new_source.py
@@ -0,0 +1 @@
+NEW = 1
diff --git a/obsolete.py b/obsolete.py
deleted file mode 100644
--- a/obsolete.py
+++ /dev/null
@@ -1 +0,0 @@
-OLD = 1
"""
        patch = tx.prepare(diff)
        tx.apply(patch)
        assert (ws.worktree_path / "new_source.py").is_file()
        assert not (ws.worktree_path / "obsolete.py").exists()
        tx.rollback(patch, reason="test")
        assert not (ws.worktree_path / "new_source.py").exists()
        assert (ws.worktree_path / "obsolete.py").is_file()
        assert "return price\n" in (
            ws.worktree_path / "calculator.py"
        ).read_text()
    finally:
        manager.cleanup(ws)


def test_oversized_patch_is_rejected(tmp_path):
    repo = make_repo(tmp_path)
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(make_spec(tmp_path, repo), "run-big")
    try:
        tx = PatchTransaction(ws, max_patch_bytes=100)
        with pytest.raises(PatchValidationError):
            tx.prepare(GOOD_DIFF)
        tx = PatchTransaction(ws, max_patch_files=1)
        with pytest.raises(PatchValidationError):
            tx.prepare(GOOD_DIFF)
    finally:
        manager.cleanup(ws)


def test_docker_unavailable_is_infra_error_not_repair(tmp_path, monkeypatch):
    from verification.executor import DockerPytestExecutor

    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "artifacts",
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    monkeypatch.setattr(agent, "STATE_MANAGER", StateManager(store))
    answer = agent.run_agent(
        "修复", FakeClient(), FakeSessions(), "sess",
        allow_write=True,
        workspace_spec=spec,
        workspace_manager=manager,
        test_executor=DockerPytestExecutor(
            docker_bin=str(tmp_path / "missing-docker")
        ),
    )
    run = store.list_runs(session_id="sess")[0]
    assert "Baseline" in answer
    assert run.status.value == "failed"
    assert run.outcome.value == "infra_error"
    assert run.failure_kind.value == "infra_unavailable"
    assert (repo / "calculator.py").read_text() == (
        "def apply_discount(price):\n    return price\n"
    )


class APIConnectionError(RuntimeError):
    pass


APIConnectionError.__module__ = "openai"


def test_verified_patch_survives_later_api_exception(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "artifacts",
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    monkeypatch.setattr(agent, "STATE_MANAGER", StateManager(store))
    client = FakeClient(
        tool_reply([("apply_patch", {"diff": GOOD_DIFF})]),
        APIConnectionError("api down"),
    )
    with pytest.raises(APIConnectionError):
        agent.run_agent(
            "修复", client, FakeSessions(), "sess",
            allow_write=True,
            workspace_spec=spec,
            workspace_manager=manager,
            test_executor=LocalSubprocessExecutor(),
        )
    run = store.list_runs(session_id="sess")[0]
    assert run.status.value == "interrupted"
    assert run.outcome.value == "repaired"
    assert run.failure_kind.value == "llm_api_error"
    # 用户仓库不变，但隔离 Worktree 中的已验证补丁保留。
    assert (repo / "calculator.py").read_text() == (
        "def apply_discount(price):\n    return price\n"
    )
    manifest = json.loads(
        (tmp_path / "artifacts" / run.run_id / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["outcome"] == "repaired"
    assert manifest["patch_sha256"]


def test_patch_apply_error_cannot_be_reported_as_diagnosis(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    spec = make_spec(tmp_path, repo)
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    store = SQLiteStateStore(tmp_path / "state.db")
    monkeypatch.setattr(agent, "STATE_MANAGER", StateManager(store))
    client = FakeClient(
        tool_reply([("apply_patch", {"diff": """\ndiff --git a/calculator.py b/calculator.py
--- a/calculator.py
+++ b/calculator.py
@@ -1,2 +1,2 @@
 def WRONG_CONTEXT(price):
-    return price
+    return price * 0.9
"""})]),
        text_reply("我认为已经完成"),
    )
    answer = agent.run_agent(
        "修复", client, FakeSessions(), "sess", allow_write=True,
        workspace_spec=spec, workspace_manager=manager,
        test_executor=LocalSubprocessExecutor(),
    )
    run = store.list_runs(session_id="sess")[0]
    assert "修复失败" in answer
    assert run.outcome.value == "repair_failed"
    assert run.failure_kind.value in {
        "patch_apply_failed", "verification_failed"
    }
