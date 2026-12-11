"""崩溃对账 / Recovery Matrix。

RecoveryEngine 只根据持久化状态、实际文件/补丁哈希和证据做判断；
不根据状态名猜测副作用是否发生。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from state.journal import ToolPhase
from state.recovery import RecoveryAction


@dataclass(frozen=True)
class RecoveryProbe:
    run_id: str
    lease_owner: str | None = None
    lease_token: int | None = None
    active_other_lease: bool = False
    patch_state: str | None = None
    patch_sha256: str | None = None
    observed_diff_sha256: str | None = None
    workspace_clean: bool = True
    evidence_complete: bool = False
    verification_sha256: str | None = None
    pending_records: tuple[dict[str, Any], ...] = ()
    notes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RecoveryPlan:
    action: RecoveryAction
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def blocks_auto_resume(self) -> bool:
        return self.action in {
            RecoveryAction.REQUIRE_APPROVAL,
            RecoveryAction.ABORT_CONFLICT,
        }


class RecoveryEngine:
    def recover(self, probe: RecoveryProbe) -> RecoveryPlan:
        if probe.active_other_lease:
            return RecoveryPlan(
                RecoveryAction.ABORT_CONFLICT,
                "另一个未过期执行者仍持有 Run Lease",
                {"run_id": probe.run_id},
            )

        patch_plan = self._recover_patch(probe)
        if patch_plan is not None:
            return patch_plan

        if probe.pending_records:
            return self._recover_tools(probe)

        if not probe.workspace_clean:
            return RecoveryPlan(
                RecoveryAction.REQUIRE_APPROVAL,
                "Worktree 存在未归属的未提交修改",
                {"observed_diff_sha256": probe.observed_diff_sha256},
            )
        return RecoveryPlan(
            RecoveryAction.REUSE_RESULT,
            "没有待对账的补丁或工具副作用",
        )

    # ------------------------------------------------------------- patch
    def _recover_patch(
        self, probe: RecoveryProbe
    ) -> RecoveryPlan | None:
        state = (probe.patch_state or "").lower()
        if not state:
            return None
        evidence = {
            "patch_state": state,
            "patch_sha256": probe.patch_sha256,
            "observed_diff_sha256": probe.observed_diff_sha256,
            "evidence_complete": probe.evidence_complete,
            "verification_sha256": probe.verification_sha256,
        }
        diff_matches = bool(
            probe.patch_sha256
            and probe.observed_diff_sha256 == probe.patch_sha256
        )

        if state == "prepared":
            return RecoveryPlan(
                RecoveryAction.RETRY_SAFE,
                "Patch 仅持久化 PREPARED，尚未应用",
                evidence,
            )
        if state in {"applying", "applied"}:
            if diff_matches:
                return RecoveryPlan(
                    RecoveryAction.RESUME_VERIFICATION,
                    "工作区 diff 与 Patch SHA 一致，进入验证而非重复应用",
                    evidence,
                )
            if not probe.observed_diff_sha256 and probe.workspace_clean:
                return RecoveryPlan(
                    RecoveryAction.RETRY_SAFE,
                    "工作区干净且没有实际 diff，可安全重试",
                    evidence,
                )
            return RecoveryPlan(
                RecoveryAction.REQUIRE_APPROVAL,
                "Patch 状态不确定且工作区 diff 与预期不一致",
                evidence,
            )
        if state == "verifying":
            if (
                probe.verification_sha256
                and probe.verification_sha256 == probe.patch_sha256
            ):
                return RecoveryPlan(
                    RecoveryAction.FINALIZE_ARTIFACT,
                    "已有与当前补丁哈希一致的验证证据，继续生成产物",
                    evidence,
                )
            if diff_matches:
                return RecoveryPlan(
                    RecoveryAction.RESUME_VERIFICATION,
                    "补丁内容一致，重新进入验证阶段",
                    evidence,
                )
            return RecoveryPlan(
                RecoveryAction.REQUIRE_APPROVAL,
                "验证阶段崩溃且补丁内容无法确认",
                evidence,
            )
        if state == "verified":
            return RecoveryPlan(
                RecoveryAction.REUSE_RESULT
                if probe.evidence_complete
                else RecoveryAction.FINALIZE_ARTIFACT,
                (
                    "补丁已验证且证据完整"
                    if probe.evidence_complete
                    else "补丁已验证但 Evidence Bundle 未完成"
                ),
                evidence,
            )
        if state == "artifact_ready":
            return RecoveryPlan(
                RecoveryAction.REUSE_RESULT
                if probe.evidence_complete
                else RecoveryAction.FINALIZE_ARTIFACT,
                (
                    "补丁产物已完整交付"
                    if probe.evidence_complete
                    else "ARTIFACT_READY 但产物集合不完整"
                ),
                evidence,
            )
        if state == "rolling_back":
            return RecoveryPlan(
                RecoveryAction.ROLLBACK,
                "回滚过程崩溃；实际文件状态可安全继续补偿",
                evidence,
            )
        if state == "rolled_back":
            return RecoveryPlan(
                RecoveryAction.RETRY_SAFE,
                "补丁已回滚且工作区干净",
                evidence,
            )
        if state in {"conflict", "failed"}:
            return RecoveryPlan(
                RecoveryAction.REQUIRE_APPROVAL,
                f"Patch 事务停留在 {state}，需要人工对账",
                evidence,
            )
        return RecoveryPlan(
            RecoveryAction.REQUIRE_APPROVAL,
            f"未知 Patch 事务状态：{state}",
            evidence,
        )

    # ------------------------------------------------------------- tools
    def _recover_tools(self, probe: RecoveryProbe) -> RecoveryPlan:
        for record in probe.pending_records:
            name = str(record.get("name") or "")
            phase = str(record.get("phase") or "")
            evidence = {
                "call_id": record.get("call_id"),
                "name": name,
                "phase": phase,
            }
            if phase in {
                ToolPhase.SUCCEEDED.value,
                ToolPhase.FAILED.value,
            }:
                return RecoveryPlan(
                    RecoveryAction.REUSE_RESULT,
                    "Journal 已有终态结果，复用并补齐 Checkpoint",
                    evidence,
                )
            if phase in {
                ToolPhase.PREPARED.value,
                ToolPhase.SKIPPED.value,
                ToolPhase.MANUAL_RETRY.value,
                "",
            }:
                return RecoveryPlan(
                    RecoveryAction.RETRY_SAFE,
                    "工具尚未进入副作用阶段，可安全重试",
                    evidence,
                )
            if phase in {
                ToolPhase.EXECUTING.value,
                ToolPhase.UNKNOWN.value,
            }:
                if name in {
                    "read_file", "list_files", "list_tree",
                    "search_code", "show_diff", "load_skill",
                }:
                    return RecoveryPlan(
                        RecoveryAction.RETRY_SAFE,
                        "只读工具执行中崩溃，可安全重放",
                        evidence,
                    )
                if name == "run_tests":
                    return RecoveryPlan(
                        RecoveryAction.RECONCILE,
                        "隔离测试执行状态未知，需按沙箱清理/重放策略对账",
                        evidence,
                    )
                if name in {"write_file", "apply_patch"}:
                    return RecoveryPlan(
                        RecoveryAction.RECONCILE,
                        "写工具副作用未知，需结合文件/补丁哈希对账",
                        evidence,
                    )
                return RecoveryPlan(
                    RecoveryAction.REQUIRE_APPROVAL,
                    "未知工具副作用状态不确定",
                    evidence,
                )
        return RecoveryPlan(
            RecoveryAction.RETRY_SAFE,
            "没有发现需要人工处理的工具状态",
        )
