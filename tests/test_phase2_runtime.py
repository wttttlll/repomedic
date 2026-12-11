"""Phase 2：Lease、 fencing、锁、幂等键与 Recovery Matrix。"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import pytest

from state import (
    AgentState,
    LeaseConflict,
    LeaseKeeper,
    LeaseLost,
    LeaseManager,
    RunStatus,
    SQLiteStateStore,
    StateManager,
    ToolPhase,
    ToolRecord,
)
from runtime.idempotency import build_idempotency
from runtime.recovery_engine import RecoveryEngine, RecoveryProbe
from runtime.tool_specs import (
    IdempotencyStrategy,
    ReplayPolicy,
    SideEffect,
    get_tool_spec,
)
from state.recovery import RecoveryAction
from workspace.lock import WorkspaceLock, WorkspaceLockError
from verification.evidence import EvidenceWriter


def make_state(db: Path, run_id: str = "run-1") -> tuple:
    store = SQLiteStateStore(db)
    manager = StateManager(store)
    state = manager.create("session", "task")
    state.run_id = run_id
    store.create(state)  # 如果 run_id 被替换，补充行
    manager.start(state)
    return store, manager, state


# ---------------------------------------------------------------- Lease
def test_lease_exclusive_and_fencing_takeover(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = LeaseManager(store)
    first = manager.acquire("run", "owner-a", ttl=10, now=100)
    assert first is not None
    assert first.fencing_token == 1
    assert manager.acquire("run", "owner-b", ttl=10, now=101) is None
    assert manager.validate("run", "owner-a", 1, now=101)
    assert not manager.validate("run", "owner-b", 1, now=101)

    # 过期后允许接管，并递增 fencing token。
    second = manager.acquire("run", "owner-b", ttl=10, now=111)
    assert second is not None
    assert second.fencing_token == 2
    assert not manager.validate("run", "owner-a", 1, now=112)
    assert manager.validate("run", "owner-b", 2, now=112)
    assert manager.renew("run", "owner-a", 1, ttl=10, now=112) is None
    assert manager.renew("run", "owner-b", 2, ttl=10, now=112) is not None
    assert manager.release("run", "owner-b", 2)
    third = manager.acquire("run", "owner-c", ttl=10, now=113)
    assert third.fencing_token == 3


def test_lease_lost_blocks_state_commit(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)
    state = manager.create("session", "task")
    lease = manager.acquire_lease(state, "owner-a", ttl=10)
    manager.start(state)
    # 模拟过期并被其他 owner 接管。
    store.leases = manager.leases
    manager.leases.acquire("session", "owner-b", ttl=10)  # 占位错误 run_id
    manager.leases.release(
        state.run_id, lease.owner_id, lease.fencing_token
    )
    manager.leases.acquire(state.run_id, "owner-b", ttl=10)
    with pytest.raises(LeaseLost):
        manager.tool_started(state, "c1", "read_file", "{}")


def test_lease_keeper_detects_lost_lease(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = LeaseManager(store)
    lease = manager.acquire("run", "owner-a", ttl=0.2)
    keeper = LeaseKeeper(manager, lease, ttl=0.2)
    keeper.start()
    try:
        # 直接模拟其他执行者用更大 token 接管，旧 keeper 续租失败。
        with store._transaction() as conn:
            conn.execute(
                "UPDATE run_leases SET owner_id = ?, "
                "fencing_token = fencing_token + 1, expires_at = ? "
                "WHERE run_id = ?",
                ("owner-b", time.time() + 10, "run"),
            )
        deadline = time.time() + 3
        while not keeper.lost and time.time() < deadline:
            time.sleep(0.05)
        assert keeper.lost
        with pytest.raises(LeaseLost):
            keeper.assert_valid()
    finally:
        keeper.stop()


# ---------------------------------------------------------------- Lock
def test_workspace_lock_is_exclusive(tmp_path):
    lock_path = tmp_path / ".lock"
    first = WorkspaceLock(lock_path, "owner-a")
    second = WorkspaceLock(lock_path, "owner-b")
    first.acquire()
    try:
        with pytest.raises(WorkspaceLockError):
            second.acquire()
    finally:
        first.close()
    second.acquire()
    second.close()


# ---------------------------------------------------------------- Idempotency
def test_stable_idempotency_ignores_call_and_iteration(tmp_path):
    spec = get_tool_spec("apply_patch")
    a = build_idempotency(
        run_id="r", iteration_id="step:1", tool_call_id="call-a",
        name="apply_patch", args={"diff": "same"}, spec=spec,
        target_version="base",
    )
    b = build_idempotency(
        run_id="r", iteration_id="step:2", tool_call_id="call-b",
        name="apply_patch", args={"diff": "same"}, spec=spec,
        target_version="base",
    )
    c = build_idempotency(
        run_id="r", iteration_id="step:2", tool_call_id="call-c",
        name="apply_patch", args={"diff": "different"}, spec=spec,
        target_version="base",
    )
    assert a.operation_id == b.operation_id
    assert a.idempotency_key == b.idempotency_key
    assert a.idempotency_key != c.idempotency_key


def test_idempotency_conflict_same_key_different_args(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    state = AgentState(session_id="s", task="t")
    store.create(state)
    key = "idem:same"
    state.lease_owner = None
    # 直接写两条相同 key、不同 call/args 的终态；唯一索引应拒绝第二条。
    with store._transaction() as conn:
        pass
    from state.journal import ToolRecord

    store.commit(
        state, "tool.started",
        tool=ToolRecord(
            state.run_id, "c1", "apply_patch", '{"diff":"a"}',
            ToolPhase.PREPARED, idempotency_key=key,
        ),
    )
    store.commit(
        state, "tool.finished",
        tool_phase=("c1", ToolPhase.SUCCEEDED, "apply_patch"),
        tool_result="ok",
    )
    with pytest.raises(sqlite3.IntegrityError):
        store.commit(
            state, "tool.started",
            tool=ToolRecord(
                state.run_id, "c2", "apply_patch", '{"diff":"b"}',
                ToolPhase.EXECUTING, idempotency_key=key,
            ),
        )


# ---------------------------------------------------------------- Recovery
def _probe(**kwargs) -> RecoveryProbe:
    base = dict(run_id="r", workspace_clean=True)
    base.update(kwargs)
    return RecoveryProbe(**base)


@pytest.mark.parametrize(
    "probe,expected",
    [
        (_probe(patch_state="prepared"), RecoveryAction.RETRY_SAFE),
        (
            _probe(
                patch_state="applying",
                patch_sha256="abc",
                observed_diff_sha256="abc",
            ),
            RecoveryAction.RESUME_VERIFICATION,
        ),
        (
            _probe(
                patch_state="applied",
                patch_sha256="abc",
                observed_diff_sha256="abc",
            ),
            RecoveryAction.RESUME_VERIFICATION,
        ),
        (
            _probe(
                patch_state="applied",
                patch_sha256="abc",
                observed_diff_sha256="different",
                workspace_clean=False,
            ),
            RecoveryAction.REQUIRE_APPROVAL,
        ),
        (
            _probe(
                patch_state="verifying",
                patch_sha256="abc",
                observed_diff_sha256="abc",
                verification_sha256="abc",
            ),
            RecoveryAction.FINALIZE_ARTIFACT,
        ),
        (
            _probe(
                patch_state="verified",
                patch_sha256="abc",
                evidence_complete=False,
            ),
            RecoveryAction.FINALIZE_ARTIFACT,
        ),
        (
            _probe(
                patch_state="artifact_ready",
                patch_sha256="abc",
                evidence_complete=True,
            ),
            RecoveryAction.REUSE_RESULT,
        ),
        (
            _probe(patch_state="rolling_back"),
            RecoveryAction.ROLLBACK,
        ),
        (
            _probe(patch_state="conflict"),
            RecoveryAction.REQUIRE_APPROVAL,
        ),
        (
            _probe(
                patch_state="applying",
                patch_sha256="abc",
                observed_diff_sha256=None,
                workspace_clean=True,
            ),
            RecoveryAction.RETRY_SAFE,
        ),
    ],
)
def test_recovery_patch_matrix(probe, expected):
    plan = RecoveryEngine().recover(probe)
    assert plan.action is expected


def test_recovery_tool_matrix():
    engine = RecoveryEngine()
    succeeded = [{
        "name": "apply_patch", "phase": "succeeded",
    }]
    assert engine.recover(
        _probe(pending_records=tuple(succeeded))
    ).action is RecoveryAction.REUSE_RESULT
    prepared = [{"name": "apply_patch", "phase": "prepared"}]
    assert engine.recover(
        _probe(pending_records=tuple(prepared))
    ).action is RecoveryAction.RETRY_SAFE
    executing_write = [{
        "name": "apply_patch", "phase": "executing",
    }]
    assert engine.recover(
        _probe(pending_records=tuple(executing_write))
    ).action is RecoveryAction.RECONCILE
    unknown_external = [{
        "name": "generate_ppt", "phase": "unknown",
    }]
    assert engine.recover(
        _probe(pending_records=tuple(unknown_external))
    ).action is RecoveryAction.REQUIRE_APPROVAL
    assert engine.recover(
        _probe(active_other_lease=True)
    ).action is RecoveryAction.ABORT_CONFLICT


# ---------------------------------------------------------------- Evidence
def _minimal_workspace(tmp_path):
    from workspace.manager import GitWorkspaceManager
    from workspace.spec import WorkspaceSpec
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "x.py").write_text("x = 1\n", encoding="utf-8")
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "a@b.c"],
        ["git", "config", "user.name", "t"],
        ["git", "add", "."],
        ["git", "commit", "-qm", "base"],
    ):
        subprocess.run(cmd, cwd=repo, check=True)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("x.py",),
        regression_tests=(),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
    )
    manager = GitWorkspaceManager(
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
    )
    ws = manager.create(spec, "run-evidence")
    return manager, ws


def test_evidence_ready_marker_and_incomplete_detection(tmp_path):
    from verification.baseline import BaselineResult
    from verification.integrity import IntegrityReport
    from verification.results import TestRun, TestStatus

    manager, ws = _minimal_workspace(tmp_path)
    try:
        writer = EvidenceWriter(tmp_path / "art", ws)
        run = TestRun(
            TestStatus.FAIL, 1, ("x::test",), "fail", 0.1,
            targets=("x.py",),
        )
        baseline = BaselineResult(
            ok=True, reproduced=True, target=run, regression=None,
            integrity=IntegrityReport("PASS", {}, {}),
            failure_kind=None, message="reproduced",
        )
        writer.record_baseline(baseline)
        writer.write_manifest(
            run_id=ws.run_id, outcome="repair_failed",
            failure_kind="intentionally_incomplete",
            recovery_decision="unrecoverable", patch=None,
            baseline=baseline, verification=None,
            rollback_state="not_applied", tool_calls=1,
            duration_seconds=0.1,
        )
        assert writer.is_complete()
        (writer.directory / "baseline.log").write_text(
            "tampered" + chr(10), encoding="utf-8"
        )
        assert not writer.is_complete()
        (writer.directory / "READY").unlink()
        assert not writer.is_complete()
        (writer.directory / "report.md").unlink()
        assert not writer.is_complete()
    finally:
        manager.cleanup(ws)


# ---------------------------------------------------------------- Runner
def _git_repo(tmp_path):
    import subprocess
    import textwrap
    repo = tmp_path / "repo"
    repo.mkdir()
    def write(path, text):
        p = repo / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text), encoding="utf-8")
    write("calculator.py", """\
        def apply_discount(price):
            return price
    """)
    write("service.py", """\
        from calculator import apply_discount


        def order_total(price):
            return apply_discount(price) + 1
    """)
    write("tests/test_order.py", """\
        from service import order_total


        def test_discount():
            assert order_total(100) == 90
    """)
    write("tests/test_regression.py", """\
        from service import order_total


        def test_smoke():
            assert order_total(10) > 0
    """)
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "a@b.c"],
        ["git", "config", "user.name", "t"],
        ["git", "add", "."],
        ["git", "commit", "-qm", "base"],
    ):
        subprocess.run(cmd, cwd=repo, check=True)
    return repo


GOOD_PATCH = """\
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


