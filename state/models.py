"""Agent 运行状态的数据模型。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from uuid import uuid4


class RunStatus(str, Enum):
    """运行生命周期状态。

    只描述进程/运行是否仍在推进、是否终止或等待人工处理，不表达
    “修复是否成功”。业务结果由 RunOutcome 表达。
    """

    PENDING = "pending"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    RECOVERING = "recovering"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"

    @property
    def is_terminal(self) -> bool:
        return self in {RunStatus.COMPLETED, RunStatus.FAILED}


class RunOutcome(str, Enum):
    """任务业务结果。与生命周期状态分离，避免“运行结束=修复成功”。"""

    NONE = "none"
    REPAIRED = "repaired"
    DIAGNOSED = "diagnosed"
    REPAIR_FAILED = "repair_failed"
    BASELINE_FAILED = "baseline_failed"
    INFRA_ERROR = "infra_error"
    LLM_ERROR = "llm_error"
    MAX_ITERATIONS = "max_iterations"
    INTERRUPTED = "interrupted"
    WAITING_APPROVAL = "waiting_approval"
    STATE_CONFLICT = "state_conflict"
    ABANDONED = "abandoned"
    ERROR = "error"

    @property
    def is_success(self) -> bool:
        return self in {RunOutcome.REPAIRED, RunOutcome.DIAGNOSED}


class FailureKind(str, Enum):
    """失败原因。NONE 表示没有失败。"""

    NONE = "none"
    VERIFICATION_FAILED = "verification_failed"
    INFRA_UNAVAILABLE = "infra_unavailable"
    LLM_API_ERROR = "llm_api_error"
    MAX_STEPS_EXHAUSTED = "max_steps_exhausted"
    USER_INTERRUPTED = "user_interrupted"
    MANUAL_REVIEW_REQUIRED = "manual_review_required"
    STATE_CONFLICT = "state_conflict"
    ROLLBACK_CONFLICT = "rollback_conflict"
    UNKNOWN_ERROR = "unknown_error"
    # Phase 1: workspace / baseline / patch / verification
    WORKSPACE_ERROR = "workspace_error"
    BASELINE_NOT_REPRODUCED = "baseline_not_reproduced"
    TARGET_ALREADY_PASSING = "target_already_passing"
    REGRESSION_BASELINE_ABNORMAL = "regression_baseline_abnormal"
    PATCH_INVALID = "patch_invalid"
    PATCH_CONFLICT = "patch_conflict"
    PATCH_APPLY_FAILED = "patch_apply_failed"
    TARGET_TEST_FAILED = "target_test_failed"
    TARGET_TEST_MISMATCH = "target_test_mismatch"
    REGRESSION_FAILED = "regression_failed"
    HIDDEN_TEST_FAILED = "hidden_test_failed"
    TEST_INTEGRITY_FAILED = "test_integrity_failed"
    NO_TESTS_COLLECTED = "no_tests_collected"
    PATCH_TRANSACTION_UNKNOWN = "patch_transaction_unknown"
    # Phase 2: execution ownership / recovery
    LEASE_CONFLICT = "lease_conflict"
    LEASE_LOST = "lease_lost"
    WORKSPACE_LOCKED = "workspace_locked"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    ARTIFACT_INCOMPLETE = "artifact_incomplete"


class LeaseLost(RuntimeError):
    """当前执行者已不拥有 Run 的执行权，禁止继续推进副作用。"""


class LeaseConflict(RuntimeError):
    """另一个未过期执行者仍拥有 Run 的执行权。"""


class RecoveryDecision(str, Enum):
    """当前 Run 是否允许恢复以及恢复方式。"""

    NONE = "none"
    AUTO_RESUME = "auto_resume"
    RETRY_ITERATION = "retry_iteration"
    MANUAL_APPROVAL = "manual_approval"
    UNRECOVERABLE = "unrecoverable"


class ToolStatus(str, Enum):
    STARTED = "started"
    EXECUTED = "executed"
    SKIPPED = "skipped"
    RAISED = "raised"


@dataclass
class AgentState:
    session_id: str
    task: str
    run_id: str = field(default_factory=lambda: str(uuid4()))
    status: RunStatus = RunStatus.PENDING
    outcome: RunOutcome = RunOutcome.NONE
    failure_kind: FailureKind = FailureKind.NONE
    recovery_decision: RecoveryDecision = RecoveryDecision.NONE
    iteration: int = 0
    current_tool_call_id: str | None = None
    current_tool_name: str | None = None
    error: str | None = None
    result: str | None = None
    version: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    checkpoint_id: str | None = None
    resume_cursor: int = 0
    pending_tool_call_id: str | None = None
    # 当前批次中模型请求、但尚未确认结果的工具调用。
    pending_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    # Phase 2 execution ownership. None 表示旧 Run/测试直接构造的状态。
    lease_owner: str | None = None
    lease_token: int | None = None
