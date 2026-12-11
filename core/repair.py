"""自动修复状态机：快照、验证、重试、停止与回滚。"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


class RollbackConflict(RuntimeError):
    """当前工作区内容已不再等于 Agent 最后一次写入，拒绝覆盖。"""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class RepairState:
    max_attempts: int = 3
    original_bytes: bytes | None = None
    original_sha256: str | None = None
    last_written_bytes: bytes | None = None
    last_written_sha256: str | None = None
    write_attempts: int = 0
    retry_prompts: int = 0
    wrote_file: bool = False
    verified_passed: bool = False
    last_test: dict | None = None
    rollback_conflict: bool = False
    rollback_conflict_reason: str | None = None
    # Phase 1 PatchSet 计数与证据
    patch_attempts: int = 0
    patch_attempted: bool = False
    baseline: dict | None = None
    last_patch: dict | None = None
    last_target: dict | None = None
    last_regression: dict | None = None
    last_integrity: dict | None = None
    patch_failure_message: str | None = None
    last_failure_kind: str | None = None

    def before_write(self, root: Path) -> None:
        """在第一笔写入前保存快照；不允许已 PASS 或超次数后继续写入。"""
        if self.verified_passed:
            raise ValueError("代码已通过测试，禁止继续写入")
        if self.write_attempts >= self.max_attempts:
            raise ValueError("已达到最大修复次数")
        if self.original_bytes is None:
            target = root / "calc.py"
            if not target.is_file() or target.is_symlink():
                raise ValueError("calc.py 必须是普通文件")
            self.original_bytes = target.read_bytes()
            self.original_sha256 = _sha256(self.original_bytes)

    def note_written(self, content: bytes) -> None:
        """记录 Agent 最后一次实际写入的内容，用于回滚前冲突检测。"""
        self.last_written_bytes = content
        self.last_written_sha256 = _sha256(content)

    def after_write(
        self,
        *,
        execute_tests: Callable[[], dict],
        checked_result: Callable[[object], dict],
        on_verification_fail: Callable[[str], None],
        written_content: bytes | None = None,
    ) -> dict:
        """写入后立即用真实 Runner 验证，返回已校验的测试结果。"""
        if written_content is not None:
            self.note_written(written_content)
        self.wrote_file = True
        self.write_attempts += 1
        self.verified_passed = False

        try:
            raw_result = execute_tests()
        except Exception as exc:
            raw_result = {
                "status": "ERROR",
                "passed": False,
                "returncode": None,
                "test_count": 0,
                "output": f"运行测试失败：{type(exc).__name__}: {exc}",
            }

        self.last_test = checked_result(raw_result)
        self.verified_passed = self.last_test["passed"]
        status = self.last_test["status"]
        print(f"[Verification] 第 {self.write_attempts}/{self.max_attempts} 次：{status}")
        if status in {"FAIL", "ERROR", "TIMEOUT"}:
            on_verification_fail(status)
        return self.last_test

    def after_run_tests(
        self,
        value: object,
        *,
        checked_result: Callable[[object], dict],
        on_verification_fail: Callable[[str], None],
    ) -> dict:
        """将主 Agent 主动执行的 run_tests 纳入最近一次验证状态。"""
        result = checked_result(value)
        status = result["status"]
        if status in {"FAIL", "ERROR", "TIMEOUT"}:
            on_verification_fail(status)
        if self.wrote_file:
            self.last_test = result
            self.verified_passed = result["passed"]
        return result

    @property
    def infrastructure_issue(self) -> str | None:
        if self.wrote_file and self.last_test is not None:
            status = self.last_test.get("status")
            if status in {"ERROR", "TIMEOUT"}:
                return status
        return None

    @property
    def attempts_used(self) -> int:
        return max(self.write_attempts, self.patch_attempts)

    @property
    def attempts_exhausted(self) -> bool:
        return (
            not self.verified_passed
            and self.attempts_used >= self.max_attempts
        )

    def should_retry_prompt(self, step: int, max_steps: int) -> bool:
        return (
            self.wrote_file
            and self.attempts_used < self.max_attempts
            and self.retry_prompts < 2
            and step < max_steps
        )

    def rollback(
        self,
        reason: str,
        restore_original: Callable[..., None],
    ) -> str:
        """回滚到任务前快照。

        只允许在“当前内容仍等于 Agent 最后一次写入”时覆盖；否则记录
        RollbackConflict 并保留用户/外部进程的修改。
        """
        if self.original_bytes is None:
            return "本轮没有需要恢复的文件"
        if self.verified_passed:
            return "已有通过验证的补丁，拒绝自动回滚；请人工决定是否撤销。"

        try:
            restore_original(
                self.original_bytes,
                expected_current=self.last_written_bytes,
            )
        except RollbackConflict as exc:
            self.rollback_conflict = True
            self.rollback_conflict_reason = str(exc)
            print(f"[Rollback] 冲突，未覆盖工作区：{exc}")
            return (
                "回滚冲突：检测到工作区已被用户或其他进程修改，"
                "系统未覆盖该文件。原因："
                + str(exc)
                + f"。触发回滚的原因：{reason}"
            )

        self.original_bytes = None
        self.original_sha256 = None
        print(f"[Rollback] 已恢复 calc.py：{reason}")
        return f"已回滚任务至开始前的版本。原因：{reason}"


def restore_file(
    root: Path,
    content: bytes,
    *,
    expected_current: bytes | None = None,
) -> None:
    """在 repo 内原子恢复原始 calc.py，不跟随符号链接。

    回滚前若提供 `expected_current`，先读取当前文件并与之比较。
    这是“检查后替换”的尽力检测：在读取与 os.replace 之间仍存在并发
    写入竞态，不能替代 Phase 1 的 Git Worktree 工作区隔离。
    """
    import os
    import uuid

    target = root / "calc.py"
    if not target.is_file() or target.is_symlink():
        raise RuntimeError("目标文件缺失或变为符号链接，不能安全回滚")

    try:
        current = target.read_bytes()
    except OSError as exc:
        raise RollbackConflict(f"无法读取当前文件：{exc}") from exc

    if expected_current is not None and current != expected_current:
        raise RollbackConflict(
            "当前文件内容与 Agent 最后一次写入不一致"
        )
    if current == content:
        return

    temporary = root / f".rollback_{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_bytes(content)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