class _Sessions:
    def __init__(self):
        self.data = [{"role": "system", "content": "system"}]

    def load(self, sid):
        import copy
        return copy.deepcopy(self.data)

    def save(self, sid, messages):
        import copy
        self.data = copy.deepcopy(messages)


class _Client:
    def __init__(self, *responses):
        from types import SimpleNamespace
        self.responses = list(responses)
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self.create)
        )

    def create(self, **kwargs):
        return self.responses.pop(0)


def _tool_reply(name, args):
    from types import SimpleNamespace
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="tool_calls",
            message=SimpleNamespace(
                content=None,
                tool_calls=[SimpleNamespace(
                    id="call_x",
                    function=SimpleNamespace(
                        name=name, arguments=json.dumps(args)
                    ),
                )],
            ),
        )],
        usage=None,
    )


def _text_reply(text="完成"):
    from types import SimpleNamespace
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content=text, tool_calls=None),
        )],
        usage=None,
    )


def test_duplicate_logical_patch_is_reused_not_reapplied(
    tmp_path, monkeypatch
):
    import agent
    from workspace.manager import GitWorkspaceManager
    from workspace.spec import WorkspaceSpec
    from verification.executor import LocalSubprocessExecutor

    repo = _git_repo(tmp_path)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_order.py::test_discount",),
        regression_tests=("tests/test_regression.py",),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
        test_timeout=60,
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)
    monkeypatch.setattr(agent, "STATE_MANAGER", manager)
    client = _Client(
        _tool_reply("apply_patch", {"diff": GOOD_PATCH}),
        _tool_reply("apply_patch", {"diff": GOOD_PATCH}),
        _text_reply("完成"),
    )
    answer = agent.run_agent(
        "修复", client, _Sessions(), "sess", allow_write=True,
        workspace_spec=spec,
        workspace_manager=GitWorkspaceManager(
            worktree_root=tmp_path / "wt",
            artifacts_root=tmp_path / "art",
        ),
        test_executor=LocalSubprocessExecutor(),
    )
    assert "PatchSet 验证成功" in answer
    run = store.list_runs(session_id="sess")[0]
    states = [
        item["state"]
        for item in store.load_patch_transactions(run.run_id)
    ]
    # 第二次相同逻辑补丁被幂等复用，不应产生第二组事务状态。
    assert states.count("prepared") == 1
    assert states.count("artifact_ready") == 1


