"""运行状态的生命周期管理。

Runner 只通过本类更新状态；底层持久化、Checkpoint 与工具日志都由
SQLiteStateStore / CheckpointManager 完成。
"""
from __future__ import annotations

import time

from .approval import (
    ApprovalError,
    find_pending_call,
    parse_tool_call,
    validate_executed,
    validate_not_executed,
)
from .checkpoint import RESUMABLE_STATUSES, CheckpointManager
from .journal import ToolPhase, ToolRecord
from .lease import LeaseManager, RunLease
from .models import (
    AgentState,
    FailureKind,
    LeaseConflict,
    LeaseLost,
    RecoveryDecision,
    RunOutcome,
    RunStatus,
)


def _default_failure_kind(outcome: RunOutcome) -> FailureKind:
    return {
        RunOutcome.REPAIRED: FailureKind.NONE,
        RunOutcome.DIAGNOSED: FailureKind.NONE,
        RunOutcome.REPAIR_FAILED: FailureKind.VERIFICATION_FAILED,
        RunOutcome.BASELINE_FAILED: FailureKind.BASELINE_NOT_REPRODUCED,
        RunOutcome.INFRA_ERROR: FailureKind.INFRA_UNAVAILABLE,
        RunOutcome.LLM_ERROR: FailureKind.LLM_API_ERROR,
        RunOutcome.MAX_ITERATIONS: FailureKind.MAX_STEPS_EXHAUSTED,
        RunOutcome.INTERRUPTED: FailureKind.USER_INTERRUPTED,
        RunOutcome.WAITING_APPROVAL: FailureKind.MANUAL_REVIEW_REQUIRED,
        RunOutcome.STATE_CONFLICT: FailureKind.STATE_CONFLICT,
        RunOutcome.ABANDONED: FailureKind.MANUAL_REVIEW_REQUIRED,
        RunOutcome.ERROR: FailureKind.UNKNOWN_ERROR,
    }.get(outcome, FailureKind.NONE)


def _default_recovery_decision(
    outcome: RunOutcome,
    status: RunStatus,
) -> RecoveryDecision:
    if outcome.is_success and status is RunStatus.COMPLETED:
        return RecoveryDecision.NONE
    if outcome is RunOutcome.WAITING_APPROVAL:
        return RecoveryDecision.MANUAL_APPROVAL
    if outcome in {RunOutcome.STATE_CONFLICT}:
        return RecoveryDecision.UNRECOVERABLE
    if status is RunStatus.INTERRUPTED:
        return RecoveryDecision.AUTO_RESUME
    return RecoveryDecision.UNRECOVERABLE

MANUAL_REVIEW_STATUSES = frozenset({
    RunStatus.WAITING_APPROVAL,
    RunStatus.INTERRUPTED,
})


