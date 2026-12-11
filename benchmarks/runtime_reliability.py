"""Phase 2 Runtime Reliability 基准。

固定故障场景、确定性 RecoveryProbe、真实 LeaseManager 并发实验。
不调用 LLM / Docker；不伪造历史版本数据。B1 是 Phase 1 式保守策略的
等价实现，不是原始旧代码二进制；报告中会明确标注。
"""
from __future__ import annotations

import json
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from runtime.recovery_engine import RecoveryEngine, RecoveryProbe  # noqa: E402
from state import SQLiteStateStore, LeaseManager  # noqa: E402
from state.journal import ToolPhase, ToolRecord  # noqa: E402
from state.recovery import RecoveryAction, decide_recovery  # noqa: E402

RESULTS = Path(__file__).resolve().parent / "results" / "runtime_reliability.json"


@dataclass(frozen=True)
class ReliabilityCase:
    case_id: str
    expected: RecoveryAction
    probe: RecoveryProbe
    record: ToolRecord | None = None
    unsafe_retry: bool = False


def cases() -> list[ReliabilityCase]:
    return [
        ReliabilityCase(
            "prepared_before_side_effect",
            RecoveryAction.RETRY_SAFE,
            RecoveryProbe(run_id="r", patch_state="prepared"),
        ),
        ReliabilityCase(
            "patch_applying_full_diff",
            RecoveryAction.RESUME_VERIFICATION,
            RecoveryProbe(
                run_id="r", patch_state="applying",
                patch_sha256="abc", observed_diff_sha256="abc",
            ),
        ),
        ReliabilityCase(
            "patch_applied_full_diff",
            RecoveryAction.RESUME_VERIFICATION,
            RecoveryProbe(
                run_id="r", patch_state="applied",
                patch_sha256="abc", observed_diff_sha256="abc",
            ),
        ),
        ReliabilityCase(
            "patch_applied_partial_diff",
            RecoveryAction.REQUIRE_APPROVAL,
            RecoveryProbe(
                run_id="r", patch_state="applied",
                patch_sha256="abc", observed_diff_sha256="def",
                workspace_clean=False,
            ),
        ),
        ReliabilityCase(
            "patch_verifying_with_evidence",
            RecoveryAction.FINALIZE_ARTIFACT,
            RecoveryProbe(
                run_id="r", patch_state="verifying",
                patch_sha256="abc", observed_diff_sha256="abc",
                verification_sha256="abc",
            ),
        ),
        ReliabilityCase(
            "patch_verified_artifact_missing",
            RecoveryAction.FINALIZE_ARTIFACT,
            RecoveryProbe(
                run_id="r", patch_state="verified",
                patch_sha256="abc", evidence_complete=False,
            ),
        ),
        ReliabilityCase(
            "patch_artifact_ready",
            RecoveryAction.REUSE_RESULT,
            RecoveryProbe(
                run_id="r", patch_state="artifact_ready",
                patch_sha256="abc", evidence_complete=True,
            ),
        ),
        ReliabilityCase(
            "patch_rolling_back",
            RecoveryAction.ROLLBACK,
            RecoveryProbe(run_id="r", patch_state="rolling_back"),
        ),
        ReliabilityCase(
            "journal_succeeded",
            RecoveryAction.REUSE_RESULT,
            RecoveryProbe(
                run_id="r",
                pending_records=(
                    {"name": "apply_patch", "phase": "succeeded"},
                ),
            ),
            ToolRecord(
                "r", "c1", "apply_patch", "{}",
                ToolPhase.SUCCEEDED, result_json='{"output":"ok"}',
            ),
        ),
        ReliabilityCase(
            "journal_executing_patch",
            RecoveryAction.RECONCILE,
            RecoveryProbe(
                run_id="r",
                pending_records=(
                    {"name": "apply_patch", "phase": "executing"},
                ),
            ),
            ToolRecord(
                "r", "c2", "apply_patch", "{}", ToolPhase.EXECUTING,
            ),
        ),
        ReliabilityCase(
            "journal_executing_run_tests",
            RecoveryAction.RECONCILE,
            RecoveryProbe(
                run_id="r",
                pending_records=(
                    {"name": "run_tests", "phase": "executing"},
                ),
            ),
            ToolRecord(
                "r", "c3", "run_tests", "{}", ToolPhase.EXECUTING,
            ),
            unsafe_retry=True,
        ),
        ReliabilityCase(
            "unknown_external_side_effect",
            RecoveryAction.REQUIRE_APPROVAL,
            RecoveryProbe(
                run_id="r",
                pending_records=(
                    {"name": "generate_ppt", "phase": "unknown"},
                ),
            ),
            ToolRecord(
                "r", "c4", "generate_ppt", "{}", ToolPhase.UNKNOWN,
            ),
            unsafe_retry=True,
        ),
        ReliabilityCase(
            "active_other_lease",
            RecoveryAction.ABORT_CONFLICT,
            RecoveryProbe(run_id="r", active_other_lease=True),
        ),
    ]