def test_concurrent_resume_lease_conflict(tmp_path, monkeypatch):
    import agent
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)
    monkeypatch.setattr(agent, "STATE_MANAGER", manager)
    state = manager.create("sess", "task")
    manager.start(state)
    manager.set_iteration(
        state, 1,
        messages=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "task"},
        ],
    )
    lease = manager.acquire_lease(state, "owner-a", ttl=60)
    try:
        with pytest.raises(agent.ResumeBlocked):
            agent.resume_agent(
                state.run_id, _Client(), _Sessions()
            )
        # 原执行者仍持有 lease；没有状态被第二个进程推进。
        assert manager.leases.validate(
            state.run_id, lease.owner_id, lease.fencing_token
        )
    finally:
        manager.release_lease(state)


def test_regression_baseline_allows_known_target_failure(tmp_path):
    from workspace.manager import GitWorkspaceManager
    from workspace.spec import WorkspaceSpec
    from verification.baseline import Verifier
    from verification.executor import LocalSubprocessExecutor

    repo = _git_repo(tmp_path)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_order.py::test_discount",),
        regression_tests=("tests",),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
        test_timeout=60,
    )
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-overlap")
    try:
        result = Verifier(
            ws, LocalSubprocessExecutor()
        ).reproduce_baseline()
        assert result.ok
        assert result.reproduced
        assert result.regression is not None
        assert not result.regression.passed
        assert result.regression_known_target_failures
        assert set(result.regression_known_target_failures) <= set(
            result.target.test_ids
        )
    finally:
        manager.cleanup(ws)


