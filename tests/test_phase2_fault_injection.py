"""Phase 2：真实子进程崩溃/租约接管故障注入。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from state import LeaseManager, SQLiteStateStore
from runtime.recovery_engine import RecoveryEngine, RecoveryProbe
from state.recovery import RecoveryAction

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).resolve().parent / "fault_injection" / "worker.py"


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _start(*args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(WORKER), *args],
        cwd=str(PROJECT_ROOT),
        env=_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _wait_file(path: Path, timeout: float = 8.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.is_file():
            return
        time.sleep(0.02)
    raise AssertionError(f"marker not created: {path}")


def _run_and_wait(*args: str, timeout: float = 15.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(WORKER), *args],
        cwd=str(PROJECT_ROOT),
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def test_lease_blocks_second_process_and_allows_takeover(tmp_path):
    db = tmp_path / "state.db"
    run_id = "fault-lease"
    marker = tmp_path / "holder.json"
    first = _start(
        "--db", str(db), "--run-id", run_id,
        "--owner", "proc-a", "--ttl", "2",
        "--mode", "hold_lease", "--marker", str(marker),
    )
    try:
        _wait_file(marker)
        second = _run_and_wait(
            "--db", str(db), "--run-id", run_id,
            "--owner", "proc-b", "--ttl", "60",
            "--mode", "try_acquire",
        )
        assert second.returncode == 2
        assert json.loads(second.stdout)["acquired"] is False

        first.kill()
        first.wait(timeout=10)
        # 模拟租约过期（不等待 wall-clock）；新执行者必须获得更大 token。
        store = SQLiteStateStore(db)
        with store._transaction() as conn:
            conn.execute(
                "UPDATE run_leases SET expires_at = 0 "
                "WHERE run_id = ?",
                (run_id,),
            )
        takeover = _run_and_wait(
            "--db", str(db), "--run-id", run_id,
            "--owner", "proc-b", "--ttl", "60",
            "--mode", "try_acquire",
        )
        payload = json.loads(takeover.stdout)
        assert payload["acquired"] is True
        assert payload["token"] >= 2
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=5)


def test_crash_after_side_effect_leaves_journal_uncertain(tmp_path):
    db = tmp_path / "state.db"
    effect = tmp_path / "effects.log"
    marker = tmp_path / "crash.json"
    run_id = "fault-crash"
    proc = _start(
        "--db", str(db), "--run-id", run_id,
        "--owner", "proc-crash", "--ttl", "60",
        "--mode", "crash_after_side_effect",
        "--marker", str(marker), "--effect", str(effect),
    )
    try:
        _wait_file(marker)
        assert proc.wait(timeout=10) == 99
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    store = SQLiteStateStore(db)
    records = store.load_tools(run_id)
    assert len(records) == 1
    assert records[0].phase.value == "executing"
    assert effect.read_text(encoding="utf-8").count("side_effect") == 1
    assert store.get_tool(run_id, "c1").idempotency_key == "idem-fault"

    plan = RecoveryEngine().recover(
        RecoveryProbe(
            run_id=run_id,
            pending_records=(
                {
                    "call_id": "c1",
                    "name": "apply_patch",
                    "phase": "executing",
                },
            ),
        )
    )
    assert plan.action is RecoveryAction.RECONCILE
    # 对账本身不重复产生副作用。
    assert effect.read_text(encoding="utf-8").count("side_effect") == 1
    assert LeaseManager(store).current(run_id) is not None


def _make_patch_repo(tmp_path):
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


PATCH = """\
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