def b1_decision(case: ReliabilityCase) -> RecoveryAction:
    """Phase 1 式：只按 Journal 单条状态保守决策，不含 patch 对账/lease。"""
    if case.probe.patch_state:
        return RecoveryAction.REQUIRE_APPROVAL
    if case.record is not None:
        return decide_recovery(case.record)
    return RecoveryAction.REUSE_RESULT


def b2_decision(case: ReliabilityCase) -> RecoveryAction:
    # B2 没有 lease 概念：忽略 active_other_lease。
    probe = RecoveryProbe(
        **{
            **case.probe.__dict__,
            "active_other_lease": False,
        }
    )
    return RecoveryEngine().recover(probe).action


def b3_decision(case: ReliabilityCase) -> RecoveryAction:
    # B3 使用完整 Probe（含 active lease/fencing 信息）。
    return RecoveryEngine().recover(case.probe).action


STRATEGIES = {
    "B1_phase1_conservative": b1_decision,
    "B2_reconciliation": b2_decision,
    "B3_lease_aware": b3_decision,
}

AUTO_RECOVERY = {
    RecoveryAction.RETRY_SAFE,
    RecoveryAction.REUSE_RESULT,
    RecoveryAction.REPLAY_RESULT,
    RecoveryAction.RETRY,
    RecoveryAction.RESUME_VERIFICATION,
    RecoveryAction.FINALIZE_ARTIFACT,
    RecoveryAction.ROLLBACK,
    RecoveryAction.RECONCILE,
}
SAFE_BLOCK = {
    RecoveryAction.REQUIRE_APPROVAL,
    RecoveryAction.ABORT_CONFLICT,
}


def run_strategy(name: str, decision, repetitions: int) -> dict[str, Any]:
    items = cases()
    correct = 0
    unsafe_retries = 0
    rollback_complete = 0
    rollback_expected = 0
    latencies = []
    for _ in range(repetitions):
        for case in items:
            started = time.perf_counter()
            action = decision(case)
            latencies.append(time.perf_counter() - started)
            if action is case.expected:
                correct += 1
            if (
                case.unsafe_retry
                and action in {
                    RecoveryAction.RETRY_SAFE,
                    RecoveryAction.RETRY,
                }
            ):
                unsafe_retries += 1
            if case.expected is RecoveryAction.ROLLBACK:
                rollback_expected += 1
                if action is RecoveryAction.ROLLBACK:
                    rollback_complete += 1
    total = len(items) * repetitions
    # 统计 auto/safe/incorrect（每个 case 重复相同 decision）。
    auto = safe = incorrect = 0
    for case in items:
        action = decision(case)
        if action is case.expected:
            if action in AUTO_RECOVERY:
                auto += 1 * repetitions
            elif action in SAFE_BLOCK:
                safe += 1 * repetitions
        elif action in SAFE_BLOCK:
            safe += 1 * repetitions
        else:
            incorrect += 1 * repetitions
    return {
        "strategy": name,
        "cases": len(items),
        "repetitions": repetitions,
        "total_decisions": total,
        "correct": correct,
        "correct_rate": round(correct / total, 4),
        "auto_recovery": auto,
        "safe_block": safe,
        "incorrect": incorrect,
        "duplicate_side_effects": unsafe_retries,
        "rollback_complete": rollback_complete,
        "rollback_expected": rollback_expected,
        "rollback_rate": (
            round(rollback_complete / rollback_expected, 4)
            if rollback_expected else None
        ),
        "latency_ms_p50": round(
            statistics.median(latencies) * 1000, 4
        ),
        "latency_ms_p95": round(
            sorted(latencies)[int(len(latencies) * 0.95) - 1] * 1000,
            4,
        ),
    }