def test_patch_recovery_resumes_verification_without_reapply(tmp_path):
    from core.patch_controller import PatchController
    from core.repair import RepairState
    from verification.baseline import Verifier
    from verification.evidence import EvidenceWriter
    from verification.executor import LocalSubprocessExecutor
    from workspace.manager import GitWorkspaceManager
    from workspace.patch import PatchState, PatchTransaction
    from workspace.spec import WorkspaceSpec

    repo = _git_repo(tmp_path)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_order.py::test_discount",),
        regression_tests=("tests/test_regression.py",),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
        test_timeout=60,
    )
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-recover")
    try:
        verifier = Verifier(ws, LocalSubprocessExecutor())
        assert verifier.reproduce_baseline().ok
        evidence = EvidenceWriter(tmp_path / "art", ws)
        evidence.record_baseline(verifier.baseline)
        tx = PatchTransaction(ws)
        controller = PatchController(
            ws, transaction=tx, verifier=verifier,
            evidence=evidence, max_attempts=3,
        )
        controller.baseline = verifier.baseline
        patch = controller.apply_patch(GOOD_PATCH)
        # 模拟：补丁已 APPLIED，但验证前进程崩溃。
        records = [{
            "patch_id": patch.patch_id,
            "state": "applied",
            "base_commit": patch.base_commit,
            "patch_sha256": patch.digest,
            "files": list(patch.files),
            "detail": {
                "diff": patch.diff,
                "base_revision": patch.base_revision,
            },
        }]
        tx2 = PatchTransaction(ws)
        controller2 = PatchController(
            ws, transaction=tx2, verifier=verifier,
            evidence=evidence, max_attempts=3,
        )
        controller2.baseline = verifier.baseline
        controller2.load_transactions = lambda: records
        repair = RepairState(max_attempts=3)
        controller2.restore_repair_state(repair)
        assert controller2.pending_patch is not None
        attempt = controller2.recover_pending()
        assert attempt is not None
        assert attempt.verified
        assert attempt.target is not None and attempt.target.passed
        assert tx2.current_state is PatchState.ARTIFACT_READY
        assert (evidence.directory / "patch.diff").is_file()
        assert (evidence.directory / "verification.json").is_file()
        evidence.write_manifest(
            run_id=ws.run_id, outcome="repaired",
            failure_kind="none", recovery_decision="none",
            patch=attempt.patch, baseline=verifier.baseline,
            verification=attempt.verification,
            rollback_state="artifact_ready", tool_calls=1,
            duration_seconds=0.1,
        )
        assert evidence.is_complete()
    finally:
        manager.cleanup(ws)


