"""PatchSet 控制器：事务应用、验证、回滚和证据记录。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from state.models import FailureKind
from verification.baseline import (
    BaselineResult,
    VerificationResult,
    Verifier,
)
from verification.evidence import EvidenceWriter
from verification.results import TestRun
from workspace.manager import Workspace
from workspace.patch import (
    PatchApplyError,
    PatchSet,
    PatchState,
    PatchTransaction,
    PatchValidationError,
)


@dataclass
class PatchAttempt:
    patch: PatchSet
    applied: bool
    verified: bool
    target: TestRun | None
    regression: TestRun | None
    hidden: TestRun | None
    verification: VerificationResult | None
    failure_kind: FailureKind | None
    message: str
    state: PatchState
    actual_diff: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "patch": self.patch.to_dict(),
            "applied": self.applied,
            "verified": self.verified,
            "target": self.target.to_dict() if self.target else None,
            "regression": (
                self.regression.to_dict() if self.regression else None
            ),
            "hidden": self.hidden.to_dict() if self.hidden else None,
            "failure_kind": (
                self.failure_kind.value if self.failure_kind else None
            ),
            "message": self.message,
            "state": self.state.value,
            "artifact_sha256": (
                self.verification.artifact_sha256
                if self.verification else ""
            ),
        }


class PatchController:
    def __init__(
        self,
        workspace: Workspace,
        *,
        transaction: PatchTransaction,
        verifier: Verifier,
        evidence: EvidenceWriter | None = None,
        max_attempts: int = 3,
        persist: (
            Callable[[PatchSet, PatchState, dict[str, Any]], None] | None
        ) = None,
    ):
        self.workspace = workspace
        self.transaction = transaction
        self.verifier = verifier
        self.evidence = evidence
        self.max_attempts = max_attempts
        self.persist = persist
        self.baseline: BaselineResult | None = None
        self.attempts: list[PatchAttempt] = []
        self.pending_patch: PatchSet | None = None
        self.last_attempt: PatchAttempt | None = None
        self._restored_verified: bool = False
        self._restored_attempts: int = 0

    # ------------------------------------------------------------- baseline
    def reproduce_baseline(self) -> BaselineResult:
        result = self.verifier.reproduce_baseline()
        self.baseline = result
        if self.evidence is not None:
            self.evidence.record_baseline(result)
        return result

    # ------------------------------------------------------------- apply
    def apply_patch(self, diff: str) -> PatchSet:
        if self.baseline is None or not self.baseline.ok:
            raise PatchValidationError(
                "Baseline Reproduction Gate 未通过，禁止应用补丁"
            )
        if self.attempt_count >= self.max_attempts:
            raise PatchValidationError("已达到最大 PatchSet 尝试次数")
        if self.verified:
            raise PatchValidationError("补丁已验证，禁止继续应用新补丁")

        patch = self.transaction.prepare(diff)
        self.attempts.append(
            PatchAttempt(
                patch=patch,
                applied=False,
                verified=False,
                target=None,
                regression=None,
                hidden=None,
                verification=None,
                failure_kind=None,
                message="prepared",
                state=PatchState.PREPARED,
            )
        )
        try:
            self.transaction.apply(patch)
        except PatchApplyError as exc:
            self.attempts[-1] = PatchAttempt(
                patch=patch,
                applied=False,
                verified=False,
                target=None,
                regression=None,
                hidden=None,
                verification=None,
                failure_kind=FailureKind.PATCH_APPLY_FAILED,
                message=str(exc),
                state=self.transaction.current_state or PatchState.FAILED,
            )
            self.last_attempt = self.attempts[-1]
            raise
        self.pending_patch = patch
        self.attempts[-1].applied = True
        self.attempts[-1].state = PatchState.APPLIED
        return patch

    # ------------------------------------------------------------- verify
    def verify_applied(self) -> PatchAttempt:
        patch = self.pending_patch
        if patch is None:
            raise PatchApplyError("没有已应用但未验证的 PatchSet")
        try:
            self.transaction.mark(PatchState.VERIFYING)
            result = self.verifier.verify_patch(patch)
        except Exception as exc:
            # 验证阶段异常时状态不确定，先回滚到 base，再记录失败。
            try:
                self.transaction.rollback(patch, reason=str(exc))
            except Exception:
                pass
            attempt = PatchAttempt(
                patch=patch,
                applied=True,
                verified=False,
                target=None,
                regression=None,
                hidden=None,
                verification=None,
                failure_kind=FailureKind.PATCH_TRANSACTION_UNKNOWN,
                message=f"验证阶段异常：{exc}",
                state=self.transaction.current_state or PatchState.FAILED,
            )
            if self.attempts:
                self.attempts[-1] = attempt
            else:
                self.attempts.append(attempt)
            self.last_attempt = attempt
            self.pending_patch = None
            return attempt

        if result.verified:
            try:
                self.transaction.artifact_ready(result.actual_diff)
            except Exception as exc:
                # 补丁已验证，但 artifact 状态无法持久化；不要谎称交付成功。
                self.transaction.mark(
                    PatchState.VERIFIED,
                    {"artifact_error": str(exc)},
                )
                result = VerificationResult(
                    **{
                        **result.__dict__,
                        "verified": True,
                        "message": result.message
                        + "；artifact 状态持久化失败",
                    }
                )
            if self.evidence is not None:
                self.evidence.record_patch(patch, result.actual_diff)
                self.evidence.record_verification(result)
            attempt = PatchAttempt(
                patch=patch,
                applied=True,
                verified=True,
                target=result.target,
                regression=result.regression,
                hidden=result.hidden,
                verification=result,
                failure_kind=None,
                message=result.message,
                state=(
                    PatchState.ARTIFACT_READY
                    if self.transaction.current_state
                    is PatchState.ARTIFACT_READY
                    else PatchState.VERIFIED
                ),
                actual_diff=result.actual_diff,
            )
        else:
            self.transaction.rollback(
                patch,
                reason=result.message,
            )
            if self.evidence is not None:
                self.evidence.record_verification(result)
            attempt = PatchAttempt(
                patch=patch,
                applied=True,
                verified=False,
                target=result.target,
                regression=result.regression,
                hidden=result.hidden,
                verification=result,
                failure_kind=result.failure_kind,
                message=result.message,
                state=PatchState.ROLLED_BACK,
                actual_diff=result.actual_diff,
            )
        if self.attempts:
            self.attempts[-1] = attempt
        else:
            self.attempts.append(attempt)
        self.last_attempt = attempt
        self.pending_patch = None
        return attempt

    # ------------------------------------------------------------- state
    @property
    def attempt_count(self) -> int:
        return max(len(self.attempts), self._restored_attempts)

    @property
    def verified(self) -> bool:
        return bool(
            self._restored_verified
            or (
                self.last_attempt is not None
                and self.last_attempt.verified
            )
        )

    def rollback_pending(self, reason: str) -> bool:
        if self.pending_patch is None:
            return False
        self.transaction.rollback(self.pending_patch, reason=reason)
        self.pending_patch = None
        return True

    def resume_guard(self) -> str | None:
        """检查持久化事务状态；不确定时禁止盲目 Resume。"""
        # 由 state manager 注入的查询回调在创建 controller 时通过属性设置。
        loader = getattr(self, "load_transactions", None)
        if not callable(loader):
            return None
        records = loader()
        if not records:
            return None
        latest = records[-1]
        state = str(latest.get("state", ""))
        blocking = {
            "applying", "applied", "verifying", "rolling_back",
            "conflict", "failed",
        }
        if state in blocking:
            return (
                f"最近 PatchSet 事务状态为 {state}，"
                "无法确认工作区/补丁结果，拒绝自动 Resume"
            )
        return None

    def finalize_artifact_from_evidence(self) -> bool:
        if self.evidence is None:
            return False
        manifest = self.evidence.finalize_from_persisted(
            run_id=self.workspace.run_id,
            rollback_state="artifact_ready",
        )
        return manifest is not None

    def recover_pending(self) -> PatchAttempt | None:
        """Resume 时继续已应用补丁的验证，而不是重复应用。"""
        patch = self.pending_patch
        if patch is None:
            return None
        state = self.transaction.current_state
        if state is PatchState.APPLYING:
            # 工作区 diff 已与 Patch SHA 对上；推进事务而不是重复应用。
            self.transaction.mark(PatchState.APPLIED)
            state = PatchState.APPLIED
        if state not in {PatchState.APPLIED, PatchState.VERIFYING}:
            return None
        if self.baseline is None or not self.baseline.ok:
            return None
        return self.verify_applied()

    def restore_repair_state(self, repair) -> None:
        if self.baseline is None and self.evidence is not None:
            self.baseline = self.evidence.read_baseline()
        if self.baseline is not None:
            repair.baseline = self.baseline.to_dict()

        loader = getattr(self, "load_transactions", None)
        records = loader() if callable(loader) else []
        self._restored_attempts = max(
            self._restored_attempts, len(records)
        )
        repair.patch_attempts = max(
            repair.patch_attempts,
            self.attempt_count,
            len(records),
        )
        latest = records[-1] if records else None
        if latest is not None:
            state = str(latest.get("state", ""))
            repair.last_patch = {
                "patch_id": latest.get("patch_id"),
                "patch_sha256": latest.get("patch_sha256"),
                "files": latest.get("files", []),
            }
            detail = latest.get("detail") or {}
            if (
                state in {
                    "prepared", "applying", "applied", "verifying",
                }
                and isinstance(detail.get("diff"), str)
            ):
                try:
                    patch = PatchSet(
                        patch_id=str(latest["patch_id"]),
                        run_id=self.workspace.run_id,
                        base_revision=str(
                            detail.get("base_revision", "")
                        ),
                        base_commit=str(latest["base_commit"]),
                        diff=str(detail["diff"]),
                        digest=str(latest["patch_sha256"]),
                        files=tuple(latest.get("files", ())),
                    )
                    self.pending_patch = patch
                    self.transaction.current = patch
                    self.transaction.current_state = PatchState(state)
                    applied_sha = detail.get(
                        "applied_diff_sha256"
                    )
                    if isinstance(applied_sha, str):
                        self.transaction.applied_diff_sha256 = (
                            applied_sha
                        )
                except (KeyError, TypeError, ValueError):
                    self.pending_patch = None
            if state in {"verified", "artifact_ready"}:
                self._restored_verified = True

        if self.last_attempt is not None and self.last_attempt.verified:
            self._restored_verified = True

        if self._restored_verified:
            repair.wrote_file = True
            repair.verified_passed = True
            if self.last_attempt is not None:
                repair.last_target = (
                    self.last_attempt.target.to_dict()
                    if self.last_attempt.target else None
                )
                repair.last_regression = (
                    self.last_attempt.regression.to_dict()
                    if self.last_attempt.regression else None
                )
                repair.last_integrity = (
                    self.last_attempt.verification.integrity.to_dict()
                    if self.last_attempt.verification else None
                )