class StateManager:
    def __init__(self, store, checkpoints: CheckpointManager | None = None):
        self.store = store
        self.checkpoints = checkpoints or CheckpointManager(store)
        self.leases = LeaseManager(store)

    # ------------------------------------------------------------ 执行权
    def acquire_lease(
        self,
        state: AgentState,
        owner_id: str,
        *,
        ttl: float = 300.0,
    ) -> RunLease:
        lease = self.leases.acquire(
            state.run_id, owner_id, ttl=ttl
        )
        if lease is None:
            raise LeaseConflict(
                f"Run {state.run_id} 已被其他执行者持有且租约未过期"
            )
        previous = (state.lease_owner, state.lease_token)
        state.lease_owner = lease.owner_id
        state.lease_token = lease.fencing_token
        try:
            self.store.commit(
                state,
                "run.lease_acquired",
                {
                    "owner_id": lease.owner_id,
                    "fencing_token": lease.fencing_token,
                    "expires_at": lease.expires_at,
                    "previous_owner": previous[0],
                    "previous_token": previous[1],
                },
            )
        except Exception:
            # 状态提交失败时不要留下“可用执行权”的假象。
            state.lease_owner, state.lease_token = previous
            self.leases.release(
                state.run_id, lease.owner_id, lease.fencing_token
            )
            raise
        return lease

    def renew_lease(
        self,
        state: AgentState,
        *,
        ttl: float = 300.0,
    ) -> RunLease:
        if state.lease_owner is None or state.lease_token is None:
            raise LeaseLost("Run 没有执行权")
        lease = self.leases.renew(
            state.run_id,
            state.lease_owner,
            state.lease_token,
            ttl=ttl,
        )
        if lease is None:
            raise LeaseLost(f"Run {state.run_id} 租约续期失败")
        return lease

    def validate_lease(self, state: AgentState) -> bool:
        if state.lease_owner is None or state.lease_token is None:
            return False
        return self.leases.validate(
            state.run_id,
            state.lease_owner,
            state.lease_token,
        )

    def release_lease(
        self,
        state: AgentState,
        *,
        clear_state: bool = False,
    ) -> None:
        if state.lease_owner is None or state.lease_token is None:
            return
        owner = state.lease_owner
        token = state.lease_token
        try:
            if clear_state and self.leases.validate(
                state.run_id, owner, token
            ):
                state.lease_owner = None
                state.lease_token = None
                self.store.commit(
                    state, "run.lease_released",
                    {"run_id": state.run_id},
                )
        finally:
            self.leases.release(state.run_id, owner, token)

    def create(self, session_id: str, task: str) -> AgentState:
        state = AgentState(session_id=session_id,task=task)
        self.store.create(state)
        return state

    def load(self, run_id: str) -> AgentState | None:
        return self.store.load(run_id)

    # ------------------------------------------------------------ 生命周期
    def start(self, state: AgentState) -> None:
        if state.status != RunStatus.PENDING:
            raise ValueError("Run is not pending")

        state.status = RunStatus.RUNNING
        state.outcome = RunOutcome.NONE
        state.failure_kind = FailureKind.NONE
        state.recovery_decision = RecoveryDecision.NONE
        self.store.commit(state, "run.started")

    def resume(self, state: AgentState) -> None:
        """把可恢复状态切回 RUNNING；不创建新的 run_id。"""
        if state.status not in RESUMABLE_STATUSES:
            raise ValueError(f"Run status {state.status.value} is not resumable")

        previous_outcome = state.outcome.value
        previous_failure = state.failure_kind.value
        state.status = RunStatus.RUNNING
        state.outcome = RunOutcome.NONE
        state.failure_kind = FailureKind.NONE
        state.recovery_decision = RecoveryDecision.AUTO_RESUME
        state.error = None
        state.current_tool_call_id = None
        state.current_tool_name = None
        self.store.commit(
            state,
            "run.resumed",
            {
                "previous_outcome": previous_outcome,
                "previous_failure_kind": previous_failure,
            },
        )

    def wait_for_approval(self, state: AgentState, reason: str) -> None:
        """暂停自动恢复，等待人工确认副作用状态。"""
        state.status = RunStatus.WAITING_APPROVAL
        state.outcome = RunOutcome.WAITING_APPROVAL
        state.failure_kind = FailureKind.MANUAL_REVIEW_REQUIRED
        state.recovery_decision = RecoveryDecision.MANUAL_APPROVAL
        state.error = str(reason)
        self.store.commit(
            state,
            "run.waiting_approval",
            {
                "reason": str(reason),
                "outcome": state.outcome.value,
                "failure_kind": state.failure_kind.value,
                "recovery_decision": state.recovery_decision.value,
            },
        )

    def prepare_manual(self, state: AgentState) -> None:
        """人工审批前清理已过期执行权；活跃其他执行者仍拒绝。

        人工操作不绕过 fencing：只有租约已过期/无租约时才允许清除状态中的
        旧 owner/token，后续 commit 将重新成为无执行权的终态/审批写入。
        """
        if state.lease_owner is None or state.lease_token is None:
            return
        current = self.leases.current(state.run_id)
        if current is not None and current.expires_at > time.time():
            raise ApprovalError(
                "Run 仍被活跃执行者持有；请先等待租约过期或显式停止执行者"
            )
        state.lease_owner = None
        state.lease_token = None

    def _manual_target(self, state: AgentState, call_id: str):
        if state.status not in MANUAL_REVIEW_STATUSES:
            raise ApprovalError("只有 WAITING_APPROVAL/INTERRUPTED Run可以人工处理")

        try:
            checkpoint = self.checkpoints.latest(state.run_id)
        except (ValueError, KeyError, TypeError) as exc:
            raise ApprovalError(f"Checkpoint 数据损坏：{exc}") from exc
        if checkpoint is None:
            raise ApprovalError("没有可用的 Checkpoint")

        call = find_pending_call(checkpoint, call_id)
        try:
            record = self.store.get_tool(
                state.run_id, call_id
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise ApprovalError(f"Tool Journal 数据损坏：{exc}") from exc
        return call, record

    def _clear_current_tool(self, state: AgentState) -> None:
        state.current_tool_call_id = None
        state.current_tool_name = None

    def confirm_tool_executed(
        self,
        state: AgentState,
        call_id: str,
        result: str,
        *,
        root,
        verified: bool = False,
        success: bool = True,
    ) -> None:
        """人工确认工具已执行，并补记最终结果。"""
        call, record = self._manual_target(state, call_id)
        if (
            record is None
            or record.phase not in {
                ToolPhase.EXECUTING,
                ToolPhase.UNKNOWN,
            }
        ):
            raise ApprovalError("只有 EXECUTING/UNKNOWN 的工具可以补记执行结果")

        name, args = parse_tool_call(call)
        validate_executed(
            name,
            args,
            root,
            result,
            verified=verified,
            success=success,
        )

        phase = (ToolPhase.SUCCEEDED if success else ToolPhase.FAILED)
        state.status = RunStatus.INTERRUPTED
        state.error = None
        self._clear_current_tool(state)

        self.store.commit(
            state,
            "tool.manual_executed",
            {
                "call_id": call_id,
                "name": name,
                "success": success,
            },
            tool_phase=(call_id, phase, name),
            tool_result=result,
            tool_overwrite_result=True,
        )

    def confirm_tool_not_executed(
        self,
        state: AgentState,
        call_id: str,
        *,
        root,
        verified: bool = False,
        expected_content: str | None = None,
    ) -> None:
        """人工确认工具未执行，允许安全重试。"""
        call, record = self._manual_target(state, call_id)
        if (
            record is not None
            and record.phase
            not in {
                ToolPhase.PREPARED,
                ToolPhase.SKIPPED,
                ToolPhase.EXECUTING,
                ToolPhase.UNKNOWN,
                ToolPhase.FAILED,
            }
        ):
            raise ApprovalError("该工具已成功执行，不能按未执行重试")

        name, args = parse_tool_call(call)
        validate_not_executed(
            name,
            args,
            root,
            verified=verified,
            expected_content=expected_content,
        )

        state.status = RunStatus.INTERRUPTED
        state.error = None
        self._clear_current_tool(state)

        self.store.commit(
            state,
            "tool.manual_not_executed",
            {
                "call_id": call_id,
                "name": name,
                "verified": bool(verified),
            },
            tool_phase=(
                call_id,
                ToolPhase.MANUAL_RETRY,
                name,
            ),
            tool_result="人工确认未执行，允许重试",
            tool_overwrite_result=True,
        )

    def abandon(self, state: AgentState, reason: str) -> None:
        """放弃恢复：终止 Run，但不修改工作区或删除审计数据。"""
        if state.status not in MANUAL_REVIEW_STATUSES:
            raise ApprovalError("只有 WAITING_APPROVAL/INTERRUPTED Run可以放弃恢复")

        state.status = RunStatus.FAILED
        state.outcome = RunOutcome.ABANDONED
        state.failure_kind = FailureKind.MANUAL_REVIEW_REQUIRED
        state.recovery_decision = RecoveryDecision.UNRECOVERABLE
        state.error = str(reason)
        state.metadata["abandoned"] = True
        self._clear_current_tool(state)

        self.store.commit(
            state,
            "run.abandoned",
            {
                "reason": str(reason),
                "outcome": state.outcome.value,
                "failure_kind": state.failure_kind.value,
            },
        )
        self._prune_after_terminal(state)

    def prune_checkpoints(
        self,
        *,
        keep_per_run: int = 5,
        run_id: str | None = None,
    ) -> int:
        return self.store.prune_checkpoints(
            keep_per_run=keep_per_run,
            run_id=run_id,
        )

    def _prune_after_terminal(self, state: AgentState) -> None:
        try:
            self.prune_checkpoints(
                keep_per_run=5,
                run_id=state.run_id,
            )
        except Exception as exc:
            print(f"[State] Checkpoint 清理失败：{exc}")

    def set_iteration(
        self,
        state: AgentState,
        step: int,
        *,
        messages: list[dict] | None = None,
        pending_tool_calls: list[dict] | None = None,
        next_tool_index: int = 0,
    ) -> None:
        state.iteration = step
        state.metadata["phase"] = "iteration_started"
        checkpoint = None

        if messages is not None:
            checkpoint = self.checkpoints.build(
                state.run_id,
                messages=messages,
                step=step,
                pending_tool_calls=pending_tool_calls,
                next_tool_index=next_tool_index,
            )
            self.checkpoints.bind(state, checkpoint)

        self.store.commit(
            state,
            "run.iteration",
            {"step": step},
            checkpoint=checkpoint,
        )

    def save_checkpoint(
        self,
        state: AgentState,
        *,
        messages: list[dict],
        step: int | None = None,
        pending_tool_calls: list[dict] | None = None,
        next_tool_index: int = 0,
        event_type: str = "checkpoint.saved",
    ):
        if event_type == "iteration.completed":
            state.metadata["phase"] = "iteration_completed"
        elif event_type == "tools.planned":
            state.metadata["phase"] = "tools_planned"
        elif event_type == "checkpoint.saved":
            state.metadata["phase"] = "checkpoint_saved"

        return self.checkpoints.save(
            state,
            messages=messages,
            step=step,
            pending_tool_calls=pending_tool_calls,
            next_tool_index=next_tool_index,
            event_type=event_type,
        )

    def finish(
        self,
        state: AgentState,
        answer: str,
        success: bool = True,
        *,
        outcome: RunOutcome | None = None,
        failure_kind: FailureKind | None = None,
        recovery_decision: RecoveryDecision | None = None,
        messages: list[dict] | None = None,
    ) -> None:
        """提交运行终态。

        `success` 只作为旧调用方的兼容参数；业务结果以 `outcome` 为准。
        `run.finished.success` 只对 REPAIRED / DIAGNOSED 为 true。
        """
        if outcome is None:
            outcome = (
                RunOutcome.DIAGNOSED
                if success
                else RunOutcome.REPAIR_FAILED
            )
        if failure_kind is None:
            failure_kind = _default_failure_kind(outcome)

        status = RunStatus.COMPLETED if success else RunStatus.FAILED
        if recovery_decision is None:
            recovery_decision = _default_recovery_decision(outcome, status)

        state.result = answer
        state.status = status
        state.outcome = outcome
        state.failure_kind = failure_kind
        state.recovery_decision = recovery_decision
        state.current_tool_call_id = None
        state.current_tool_name = None

        checkpoint = None
        if messages is not None:
            checkpoint = self.checkpoints.build(
                state.run_id,
                messages=messages,
                step=state.iteration,
                pending_tool_calls=[],
                next_tool_index=0,
            )
            self.checkpoints.bind(state, checkpoint)

        event_success = (
            outcome.is_success and status is RunStatus.COMPLETED
        )
        self.store.commit(
            state,
            "run.finished",
            {
                "success": event_success,
                "outcome": outcome.value,
                "failure_kind": failure_kind.value,
                "recovery_decision": recovery_decision.value,
            },
            checkpoint=checkpoint,
        )

        # 简单保留策略：只清理已完成/失败 Run 的旧 Checkpoint。
        self._prune_after_terminal(state)

    def fail(
        self,
        state: AgentState,
        error: str,
        interrupted: bool = False,
        *,
        outcome: RunOutcome | None = None,
        failure_kind: FailureKind | None = None,
        recovery_decision: RecoveryDecision | None = None,
        messages: list[dict] | None = None,
    ) -> None:
        if outcome is None:
            outcome = (
                RunOutcome.INTERRUPTED
                if interrupted
                else RunOutcome.ERROR
            )
        if failure_kind is None:
            failure_kind = _default_failure_kind(outcome)
        if recovery_decision is None:
            recovery_decision = _default_recovery_decision(
                outcome,
                RunStatus.INTERRUPTED if interrupted else RunStatus.FAILED,
            )

        state.error = str(error)
        # AUTO_RESUME 只有在 Run 可恢复时才有意义；LLM API 失败等
        # 可重试异常使用 INTERRUPTED 生命周期，而不是终态 FAILED。
        state.status = (
            RunStatus.INTERRUPTED
            if interrupted
            or recovery_decision is RecoveryDecision.AUTO_RESUME
            else RunStatus.FAILED
        )
        state.outcome = outcome
        state.failure_kind = failure_kind
        state.recovery_decision = recovery_decision
        state.current_tool_call_id = None
        state.current_tool_name = None

        checkpoint = None
        if messages is not None:
            checkpoint = self.checkpoints.build(
                state.run_id,
                messages=messages,
                step=state.iteration,
                pending_tool_calls=state.pending_tool_calls,
                next_tool_index=state.resume_cursor,
            )
            self.checkpoints.bind(state, checkpoint)

        self.store.commit(
            state,
            "run.failed",
            {
                "error": str(error),
                "interrupted": interrupted,
                "outcome": outcome.value,
                "failure_kind": failure_kind.value,
                "recovery_decision": recovery_decision.value,
            },
            checkpoint=checkpoint,
        )

        if not interrupted:
            self._prune_after_terminal(state)

    # ---------------------------------------------------------- Patch 事务
    def record_patch_transaction(
        self,
        state: AgentState,
        *,
        patch_id: str,
        patch_state: str,
        base_commit: str,
        patch_sha256: str,
        files: list[str],
        detail: dict | None = None,
    ) -> None:
        self.store.record_patch_transaction(
            state.run_id,
            patch_id=patch_id,
            state=patch_state,
            base_commit=base_commit,
            patch_sha256=patch_sha256,
            files=files,
            detail=detail,
            lease_owner=state.lease_owner,
            lease_token=state.lease_token,
        )

    def load_patch_transactions(
        self, state: AgentState
    ) -> list[dict]:
        return self.store.load_patch_transactions(state.run_id)

    # ------------------------------------------------------------ 工具日志
    def tool_started(
        self,
        state: AgentState,
        call_id: str,
        name: str,
        arguments: str = "",
        index: int | None = None,
        *,
        idempotency_key: str | None = None,
        operation_id: str | None = None,
    ) -> None:
        """执行前登记。此时工具尚未运行，恢复时可安全重试。"""
        state.current_tool_call_id = call_id
        state.current_tool_name = name
        if index is not None:
            state.resume_cursor = index

        record = ToolRecord(
            run_id=state.run_id,
            call_id=call_id,
            name=name,
            arguments_json=arguments or "{}",
            phase=ToolPhase.PREPARED,
            idempotency_key=idempotency_key,
            operation_id=operation_id,
        )
        self.store.commit(
            state,
            "tool.started",
            {"call_id": call_id, "name": name, "index": index},
            tool=record,
        )

    def find_tool_by_idempotency(
        self,
        state: AgentState,
        idempotency_key: str,
    ) -> ToolRecord | None:
        return self.store.find_tool_by_idempotency(
            state.run_id, idempotency_key
        )

    def tool_executing(self, state: AgentState, call_id: str) -> None:
        """真正进入副作用阶段；进程此后崩溃则结果不确定。"""
        name = state.current_tool_name or ""
        self.store.commit(
            state,
            "tool.executing",
            {"call_id": call_id, "name": name},
            tool_phase=(call_id, ToolPhase.EXECUTING, name),
        )

    def tool_finished(
        self,
        state: AgentState,
        call_id: str,
        outcome,
        result=None,
    ) -> None:
        outcome_name = getattr(outcome, "value", outcome)
        phase = ToolPhase.from_outcome(str(outcome_name))
        name = state.current_tool_name or ""

        state.current_tool_call_id = None
        state.current_tool_name = None

        self.store.commit(
            state,
            "tool.finished",
            {
                "call_id": call_id,
                "name": name,
                "outcome": str(outcome_name),
            },
            tool_phase=(call_id, phase, name),
            tool_result=result,
        )