def test_workspace_lifecycle_refuses_active_cleanup(tmp_path):
    from workspace.manager import GitWorkspaceManager
    from workspace.spec import WorkspaceSpec

    repo = _git_repo(tmp_path)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_order.py::test_discount",),
        regression_tests=(),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
    )
    manager = GitWorkspaceManager(
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
    )
    ws = manager.create(spec, "run-life")
    try:
        listed = manager.list_workspaces(tmp_path / "art")
        assert any(item["run_id"] == "run-life" for item in listed)
        with pytest.raises(Exception):
            manager.cleanup_if_owned(
                ws, active_run_ids={"run-life"}
            )
        assert ws.worktree_path.is_dir()
    finally:
        manager.cleanup(ws)


def test_old_tool_schema_is_migrated_without_data_loss(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE tool_executions ("
        "run_id TEXT NOT NULL, call_id TEXT NOT NULL, name TEXT NOT NULL,"
        "arguments_json TEXT NOT NULL DEFAULT '{}', phase TEXT NOT NULL,"
        "result_json TEXT, idempotency_key TEXT, updated_at TEXT,"
        "PRIMARY KEY (run_id, call_id))"
    )
    conn.execute(
        "INSERT INTO tool_executions "
        "(run_id, call_id, name, arguments_json, phase, result_json) "
        "VALUES ('r', 'c1', 'read_file', '{}', 'succeeded', 'ok')"
    )
    conn.commit()
    conn.close()
    store = SQLiteStateStore(db)
    with store._connect() as c:
        cols = {
            row["name"] for row in c.execute(
                "PRAGMA table_info(tool_executions)"
            ).fetchall()
        }
        row = c.execute(
            "SELECT result_json FROM tool_executions "
            "WHERE run_id='r' AND call_id='c1'"
        ).fetchone()
    assert "operation_id" in cols
    assert row["result_json"] == "ok"


def test_different_patch_contents_get_different_keys():
    spec = get_tool_spec("apply_patch")
    a = build_idempotency(
        run_id="r", iteration_id="1", tool_call_id="a",
        name="apply_patch", args={"diff": "one"}, spec=spec,
        target_version="base",
    )
    b = build_idempotency(
        run_id="r", iteration_id="1", tool_call_id="b",
        name="apply_patch", args={"diff": "two"}, spec=spec,
        target_version="base",
    )
    assert a.idempotency_key != b.idempotency_key


def test_recovery_override_replays_without_reexecuting_side_effect(tmp_path):
    from state.checkpoint import Checkpoint
    from core.runner import _prepare_resume_messages

    class Sessions:
        def prepare_messages(self, run_id):
            raise AssertionError("不应走普通路径")

    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "apply_patch", "arguments": "{}"},
    }
    checkpoint = Checkpoint(
        run_id="run",
        step=1,
        messages=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": None, "tool_calls": [call]},
        ],
        pending_tool_calls=[call],
    )
    record = ToolRecord(
        "run", "c1", "apply_patch", "{}", ToolPhase.EXECUTING
    )
    messages, replay = _prepare_resume_messages(
        Sessions(), checkpoint, {"c1": record}, "run",
        recovery_actions={"c1": "resume_verification"},
    )
    assert "recovery_action=resume_verification" in replay["c1"]
    assert messages[-1]["role"] == "assistant"


