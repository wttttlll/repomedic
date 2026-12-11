"""统一 ToolExecutor 准备阶段：执行权、稳定幂等键、Journal 复用判定。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from state.journal import ToolPhase
from state.models import LeaseLost
from workspace.lock import WorkspaceLockError

from .idempotency import IdempotencyKey, build_idempotency, canonical_json
from .tool_specs import SideEffect, ToolSpec


@dataclass(frozen=True)
class PreparedInvocation:
    call_id: str
    name: str
    spec: ToolSpec
    idempotency: IdempotencyKey | None
    existing_phase: str | None = None
    reuse_content: str | None = None
    error: str | None = None

    @property
    def idempotency_key(self) -> str | None:
        if self.idempotency is None:
            return None
        return self.idempotency.idempotency_key or None

    @property
    def operation_id(self) -> str | None:
        if self.idempotency is None:
            return None
        return self.idempotency.operation_id


class ToolExecutor:
    def __init__(
        self,
        *,
        state_manager=None,
        lease_keeper=None,
        workspace=None,
    ):
        self.state_manager = state_manager
        self.lease_keeper = lease_keeper
        self.workspace = workspace

    def _target_version(self, name: str) -> str:
        if self.workspace is None:
            return ""
        version = self.workspace.base_commit
        if name == "run_tests":
            import hashlib
            raw = (
                self.workspace.diff(staged=True)
                + "\0"
                + self.workspace.status()
            ).encode("utf-8")
            version += ":" + hashlib.sha256(raw).hexdigest()
        return version

    def assert_ownership(self, spec: ToolSpec) -> None:
        if not spec.side_effect.requires_ownership:
            return
        if self.lease_keeper is not None:
            self.lease_keeper.assert_valid()
        lock = getattr(self.workspace, "execution_lock", None)
        if lock is not None:
            lock.assert_held()

    def prepare(
        self,
        *,
        state,
        iteration_id: str,
        call_id: str,
        name: str,
        raw_arguments: str,
        parsed_args: dict | None,
        spec: ToolSpec,
        logical_scope: str = "",
        operation_id: str | None = None,
    ) -> PreparedInvocation:
        if parsed_args is None:
            return PreparedInvocation(call_id, name, spec, None)
        idem = build_idempotency(
            run_id=(state.run_id if state is not None else "run"),
            iteration_id=iteration_id,
            tool_call_id=call_id,
            name=name,
            args=parsed_args,
            spec=spec,
            target_version=self._target_version(name),
            logical_scope=logical_scope,
            operation_id=operation_id,
        )
        if (
            not idem.idempotency_key
            or self.state_manager is None
            or state is None
        ):
            return PreparedInvocation(
                call_id, name, spec, idem
            )

        existing = self.state_manager.find_tool_by_idempotency(
            state, idem.idempotency_key
        )
        if existing is None:
            return PreparedInvocation(call_id, name, spec, idem)

        try:
            existing_args = json.loads(existing.arguments_json)
        except (TypeError, ValueError):
            existing_args = None
        if (
            existing_args is None
            or canonical_json(existing_args)
            != canonical_json(parsed_args)
        ):
            return PreparedInvocation(
                call_id, name, spec, idem,
                existing_phase=existing.phase.value,
                error="幂等键相同但参数不一致，拒绝执行",
            )

        phase = existing.phase
        if phase is ToolPhase.SUCCEEDED:
            content = _decode_output(existing)
            return PreparedInvocation(
                call_id, name, spec, idem,
                existing_phase=phase.value,
                reuse_content=content,
            )
        if phase is ToolPhase.FAILED:
            # 只读/隔离执行失败可能来自临时基础设施；允许同一逻辑操作
            # 的新 attempt 重试。事务写失败不自动重试，避免重复副作用。
            if spec.side_effect in {
                SideEffect.READ_ONLY,
                SideEffect.ISOLATED_EXECUTION,
            }:
                return PreparedInvocation(
                    call_id, name, spec, idem,
                    existing_phase=phase.value,
                )
            return PreparedInvocation(
                call_id, name, spec, idem,
                existing_phase=phase.value,
                reuse_content=_decode_output(existing),
            )
        if phase in {ToolPhase.EXECUTING, ToolPhase.UNKNOWN}:
            return PreparedInvocation(
                call_id, name, spec, idem,
                existing_phase=phase.value,
                error=(
                    "同一逻辑操作处于 EXECUTING/UNKNOWN，"
                    "必须先对账后重试"
                ),
            )
        return PreparedInvocation(
            call_id, name, spec, idem,
            existing_phase=phase.value,
        )


def _decode_output(record) -> str:
    if record.result_json is None:
        return ""
    try:
        value = json.loads(record.result_json)
    except (TypeError, ValueError):
        return str(record.result_json)
    if isinstance(value, dict) and "output" in value:
        value = value["output"]
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)