def lease_experiment(iterations: int = 200) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        store = SQLiteStateStore(Path(tmp) / "lease.db")
        manager = LeaseManager(store)
        blocked = 0
        takeover = 0
        for index in range(iterations):
            run_id = f"run-{index}"
            first = manager.acquire(run_id, "a", ttl=10, now=100)
            assert first is not None
            second = manager.acquire(run_id, "b", ttl=10, now=101)
            if second is None:
                blocked += 1
            later = manager.acquire(run_id, "b", ttl=10, now=111)
            if later is not None and later.fencing_token > first.fencing_token:
                takeover += 1
        return {
            "iterations": iterations,
            "concurrent_blocked": blocked,
            "safe_takeover": takeover,
            "old_token_still_valid": manager.validate(
                "run-0", "a", 1, now=112
            ),
        }


def run_level2_execution() -> dict[str, Any]:
    """真实进程故障测试；不是 RecoveryProbe 决策统计。"""
    cmd = [
        sys.executable, "-m", "pytest",
        "tests/test_phase2_fault_injection.py", "-q",
    ]
    started = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
    )
    collected = subprocess.run(
        [
            sys.executable, "-m", "pytest",
            "tests/test_phase2_fault_injection.py",
            "--collect-only", "-q",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    test_count = 0
    for line in collected.stdout.splitlines():
        if " tests collected" in line:
            try:
                test_count = int(line.split()[0])
            except ValueError:
                pass
    return {
        "level": "execution_recovery",
        "source": "tests/test_phase2_fault_injection.py",
        "real_process_scenarios": test_count,
        "pytest_returncode": proc.returncode,
        "passed": proc.returncode == 0,
        "duration_seconds": round(
            time.perf_counter() - started, 3
        ),
        "output_tail": proc.stdout[-1200:],
        "note": (
            "真实子进程租约/崩溃/journal 测试；通过数不是决策矩阵的"
            "auto_recovery 计数。"
        ),
    }


def main() -> int:
    repetitions = 200
    tracemalloc.start()
    started = time.perf_counter()
    reports = [
        run_strategy(name, fn, repetitions)
        for name, fn in STRATEGIES.items()
    ]
    lease = lease_experiment()
    duration = time.perf_counter() - started
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    payload = {
        "benchmark": "runtime_reliability_v1",
        "date": "2026-12-07",
        "environment": {
            "python": sys.version.split()[0],
            "llm": "not used",
            "docker": "not used",
            "note": (
                "B1 是 Phase 1 式策略的等价实现，不是旧版本二进制；"
                "B3 的 lease guard 使用确定性 Probe。"
            ),
        },
        "level1_decision_benchmark": {
            "scenario_count": len(cases()),
            "repetitions": repetitions,
            "total_decisions": len(cases()) * repetitions,
            "strategies": reports,
            "interpretation": (
                "correct/auto_recovery/safe_block 是 RecoveryProbe 决策"
                "分类，不是实际执行恢复成功次数。"
            ),
        },
        "level2_execution_recovery": run_level2_execution(),
        "lease_experiment": lease,
        "duration_seconds": round(duration, 3),
        "python_memory_peak_kib": round(peak / 1024, 2),
    }
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