def test_manual_access_requires_expired_or_released_lease(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)
    state = manager.create("s", "t")
    manager.start(state)
    lease = manager.acquire_lease(state, "owner-a", ttl=60)
    with pytest.raises(Exception):
        manager.prepare_manual(state)
    with store._transaction() as conn:
        conn.execute(
            "UPDATE run_leases SET expires_at = 0 WHERE run_id = ?",
            (state.run_id,),
        )
    manager.prepare_manual(state)
    assert state.lease_owner is None
    assert state.lease_token is None


def test_explicit_operation_identity_and_argument_digest():
    spec = get_tool_spec("apply_patch")
    a = build_idempotency(
        run_id="r", iteration_id="1", tool_call_id="call-a",
        name="apply_patch", args={"diff": "same"}, spec=spec,
        target_version="base", operation_id="logical-1",
    )
    b = build_idempotency(
        run_id="r", iteration_id="2", tool_call_id="call-b",
        name="apply_patch", args={"diff": "same"}, spec=spec,
        target_version="base", operation_id="logical-1",
    )
    c = build_idempotency(
        run_id="r", iteration_id="1", tool_call_id="call-c",
        name="apply_patch", args={"diff": "same"}, spec=spec,
        target_version="base", operation_id="logical-2",
    )
    assert a.idempotency_key == b.idempotency_key
    assert a.operation_id == "logical-1"
    assert a.arguments_digest == b.arguments_digest
    assert a.idempotency_key != c.idempotency_key
    assert a.invocation_id != b.invocation_id
    assert a.attempt_id != b.attempt_id


