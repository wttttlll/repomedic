"""多文件 Unified Diff PatchSet 与隔离工作区事务。

边界：Git、SQLite 和文件系统之间没有跨系统原子提交。本模块保证：
- 应用前 `git apply --check` 全量检查；
- 应用失败/验证失败时在隔离 worktree 内 reset/clean；
- 事务状态由调用方持久化，状态不确定时调用方必须 fail-closed。
"""
from __future__ import annotations

import hashlib
import shlex
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from .manager import Workspace
from .paths import WorkspacePathError


class PatchValidationError(ValueError):
    """补丁格式、路径或大小不合法。"""


class PatchApplyError(RuntimeError):
    """补丁检查/应用/回滚失败。"""


class PatchState(str, Enum):
    PREPARED = "prepared"
    APPLYING = "applying"
    APPLIED = "applied"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    ARTIFACT_READY = "artifact_ready"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"
    CONFLICT = "conflict"
    FAILED = "failed"


@dataclass(frozen=True)
class PatchSet:
    patch_id: str
    run_id: str
    base_revision: str
    base_commit: str
    diff: str
    digest: str
    files: tuple[str, ...]
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "patch_id": self.patch_id,
            "run_id": self.run_id,
            "base_revision": self.base_revision,
            "base_commit": self.base_commit,
            "patch_sha256": self.digest,
            "files": list(self.files),
            "created_at": self.created_at,
        }


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_file_paths(diff: str) -> tuple[str, ...]:
    """解析 diff 中受影响的路径；Phase 1 只接受修改/新增/删除。"""
    files: set[str] = set()
    seen_diff = False
    for line in diff.splitlines():
        if line.startswith("GIT binary patch") or line.startswith(
            "Binary files "
        ):
            raise PatchValidationError("Phase 1 不支持 binary diff")
        if line.startswith("rename from ") or line.startswith(
            "rename to "
        ):
            raise PatchValidationError("Phase 1 不支持 rename diff")
        if line.startswith("copy from ") or line.startswith("copy to "):
            raise PatchValidationError("Phase 1 不支持 copy diff")
        if not line.startswith("diff --git "):
            continue
        seen_diff = True
        try:
            parts = shlex.split(line[len("diff --git "):])
        except ValueError as exc:
            raise PatchValidationError("diff --git 路径无法解析") from exc
        if len(parts) != 2:
            raise PatchValidationError("diff --git 必须包含两个路径")
        old, new = parts
        old_path = old[2:] if old.startswith("a/") else old
        new_path = new[2:] if new.startswith("b/") else new
        if old_path == "/dev/null":
            path = new_path
        elif new_path == "/dev/null":
            path = old_path
        else:
            if old_path != new_path:
                raise PatchValidationError(
                    "Phase 1 不支持路径重命名 diff"
                )
            path = new_path
        if not path or path == "/dev/null":
            raise PatchValidationError("diff 缺少有效文件路径")
        files.add(path)

    if not seen_diff or not files:
        raise PatchValidationError("diff 中没有可应用的文件修改")
    return tuple(sorted(files))


