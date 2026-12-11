"""工具副作用、重放与幂等策略。"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class SideEffect(str, Enum):
    READ_ONLY = "read_only"
    ISOLATED_EXECUTION = "isolated_execution"
    IDEMPOTENT_WRITE = "idempotent_write"
    TRANSACTIONAL_WRITE = "transactional_write"
    EXTERNAL_WRITE = "external_write"
    INDEX_MAINTENANCE = "index_maintenance"
    UNKNOWN = "unknown"

    @property
    def mutates_workspace(self) -> bool:
        return self in {
            SideEffect.IDEMPOTENT_WRITE,
            SideEffect.TRANSACTIONAL_WRITE,
        }

    @property
    def requires_ownership(self) -> bool:
        return self is not SideEffect.READ_ONLY


class ReplayPolicy(str, Enum):
    REUSE_RESULT = "reuse_result"
    RETRY_IF_PREPARED = "retry_if_prepared"
    RECONCILE = "reconcile"
    NEVER = "never"


class IdempotencyStrategy(str, Enum):
    NONE = "none"
    CONTENT_HASH = "content_hash"
    OPERATION_KEY = "operation_key"
    EXTERNAL_KEY = "external_key"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    side_effect: SideEffect
    replay_policy: ReplayPolicy
    idempotency_strategy: IdempotencyStrategy = IdempotencyStrategy.NONE
    compensator: str | None = None


_READ = ToolSpec(
    "", SideEffect.READ_ONLY, ReplayPolicy.RETRY_IF_PREPARED
)

TOOL_SPECS: dict[str, ToolSpec] = {
    name: ToolSpec(
        name, SideEffect.READ_ONLY, ReplayPolicy.RETRY_IF_PREPARED
    )
    for name in (
        "list_files", "list_tree", "read_file", "search_code",
        "show_diff", "load_skill", "inspect_ppt_template",
    )
}
TOOL_SPECS.update({
    "run_tests": ToolSpec(
        "run_tests",
        SideEffect.ISOLATED_EXECUTION,
        ReplayPolicy.RECONCILE,
        IdempotencyStrategy.OPERATION_KEY,
        "terminate_subprocess",
    ),
    "delegate_test_analysis": ToolSpec(
        "delegate_test_analysis",
        SideEffect.ISOLATED_EXECUTION,
        ReplayPolicy.RECONCILE,
        IdempotencyStrategy.NONE,
    ),
    "write_file": ToolSpec(
        "write_file",
        SideEffect.TRANSACTIONAL_WRITE,
        ReplayPolicy.REUSE_RESULT,
        IdempotencyStrategy.NONE,
        "restore_file",
    ),
    "apply_patch": ToolSpec(
        "apply_patch",
        SideEffect.TRANSACTIONAL_WRITE,
        ReplayPolicy.REUSE_RESULT,
        IdempotencyStrategy.CONTENT_HASH,
        "rollback_patchset",
    ),
    "generate_ppt": ToolSpec(
        "generate_ppt",
        SideEffect.EXTERNAL_WRITE,
        ReplayPolicy.NEVER,
        IdempotencyStrategy.NONE,
    ),
})
for _name in (
    "search_symbols", "read_symbol", "find_references",
    "get_dependencies", "locate_bug",
):
    TOOL_SPECS[_name] = ToolSpec(
        _name,
        SideEffect.INDEX_MAINTENANCE,
        ReplayPolicy.RETRY_IF_PREPARED,
        IdempotencyStrategy.OPERATION_KEY,
    )


def get_tool_spec(name: str) -> ToolSpec:
    return TOOL_SPECS.get(
        name,
        ToolSpec(
            name,
            SideEffect.UNKNOWN,
            ReplayPolicy.NEVER,
            IdempotencyStrategy.OPERATION_KEY,
        ),
    )