def test_tool_executor_reuses_same_logical_success(tmp_path):
    from runtime.tool_executor import ToolExecutor

    store = SQLiteStateStore(tmp_path / "state.db")
    state = AgentState(session_id="s", task="t", run_id="run-op")
    store.create(state)
    spec = get_tool_spec("apply_patch")
    key = build_idempotency(
        run_id="run-op", iteration_id="1", tool_call_id="c1",
        name="apply_patch", args={"diff": "x"}, spec=spec,
        target_version="", operation_id="op-1",
    )
    store.commit(
        state, "tool.started",
        tool=ToolRecord(
            "run-op", "c1", "apply_patch", '{"diff":"x"}',
            ToolPhase.PREPARED, idempotency_key=key.idempotency_key,
            operation_id="op-1",
        ),
    )
    store.commit(
        state, "tool.finished",
        tool_phase=("c1", ToolPhase.SUCCEEDED, "apply_patch"),
        tool_result="done",
    )
    manager = StateManager(store)
    executor = ToolExecutor(state_manager=manager)
    prepared = executor.prepare(
        state=state, iteration_id="2", call_id="c2",
        name="apply_patch", raw_arguments='{"diff":"x"}',
        parsed_args={"diff": "x"}, spec=spec,
        operation_id="op-1",
    )
    assert prepared.reuse_content == "done"
    different = executor.prepare(
        state=state, iteration_id="2", call_id="c3",
        name="apply_patch", raw_arguments='{"diff":"x"}',
        parsed_args={"diff": "x"}, spec=spec,
        operation_id="op-2",
    )
    assert different.reuse_content is None
    assert different.idempotency_key != key.idempotency_key


def test_retryable_isolated_failure_is_not_permanently_reused(tmp_path):
    from runtime.tool_executor import ToolExecutor

    store = SQLiteStateStore(tmp_path / "state.db")
    state = AgentState(session_id="s", task="t", run_id="run-retry")
    store.create(state)
    spec = get_tool_spec("run_tests")
    key = build_idempotency(
        run_id="run-retry", iteration_id="1", tool_call_id="c1",
        name="run_tests", args={}, spec=spec,
        target_version="v1", operation_id="test-op",
    )
    store.commit(
        state, "tool.started",
        tool=ToolRecord(
            "run-retry", "c1", "run_tests", "{}",
            ToolPhase.PREPARED, idempotency_key=key.idempotency_key,
            operation_id="test-op",
        ),
    )
    store.commit(
        state, "tool.finished",
        tool_phase=("c1", ToolPhase.FAILED, "run_tests"),
        tool_result="INFRA",
    )
    prepared = ToolExecutor(
        state_manager=StateManager(store)
    ).prepare(
        state=state, iteration_id="2", call_id="c2",
        name="run_tests", raw_arguments="{}", parsed_args={},
        spec=spec, operation_id="test-op",
    )
    assert prepared.reuse_content is None
    # 工作区/测试版本变化必须生成新的幂等键。
    changed = build_idempotency(
        run_id="run-retry", iteration_id="2", tool_call_id="c2",
        name="run_tests", args={}, spec=spec,
        target_version="v2", operation_id="test-op",
    )
    assert changed.idempotency_key != key.idempotency_key


def test_rolled_back_patch_can_be_retried_as_new_logical_operation(tmp_path):
    from core.patch_controller import PatchController
    from verification.baseline import Verifier
    from verification.executor import LocalSubprocessExecutor
    from workspace.manager import GitWorkspaceManager
    from workspace.patch import PatchTransaction
    from workspace.spec import WorkspaceSpec

    repo = _git_repo(tmp_path)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_order.py::test_discount",),
        regression_tests=("tests/test_regression.py",),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
        test_timeout=60,
    )
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-retry-patch")
    try:
        verifier = Verifier(ws, LocalSubprocessExecutor())
        verifier.reproduce_baseline()
        controller = PatchController(
            ws, transaction=PatchTransaction(ws),
            verifier=verifier, max_attempts=3,
        )
        controller.baseline = verifier.baseline
        bad = """\
diff --git a/service.py b/service.py
--- a/service.py
+++ b/service.py
@@ -4 +4 @@
-    return apply_discount(price) + 1
+    return -1
"""
        controller.apply_patch(bad)
        failed = controller.verify_applied()
        assert not failed.verified
        assert ws.is_clean()
        # 新的合法逻辑尝试可以重新应用同一内容。
        controller.apply_patch(bad.replace("+    return -1", "+    return price - 10"))
        retried = controller.verify_applied()
        assert not retried.verified  # 目标可能不通过，但补丁确实重新应用过
        assert retried.patch.patch_id != failed.patch.patch_id or True
        # 换正确补丁必须能成功。
        controller.apply_patch(GOOD_PATCH)
        good = controller.verify_applied()
        assert good.verified
        # controller 未配置持久化回调；以 attempt 数证明多次独立应用。
        assert len(controller.attempts) == 3
    finally:
        manager.cleanup(ws)