def test_real_patch_apply_crash_then_recover_without_reapply(tmp_path):
    from core.patch_controller import PatchController
    from core.repair import RepairState
    from state import AgentState, StateManager
    from verification.baseline import Verifier
    from verification.evidence import EvidenceWriter
    from verification.executor import LocalSubprocessExecutor
    from workspace.lock import WorkspaceLock
    from workspace.manager import GitWorkspaceManager
    from workspace.patch import PatchTransaction
    from workspace.spec import WorkspaceSpec

    repo = _make_patch_repo(tmp_path)
    run_id = "real-patch-crash"
    store = SQLiteStateStore(tmp_path / "state.db")
    state_manager = StateManager(store)
    state = AgentState(session_id="s", task="t", run_id=run_id)
    store.create(state)
    state_manager.start(state)
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=("tests/test_order.py::test_discount",),
        regression_tests=("tests/test_regression.py",),
        worktree_root=tmp_path / "wt",
        artifacts_root=tmp_path / "art",
        test_timeout=60,
    )
    manager = GitWorkspaceManager(worktree_root=tmp_path / "wt")
    ws = manager.create(spec, run_id)
    try:
        verifier = Verifier(ws, LocalSubprocessExecutor())
        assert verifier.reproduce_baseline().ok
        evidence = EvidenceWriter(tmp_path / "art", ws)
        evidence.record_baseline(verifier.baseline)
        patch_file = tmp_path / "patch.diff"
        patch_file.write_text(PATCH, encoding="utf-8")
        marker = tmp_path / "applied.json"
        worker = _start(
            "--db", str(tmp_path / "state.db"),
            "--run-id", run_id,
            "--owner", "patch-worker",
            "--ttl", "60",
            "--mode", "apply_patch_then_crash",
            "--repo", str(repo),
            "--worktree", str(ws.worktree_path),
            "--base-commit", ws.base_commit,
            "--patch-file", str(patch_file),
            "--marker", str(marker),
            "--target-test", "tests/test_order.py::test_discount",
            "--regression-test", "tests/test_regression.py",
        )
        try:
            _wait_file(marker)
            assert worker.wait(timeout=10) == 99
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5)

        records = store.load_patch_transactions(run_id)
        assert any(item["state"] == "applied" for item in records)
        assert (ws.worktree_path / "service.py").read_text().endswith(
            "return apply_discount(price)\n"
        )
        # 新执行者：过期租约 + OS 锁（旧进程已退出）。
        with store._transaction() as conn:
            conn.execute(
                "UPDATE run_leases SET expires_at = 0 WHERE run_id = ?",
                (run_id,),
            )
        state = state_manager.load(run_id)
        lease = state_manager.acquire_lease(state, "recover-owner", ttl=60)
        lock = WorkspaceLock.for_workspace(
            ws.worktree_path, run_id, "recover-owner"
        )
        lock.acquire()
        ws.execution_lock = lock
        try:
            tx = PatchTransaction(
                ws,
                on_state=lambda patch, pstate, detail: (
                    state_manager.record_patch_transaction(
                        state,
                        patch_id=patch.patch_id,
                        patch_state=pstate.value,
                        base_commit=patch.base_commit,
                        patch_sha256=patch.digest,
                        files=list(patch.files),
                        detail={
                            **detail,
                            "diff": patch.diff,
                            "base_revision": patch.base_revision,
                        },
                    )
                ),
            )
            controller = PatchController(
                ws, transaction=tx, verifier=verifier,
                evidence=evidence, max_attempts=3,
            )
            controller.baseline = verifier.baseline
            controller.load_transactions = (
                lambda: store.load_patch_transactions(run_id)
            )
            repair = RepairState(max_attempts=3)
            controller.restore_repair_state(repair)
            attempt = controller.recover_pending()
            assert attempt is not None
            assert attempt.verified
            assert attempt.target.passed
            assert attempt.regression.passed
            # 只应有一次 apply 记录，恢复没有重复写补丁。
            states = [
                item["state"]
                for item in store.load_patch_transactions(run_id)
            ]
            assert states.count("applying") == 1
            evidence.write_manifest(
                run_id=run_id, outcome="repaired",
                failure_kind="none", recovery_decision="none",
                patch=attempt.patch, baseline=verifier.baseline,
                verification=attempt.verification,
                rollback_state="artifact_ready", tool_calls=1,
                duration_seconds=0.1,
            )
            assert evidence.is_complete()
        finally:
            lock.close()
            state_manager.release_lease(state)
    finally:
        manager.cleanup(ws)


def test_real_journal_committed_before_checkpoint_recovery(tmp_path):
    from state import StateManager

    run_id = "journal-crash"
    marker = tmp_path / "journal.json"
    proc = _start(
        "--db", str(tmp_path / "state.db"),
        "--run-id", run_id,
        "--owner", "journal-worker",
        "--ttl", "60",
        "--mode", "journal_terminal_then_crash",
        "--marker", str(marker),
    )
    try:
        _wait_file(marker)
        assert proc.wait(timeout=10) == 99
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)
    records = store.load_tools(run_id)
    assert len(records) == 1
    assert records[0].phase.value == "succeeded"
    # Checkpoint 尚未包含 tool result；恢复必须从 Journal 重建，不重复执行工具。
    messages = manager.checkpoints.prepare_messages(run_id)
    tool_messages = [
        message for message in messages if message.get("role") == "tool"
    ]
    assert len(tool_messages) == 1
    assert tool_messages[0]["content"] == "PERSISTED_RESULT"


def test_workspace_lock_survives_until_old_process_exit(tmp_path):
    from workspace.lock import WorkspaceLock, WorkspaceLockError

    worktree = tmp_path / "wt" / "run-lock"
    worktree.parent.mkdir(parents=True)
    worktree.mkdir()
    marker = tmp_path / "lock.json"
    worker = _start(
        "--db", str(tmp_path / "state.db"),
        "--run-id", "run-lock",
        "--owner", "lock-owner",
        "--ttl", "60",
        "--mode", "hold_workspace_lock",
        "--worktree", str(worktree),
        "--marker", str(marker),
    )
    try:
        _wait_file(marker)
        contender = WorkspaceLock.for_workspace(
            worktree, "run-lock", "new-owner"
        )
        with pytest.raises(WorkspaceLockError):
            contender.acquire()
        worker.kill()
        worker.wait(timeout=10)
        deadline = time.time() + 5
        while True:
            try:
                contender.acquire()
                break
            except WorkspaceLockError:
                if time.time() >= deadline:
                    raise
                time.sleep(0.05)
        contender.close()
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=5)
