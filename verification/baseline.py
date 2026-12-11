"""Baseline reproduction、目标验证、回归验证与完整性检查。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from state.models import FailureKind
from workspace.manager import Workspace
from workspace.patch import PatchSet

from .executor import TestExecutor
from .integrity import IntegrityReport, ProtectedFiles
from .results import TestRun, TestStatus


@dataclass
class BaselineResult:
    ok: bool
    reproduced: bool
    target: TestRun
    regression: TestRun | None
    integrity: IntegrityReport
    failure_kind: FailureKind | None
    message: str
    target_ids_before: tuple[str, ...] = ()
    regression_known_target_failures: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reproduced": self.reproduced,
            "target": self.target.to_dict(),
            "regression": (
                self.regression.to_dict()
                if self.regression is not None else None
            ),
            "integrity": self.integrity.to_dict(),
            "failure_kind": (
                self.failure_kind.value if self.failure_kind else None
            ),
            "message": self.message,
            "target_ids_before": list(self.target_ids_before),
            "regression_known_target_failures": list(
                self.regression_known_target_failures
            ),
        }


@dataclass
class VerificationResult:
    verified: bool
    target: TestRun
    regression: TestRun | None
    hidden: TestRun | None
    integrity: IntegrityReport
    actual_diff: str
    failure_kind: FailureKind | None
    message: str
    target_ids_match: bool
    target_ids_before: tuple[str, ...] = ()
    target_ids_after: tuple[str, ...] = ()
    artifact_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "target": self.target.to_dict(),
            "regression": (
                self.regression.to_dict()
                if self.regression is not None else None
            ),
            "hidden": (
                self.hidden.to_dict() if self.hidden is not None else None
            ),
            "integrity": self.integrity.to_dict(),
            "failure_kind": (
                self.failure_kind.value if self.failure_kind else None
            ),
            "message": self.message,
            "target_ids_match": self.target_ids_match,
            "target_ids_before": list(self.target_ids_before),
            "target_ids_after": list(self.target_ids_after),
            "artifact_sha256": self.artifact_sha256,
        }


class Verifier:
    def __init__(
        self,
        workspace: Workspace,
        executor: TestExecutor,
        *,
        hidden_tests: bool = True,
    ):
        self.workspace = workspace
        self.executor = executor
        self.hidden_tests = hidden_tests
        self.protected = ProtectedFiles(workspace.policy)
        self.baseline: BaselineResult | None = None
        self.last_verification: VerificationResult | None = None

    # ------------------------------------------------------------- baseline
    def reproduce_baseline(self) -> BaselineResult:
        snapshot = self.protected.snapshot()
        target = self._run_target()
        baseline_failure = self._baseline_failure(target)
        if baseline_failure is not None:
            result = BaselineResult(
                ok=False,
                reproduced=False,
                target=target,
                regression=None,
                integrity=IntegrityReport("PASS", snapshot, snapshot),
                failure_kind=baseline_failure[0],
                message=baseline_failure[1],
            )
            self.baseline = result
            return result

        regression = None
        known_target_failures: tuple[str, ...] = ()
        if self.workspace.spec.regression_tests:
            regression = self.executor.run(
                self.workspace,
                self.workspace.spec.regression_tests,
                timeout=self.workspace.spec.test_timeout,
            )
            if not regression.passed:
                target_ids = set(target.test_ids)
                failed_ids = set(regression.failed_test_ids)
                unexplained = sorted(failed_ids - target_ids)
                # 回归集合包含目标失败测试是允许的；其他失败仍保守阻塞。
                if not failed_ids or unexplained:
                    result = BaselineResult(
                        ok=False,
                        reproduced=False,
                        target=target,
                        regression=regression,
                        integrity=IntegrityReport(
                            "PASS", snapshot, snapshot
                        ),
                        failure_kind=(
                            FailureKind.REGRESSION_BASELINE_ABNORMAL
                        ),
                        message=(
                            "回归测试基线包含未解释失败："
                            + ", ".join(unexplained)
                            if unexplained else
                            "回归测试基线失败且无法识别失败测试集合"
                        ),
                    )
                    self.baseline = result
                    return result
                known_target_failures = tuple(sorted(failed_ids))

        result = BaselineResult(
            ok=True,
            reproduced=True,
            target=target,
            regression=regression,
            integrity=IntegrityReport("PASS", snapshot, snapshot),
            failure_kind=None,
            message=(
                "目标测试已复现失败"
                + (
                    "；回归基线失败集合均属于已知目标测试"
                    if known_target_failures else ""
                )
            ),
            target_ids_before=target.test_ids,
            regression_known_target_failures=known_target_failures,
        )
        self.baseline = result
        return result

    def _baseline_failure(
        self,
        target: TestRun,
    ) -> tuple[FailureKind, str] | None:
        if target.status is TestStatus.INFRA:
            return FailureKind.INFRA_UNAVAILABLE, "测试基础设施不可用"
        if target.status is TestStatus.TIMEOUT:
            return FailureKind.INFRA_UNAVAILABLE, "目标测试执行超时"
        if target.status is TestStatus.COLLECTION_ERROR:
            return (
                FailureKind.BASELINE_NOT_REPRODUCED,
                "目标测试收集失败，不能认定 Bug 已复现",
            )
        if target.status is TestStatus.NO_TESTS:
            return (
                FailureKind.NO_TESTS_COLLECTED,
                "未收集到目标测试",
            )
        if target.status is TestStatus.PASS:
            return (
                FailureKind.TARGET_ALREADY_PASSING,
                "目标测试在修复前已经通过",
            )
        if target.status is TestStatus.FAIL:
            return None
        return FailureKind.UNKNOWN_ERROR, "目标测试状态未知"

    # ------------------------------------------------------------- patch
    def verify_patch(self, patch: PatchSet) -> VerificationResult:
        if self.baseline is None or not self.baseline.ok:
            raise RuntimeError("没有通过 Baseline Reproduction Gate")

        target = self._run_target()
        integrity = self.protected.verify()
        actual_diff = self.workspace.diff(staged=True)
        artifact_sha = _sha256(actual_diff)
        before_ids = self.baseline.target.test_ids
        after_ids = target.test_ids
        ids_match = _ids_match(before_ids, after_ids)

        failure: tuple[FailureKind, str] | None = None
        if target.status is TestStatus.INFRA:
            failure = (FailureKind.INFRA_UNAVAILABLE, "测试基础设施不可用")
        elif target.status is TestStatus.TIMEOUT:
            failure = (FailureKind.INFRA_UNAVAILABLE, "目标测试超时")
        elif target.status is TestStatus.NO_TESTS:
            failure = (FailureKind.NO_TESTS_COLLECTED, "未收集到目标测试")
        elif target.status is TestStatus.COLLECTION_ERROR:
            failure = (
                FailureKind.TARGET_TEST_FAILED,
                "目标测试收集失败",
            )
        elif not target.passed:
            failure = (FailureKind.TARGET_TEST_FAILED, "目标测试未通过")
        elif not ids_match:
            failure = (
                FailureKind.TARGET_TEST_MISMATCH,
                "修复前后执行的目标测试集合不一致",
            )
        elif not integrity.passed:
            failure = (
                FailureKind.TEST_INTEGRITY_FAILED,
                "受保护测试文件或验证配置被修改",
            )
        elif not actual_diff.strip():
            failure = (FailureKind.PATCH_APPLY_FAILED, "没有实际补丁内容")

        regression = None
        hidden = None
        if failure is None and self.workspace.spec.regression_tests:
            regression = self.executor.run(
                self.workspace,
                self.workspace.spec.regression_tests,
                timeout=self.workspace.spec.test_timeout,
            )
            if not regression.passed:
                failure = (
                    FailureKind.REGRESSION_FAILED,
                    "回归测试未通过",
                )

        if (
            failure is None
            and self.hidden_tests
            and self.workspace.spec.hidden_tests_path is not None
        ):
            hidden = self.executor.run(
                self.workspace,
                (str(self.workspace.spec.hidden_tests_path),),
                timeout=self.workspace.spec.test_timeout,
            )
            if not hidden.passed:
                failure = (
                    FailureKind.HIDDEN_TEST_FAILED,
                    "隐藏测试未通过",
                )

        verified = failure is None
        result = VerificationResult(
            verified=verified,
            target=target,
            regression=regression,
            hidden=hidden,
            integrity=integrity,
            actual_diff=actual_diff,
            failure_kind=failure[0] if failure else None,
            message=(
                "目标测试与回归测试通过，测试文件完整性未变化"
                if verified else failure[1]
            ),
            target_ids_match=ids_match,
            target_ids_before=before_ids,
            target_ids_after=after_ids,
            artifact_sha256=artifact_sha,
        )
        self.last_verification = result
        return result

    def _run_target(self) -> TestRun:
        return self.executor.run(
            self.workspace,
            self.workspace.spec.target_tests,
            timeout=self.workspace.spec.test_timeout,
        )


def _ids_match(before: tuple[str, ...], after: tuple[str, ...]) -> bool:
    if not before or not after:
        return False
    return set(before) == set(after)


def _sha256(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