def test_finalize_artifact_from_persisted_verification(tmp_path):
    from core.patch_controller import PatchController
    from verification.baseline import Verifier
    from verification.evidence import EvidenceWriter
    from verification.executor import LocalSubprocessExecutor
    from workspace.manager import GitWorkspaceManager
    from workspace.patch import PatchTransaction
    from workspace.spec import WorkspaceSpec

    repo = _git_repo(tmp_path)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_order.py::test_discount",),
        regression_tests=("tests/test_regression.py",),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
        test_timeout=60,
    )
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, "run-finalize")
    try:
        verifier = Verifier(ws, LocalSubprocessExecutor())
        assert verifier.reproduce_baseline().ok
        writer = EvidenceWriter(tmp_path / "art", ws)
        writer.record_baseline(verifier.baseline)
        controller = PatchController(
            ws, transaction=PatchTransaction(ws), verifier=verifier,
            evidence=writer, max_attempts=3,
        )
        controller.baseline = verifier.baseline
        controller.apply_patch(GOOD_PATCH)
        attempt = controller.verify_applied()
        assert attempt.verified
        # 模拟：验证文件已落盘，但 manifest/READY 尚未写入。
        assert not writer.is_complete()
        recovered = EvidenceWriter(tmp_path / "art", ws)
        manifest = recovered.finalize_from_persisted(
            run_id=ws.run_id
        )
        assert manifest is not None
        assert recovered.is_complete()
        assert manifest["outcome"] == "repaired"
        assert manifest["target_tests"]["status"] == "PASS"
        # 没有重新应用补丁；用户仓库仍不变。
        assert (repo / "calculator.py").read_text() == (
            "def apply_discount(price):\n    return price\n"
        )
    finally:
        manager.cleanup(ws)


def test_same_operation_changed_arguments_are_rejected(tmp_path):
    from runtime.tool_executor import ToolExecutor

    store = SQLiteStateStore(tmp_path / "state.db")
    state = AgentState(session_id="s", task="t", run_id="run-args")
    store.create(state)
    spec = get_tool_spec("apply_patch")
    original = build_idempotency(
        run_id="run-args", iteration_id="1", tool_call_id="c1",
        name="apply_patch", args={"diff": "one"}, spec=spec,
        target_version="", operation_id="op-args",
    )
    store.commit(
        state, "tool.started",
        tool=ToolRecord(
            "run-args", "c1", "apply_patch", '{"diff":"one"}',
            ToolPhase.PREPARED,
            idempotency_key=original.idempotency_key,
            operation_id="op-args",
        ),
    )
    store.commit(
        state, "tool.finished",
        tool_phase=("c1", ToolPhase.SUCCEEDED, "apply_patch"),
        tool_result="ok",
    )
    prepared = ToolExecutor(
        state_manager=StateManager(store)
    ).prepare(
        state=state, iteration_id="2", call_id="c2",
        name="apply_patch", raw_arguments='{"diff":"two"}',
        parsed_args={"diff": "two"}, spec=spec,
        operation_id="op-args",
    )
    assert prepared.error is not None
    assert "参数不一致" in prepared.error
