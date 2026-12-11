"""Deterministic subprocess worker for Phase 2 crash/lease tests."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from state import (  # noqa: E402
    AgentState,
    LeaseConflict,
    SQLiteStateStore,
    StateManager,
)


def load_or_create(store, manager, run_id):
    state = manager.load(run_id)
    if state is None:
        state = AgentState(
            session_id="fault-session", task="fault-task", run_id=run_id
        )
        store.create(state)
        manager.start(state)
    return state


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--ttl", type=float, default=1.0)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--marker")
    parser.add_argument("--effect")
    parser.add_argument("--repo")
    parser.add_argument("--worktree")
    parser.add_argument("--base-commit")
    parser.add_argument("--patch-file")
    parser.add_argument("--target-test", action="append", default=[])
    parser.add_argument("--regression-test", action="append", default=[])
    args = parser.parse_args()

    store = SQLiteStateStore(args.db)
    manager = StateManager(store)
    state = load_or_create(store, manager, args.run_id)

    if args.mode == "hold_lease":
        lease = manager.acquire_lease(state, args.owner, ttl=args.ttl)
        Path(args.marker).write_text(
            json.dumps({
                "owner": args.owner, "token": lease.fencing_token
            }),
            encoding="utf-8",
        )
        time.sleep(60)
        return 0

    if args.mode == "try_acquire":
        try:
            lease = manager.acquire_lease(
                state, args.owner, ttl=args.ttl
            )
            print(json.dumps({
                "acquired": True, "token": lease.fencing_token
            }))
            manager.release_lease(state)
            return 0
        except LeaseConflict as exc:
            print(json.dumps({"acquired": False, "error": str(exc)}))
            return 2

    if args.mode == "hold_workspace_lock":
        from workspace.lock import WorkspaceLock
        lock = WorkspaceLock.for_workspace(
            Path(args.worktree), args.run_id, args.owner
        )
        lock.acquire()
        Path(args.marker).write_text(
            json.dumps({"owner": args.owner}), encoding="utf-8"
        )
        time.sleep(60)
        return 0

    if args.mode == "journal_terminal_then_crash":
        lease = manager.acquire_lease(state, args.owner, ttl=args.ttl)
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "task"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file",
                                 "arguments": "{}"},
                }],
            },
        ]
        manager.save_checkpoint(
            state, messages=messages,
            pending_tool_calls=[], next_tool_index=0,
        )
        manager.tool_started(
            state, "c1", "read_file", "{}",
            idempotency_key="idem-terminal",
            operation_id="op-terminal",
        )
        manager.tool_finished(
            state, "c1", "executed", "PERSISTED_RESULT"
        )
        Path(args.marker).write_text(
            json.dumps({"owner": args.owner}), encoding="utf-8"
        )
        os._exit(99)

    if args.mode == "apply_patch_then_crash":
        from workspace.lock import WorkspaceLock
        from workspace.manager import Workspace
        from workspace.paths import PathPolicy
        from workspace.patch import PatchTransaction
        from workspace.spec import WorkspaceSpec
        import json as _json
        import threading

        lease = manager.acquire_lease(state, args.owner, ttl=args.ttl)
        spec = WorkspaceSpec(
            repo_path=Path(args.repo),
            target_tests=tuple(args.target_test),
            regression_tests=tuple(args.regression_test),
            worktree_root=Path(args.worktree).parent,
        )
        root = Path(args.worktree)
        ws = Workspace(
            run_id=args.run_id,
            repo_path=Path(args.repo),
            base_revision="HEAD",
            base_commit=args.base_commit,
            worktree_path=root,
            spec=spec,
            policy=PathPolicy(root),
            dirty_user_tree=False,
            user_status_before="",
        )
        lock = WorkspaceLock.for_workspace(
            root, args.run_id, args.owner
        )
        lock.acquire()
        ws.execution_lock = lock
        diff = Path(args.patch_file).read_text(encoding="utf-8")

        def persist(patch, pstate, detail):
            detail = dict(detail or {})
            detail["diff"] = patch.diff
            detail["base_revision"] = patch.base_revision
            manager.record_patch_transaction(
                state,
                patch_id=patch.patch_id,
                patch_state=pstate.value,
                base_commit=patch.base_commit,
                patch_sha256=patch.digest,
                files=list(patch.files),
                detail=detail,
            )

        tx = PatchTransaction(ws, on_state=persist)
        patch = tx.prepare(diff)
        tx.apply(patch)
        Path(args.marker).write_text(
            _json.dumps({"patch_id": patch.patch_id}),
            encoding="utf-8",
        )
        os._exit(99)

    if args.mode == "crash_after_side_effect":
        lease = manager.acquire_lease(state, args.owner, ttl=args.ttl)
        manager.tool_started(
            state, "c1", "apply_patch", "{}",
            idempotency_key="idem-fault",
            operation_id="op-fault",
        )
        manager.tool_executing(state, "c1")
        with Path(args.effect).open("a", encoding="utf-8") as handle:
            handle.write("side_effect\n")
            handle.flush()
            os.fsync(handle.fileno())
        Path(args.marker).write_text(
            json.dumps({
                "owner": args.owner, "token": lease.fencing_token
            }),
            encoding="utf-8",
        )
        # 真实进程强制退出：Journal EXECUTING 已提交，结果未知。
        os._exit(99)

    raise SystemExit(f"unknown mode: {args.mode}")


if __name__ == "__main__":
    raise SystemExit(main())