class PatchTransaction:
    def __init__(
        self,
        workspace: Workspace,
        *,
        max_patch_bytes: int = 512_000,
        max_patch_files: int = 50,
        on_state: Callable[[PatchSet, PatchState, dict[str, Any]], None]
        | None = None,
    ):
        self.workspace = workspace
        self.max_patch_bytes = max_patch_bytes
        self.max_patch_files = max_patch_files
        self.on_state = on_state
        self.current: PatchSet | None = None
        self.current_state: PatchState | None = None
        self.applied_diff_sha256: str | None = None

    # ------------------------------------------------------------- 状态
    def _state(
        self,
        patch: PatchSet,
        state: PatchState,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self.current = patch
        self.current_state = state
        merged = dict(detail or {})
        if self.applied_diff_sha256:
            merged.setdefault(
                "applied_diff_sha256", self.applied_diff_sha256
            )
        if self.on_state is not None:
            self.on_state(patch, state, merged)

    # ------------------------------------------------------------- 准备
    def prepare(self, diff: str) -> PatchSet:
        if not isinstance(diff, str) or not diff.strip():
            raise PatchValidationError("diff 不能为空")
        size = len(diff.encode("utf-8"))
        if size > self.max_patch_bytes:
            raise PatchValidationError(
                f"补丁超过限制：{size} > {self.max_patch_bytes} bytes"
            )
        files = _parse_file_paths(diff)
        if len(files) > self.max_patch_files:
            raise PatchValidationError(
                f"补丁文件数超过限制：{len(files)} > "
                f"{self.max_patch_files}"
            )
        for path in files:
            try:
                self.workspace.policy.resolve_write(path)
            except WorkspacePathError as exc:
                raise PatchValidationError(str(exc)) from exc

        digest = _sha256(diff)
        patch = PatchSet(
            patch_id=digest[:16],
            run_id=self.workspace.run_id,
            base_revision=self.workspace.base_revision,
            base_commit=self.workspace.base_commit,
            diff=diff,
            digest=digest,
            files=files,
        )
        self._state(patch, PatchState.PREPARED)
        return patch

    def _assert_execution_lock(self) -> None:
        lock = getattr(self.workspace, "execution_lock", None)
        if lock is not None:
            lock.assert_held()

    # ------------------------------------------------------------- 应用
    def apply(self, patch: PatchSet | None = None) -> PatchSet:
        self._assert_execution_lock()
        patch = patch or self.current
        if patch is None:
            raise PatchApplyError("没有 PREPARED 的 PatchSet")
        if self.workspace.status() != "":
            raise PatchApplyError(
                "Worktree 不是干净基线，拒绝应用补丁"
            )
        self._state(patch, PatchState.APPLYING)

        handle = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="",
            suffix=".patch",
            delete=False,
        )
        patch_path = Path(handle.name)
        try:
            handle.write(patch.diff)
            handle.flush()
            handle.close()

            apply_flags: list[str] = []
            try:
                self.workspace.git(
                    "apply", "--check", "--whitespace=nowarn",
                    str(patch_path),
                )
            except Exception:
                # Windows/CRLF worktree 下，带少量上下文的 diff 可能被
                # git apply 拒绝；零上下文检查作为受控回退。
                self.workspace.git(
                    "apply", "--check", "--unidiff-zero",
                    "--whitespace=nowarn", str(patch_path),
                )
                apply_flags = ["--unidiff-zero"]
            self.workspace.git(
                "apply", "--index", *apply_flags,
                "--whitespace=nowarn", str(patch_path),
            )
        except Exception as exc:
            try:
                self.rollback(patch, reason="apply failed")
            except Exception:
                pass
            self._state(patch, PatchState.FAILED, {"error": str(exc)})
            raise PatchApplyError(f"补丁应用失败：{exc}") from exc
        finally:
            patch_path.unlink(missing_ok=True)

        try:
            actual_diff = self.capture_diff()
            self.applied_diff_sha256 = _sha256(actual_diff)
            self._state(
                patch,
                PatchState.APPLIED,
                {"applied_diff_sha256": self.applied_diff_sha256},
            )
        except Exception as exc:
            # 应用成功但状态未持久化：状态不确定，立即回滚，禁止盲目重放。
            self.rollback(patch, reason="state persistence failed")
            raise PatchApplyError(
                f"补丁已应用但事务状态无法持久化：{exc}"
            ) from exc
        return patch

    # ------------------------------------------------------------- 验证状态
    def mark(self, state: PatchState, detail: dict[str, Any] | None = None):
        if self.current is None:
            raise PatchApplyError("没有当前 PatchSet")
        self._state(self.current, state, detail)

    # ------------------------------------------------------------- 回滚
    def rollback(
        self,
        patch: PatchSet | None = None,
        *,
        reason: str = "",
    ) -> None:
        self._assert_execution_lock()
        patch = patch or self.current
        if patch is None:
            raise PatchApplyError("没有可回滚的 PatchSet")
        state_error = None
        try:
            self._state(patch, PatchState.ROLLING_BACK, {"reason": reason})
        except Exception as exc:
            state_error = exc
        try:
            self.workspace.git("reset", "--hard", patch.base_commit)
            self.workspace.git("clean", "-fd")
        except Exception as exc:
            try:
                self._state(patch, PatchState.FAILED, {
                    "error": f"rollback failed: {exc}",
                })
            except Exception:
                pass
            raise PatchApplyError(f"补丁回滚失败：{exc}") from exc
        try:
            self._state(patch, PatchState.ROLLED_BACK, {"reason": reason})
        except Exception as exc:
            state_error = state_error or exc
        if state_error is not None:
            raise PatchApplyError(
                f"工作区已回滚，但事务状态无法持久化：{state_error}"
            ) from state_error

    # ------------------------------------------------------------- 交付
    def capture_diff(self) -> str:
        """当前 worktree 相对 base commit 的真实 staged diff。"""
        return self.workspace.diff(staged=True)

    def artifact_ready(self, actual_diff: str) -> None:
        if self.current is None:
            raise PatchApplyError("没有当前 PatchSet")
        self._state(
            self.current,
            PatchState.ARTIFACT_READY,
            {"artifact_sha256": _sha256(actual_diff)},
        )
