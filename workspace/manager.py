"""Git Worktree 生命周期管理。

只创建和管理本次 Run 拥有的 detached worktree；不 stash/reset/checkout
用户分支，不修改用户工作区文件。Worktree 是代码隔离，不是安全沙箱。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .paths import PathPolicy
from .spec import WorkspaceSpec


class WorkspaceError(RuntimeError):
    """无法创建、验证或清理工作区。"""


def _git_env() -> dict[str, str]:
    # 不把宿主机凭证/代理注入 Git 子进程。
    allow = {
        "PATH", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE",
        "TEMP", "TMP", "LANG", "LC_ALL",
    }
    return {key: value for key, value in os.environ.items() if key in allow}


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd is not None else None,
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError(f"Git 执行失败：{exc}") from exc


def _git_ok(args: list[str], *, cwd: Path | None = None) -> str:
    result = _run_git(args, cwd=cwd)
    if result.returncode != 0:
        raise WorkspaceError(
            f"Git 命令失败（{' '.join(args)}）："
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout.strip()


@dataclass
class Workspace:
    run_id: str
    repo_path: Path
    base_revision: str
    base_commit: str
    worktree_path: Path
    spec: WorkspaceSpec
    policy: PathPolicy
    dirty_user_tree: bool
    user_status_before: str
    execution_lock: Any = None
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "repo_path": str(self.repo_path),
            "base_revision": self.base_revision,
            "base_commit": self.base_commit,
            "worktree_path": str(self.worktree_path),
            "target_tests": list(self.spec.target_tests),
            "regression_tests": list(self.spec.regression_tests),
            "test_image": self.spec.test_image,
            "test_timeout": self.spec.test_timeout,
            "max_patch_bytes": self.spec.max_patch_bytes,
            "max_patch_files": self.spec.max_patch_files,
            "allowed_read_paths": list(self.spec.allowed_read_paths),
            "allowed_write_paths": list(self.spec.allowed_write_paths),
            "protected_paths": list(self.spec.protected_paths),
            "worktree_root": (
                str(self.worktree_path.parent)
            ),
            "hidden_tests_path": (
                str(self.spec.hidden_tests_path)
                if self.spec.hidden_tests_path else None
            ),
            "dirty_user_tree": self.dirty_user_tree,
            "created_at": self.created_at,
        }

    def git(self, *args: str, timeout: float = 60.0) -> str:
        return _git_ok(list(args), cwd=self.worktree_path)

    def diff(self, *, staged: bool = True) -> str:
        args = ["diff", "--binary", "--find-renames"]
        if staged:
            args.append("--cached")
        return self.git(*args, timeout=60)

    def status(self) -> str:
        return self.git("status", "--porcelain=v1", "--untracked-files=all")

    def is_clean(self) -> bool:
        return self.status() == ""


class GitWorkspaceManager:
    def __init__(
        self,
        *,
        worktree_root: Path | None = None,
        artifacts_root: Path | None = None,
    ):
        self.worktree_root = (
            Path(worktree_root).resolve()
            if worktree_root is not None
            else None
        )
        self.artifacts_root = (
            Path(artifacts_root).resolve()
            if artifacts_root is not None
            else None
        )

    # ------------------------------------------------------------- 创建/恢复
    def create(self, spec: WorkspaceSpec, run_id: str) -> Workspace:
        spec.validate()
        self._validate_run_id(run_id)
        repo = spec.repo_path.expanduser().resolve(strict=True)
        if repo.is_symlink() or not repo.is_dir():
            raise WorkspaceError("目标仓库必须是普通目录")
        top = Path(
            _git_ok(["rev-parse", "--show-toplevel"], cwd=repo)
        ).resolve()
        if top != repo:
            raise WorkspaceError(
                f"repo_path 必须是 Git 仓库根目录；实际根目录：{top}"
            )
        commit = _git_ok(
            ["rev-parse", "--verify", f"{spec.base_revision}^{{commit}}"],
            cwd=repo,
        )
        status = _git_ok(
            ["status", "--porcelain=v1", "--untracked-files=all"],
            cwd=repo,
        )
        dirty = bool(status.strip())
        if dirty:
            print(
                "[Workspace] 用户仓库存在未提交修改；修复基线使用 "
                f"{spec.base_revision} ({commit[:12]})，不会带入未提交内容。"
            )

        root = self._worktree_root(spec, repo)
        root.mkdir(parents=True, exist_ok=True)
        worktree = (root / run_id).resolve()
        if worktree.exists():
            raise WorkspaceError(f"工作区已存在：{worktree}")
        if worktree.is_relative_to(repo):
            raise WorkspaceError(
                "工作区不能位于用户仓库内部，避免污染用户工作区"
            )

        result = _run_git(
            [
                "-c", "core.autocrlf=false",
                "-c", "core.eol=lf",
                "worktree", "add", "--detach", str(worktree), commit,
            ],
            cwd=repo,
            timeout=120,
        )
        if result.returncode != 0:
            shutil.rmtree(worktree, ignore_errors=True)
            raise WorkspaceError(
                "无法创建 Git Worktree："
                + (result.stderr.strip() or result.stdout.strip())
            )

        policy = PathPolicy(
            worktree,
            allowed_read_paths=spec.allowed_read_paths,
            allowed_write_paths=spec.allowed_write_paths,
            protected_paths=spec.protected_paths,
        )
        workspace = Workspace(
            run_id=run_id,
            repo_path=repo,
            base_revision=spec.base_revision,
            base_commit=commit,
            worktree_path=worktree,
            spec=spec,
            policy=policy,
            dirty_user_tree=dirty,
            user_status_before=status,
        )
        self._write_metadata(workspace)
        return workspace

    def open_from_state(self, data: dict[str, Any]) -> Workspace:
        """Resume 时重新打开原 Run 的 Worktree，并校验 base commit。"""
        try:
            run_id = str(data["run_id"])
            repo = Path(data["repo_path"]).resolve(strict=True)
            worktree = Path(data["worktree_path"]).resolve(strict=True)
            base_commit = str(data["base_commit"])
            base_revision = str(data.get("base_revision", base_commit))
        except (KeyError, TypeError, OSError) as exc:
            raise WorkspaceError(
                f"Workspace 状态损坏或工作区不存在：{exc}"
            ) from exc

        if not worktree.is_dir():
            raise WorkspaceError(f"Worktree 不存在：{worktree}")
        current = _git_ok(["rev-parse", "HEAD"], cwd=worktree)
        if current != base_commit:
            raise WorkspaceError(
                "Worktree HEAD 与持久化 base_commit 不一致，"
                "拒绝自动 Resume"
            )
        spec = WorkspaceSpec(
            repo_path=repo,
            base_revision=base_revision,
            target_tests=tuple(data.get("target_tests", ())),
            regression_tests=tuple(data.get("regression_tests", ())),
            allowed_read_paths=tuple(
                data.get("allowed_read_paths", (".",))
            ),
            allowed_write_paths=tuple(
                data.get("allowed_write_paths", (".",))
            ),
            protected_paths=tuple(data.get("protected_paths", ())),
            test_image=str(data.get("test_image", "repomedic-pytest:3.12")),
            test_timeout=float(data.get("test_timeout", 120.0)),
            max_patch_bytes=int(data.get("max_patch_bytes", 512_000)),
            max_patch_files=int(data.get("max_patch_files", 50)),
            hidden_tests_path=(
                Path(data["hidden_tests_path"])
                if data.get("hidden_tests_path") else None
            ),
            worktree_root=worktree.parent,
        )
        policy = PathPolicy(
            worktree,
            allowed_read_paths=spec.allowed_read_paths,
            allowed_write_paths=spec.allowed_write_paths,
            protected_paths=spec.protected_paths,
        )
        return Workspace(
            run_id=run_id,
            repo_path=repo,
            base_revision=base_revision,
            base_commit=base_commit,
            worktree_path=worktree,
            spec=spec,
            policy=policy,
            dirty_user_tree=bool(data.get("dirty_user_tree", False)),
            user_status_before="",
            created_at=str(data.get("created_at", "")),
        )

    # ------------------------------------------------------------- 清理
    def cleanup(self, workspace: Workspace) -> None:
        """只删除本次 Run 拥有的 worktree；不触碰用户仓库文件。"""
        worktree = workspace.worktree_path.resolve(strict=False)
        if workspace.spec.worktree_root is not None:
            root = Path(workspace.spec.worktree_root).resolve()
        else:
            root = (
                self._default_worktree_root(workspace.repo_path)
                if self.worktree_root is None
                else self.worktree_root
            )
        if not worktree.is_relative_to(root):
            raise WorkspaceError("拒绝清理不在工作区根目录下的路径")
        if worktree.name != workspace.run_id:
            raise WorkspaceError("拒绝清理不属于当前 Run 的工作区")
        result = _run_git(
            ["worktree", "remove", "--force", str(worktree)],
            cwd=workspace.repo_path,
            timeout=120,
        )
        if result.returncode != 0:
            raise WorkspaceError(
                "无法清理 Worktree："
                + (result.stderr.strip() or result.stdout.strip())
            )
        _run_git(
            ["worktree", "prune"],
            cwd=workspace.repo_path,
            timeout=60,
        )

    # ------------------------------------------------------------- 内部
    def _write_metadata(self, workspace: Workspace) -> None:
        root = self.artifacts_root
        if root is None:
            return
        folder = root / workspace.run_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "workspace.json").write_text(
            json.dumps(workspace.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _default_worktree_root(self, repo: Path) -> Path:
        if self.worktree_root is not None:
            return self.worktree_root
        # 默认放在系统临时目录，避免把 worktree 放进目标仓库。
        base = Path(tempfile.gettempdir()) / "repomedic-worktrees"
        return base.resolve()

    def _worktree_root(self, spec: WorkspaceSpec, repo: Path) -> Path:
        if spec.worktree_root is not None:
            root = Path(spec.worktree_root).resolve()
        elif self.worktree_root is not None:
            root = self.worktree_root
        else:
            root = self._default_worktree_root(repo)
        if root.is_relative_to(repo):
            raise WorkspaceError(
                "worktree_root 不能位于目标仓库内部"
            )
        return root

    @staticmethod
    def _validate_run_id(run_id: str) -> None:
        import re
        if (
            not isinstance(run_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_id)
        ):
            raise WorkspaceError("run_id 含不安全字符")

    # ------------------------------------------------------------- 生命周期
    def list_workspaces(self, artifacts_root: Path | None = None) -> list[dict]:
        """列出由本工具记录的工作区元数据（不执行清理）。"""
        root = Path(
            artifacts_root
            if artifacts_root is not None
            else (self.artifacts_root or (self._default_worktree_root(Path.cwd())))
        ).resolve()
        if not root.is_dir():
            return []
        result = []
        for path in sorted(root.glob("*/workspace.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            worktree = Path(str(data.get("worktree_path", "")))
            data["worktree_exists"] = worktree.is_dir()
            result.append(data)
        return result

    def cleanup_if_owned(
        self,
        workspace: Workspace,
        *,
        active_run_ids: set[str] | None = None,
        allow_failed_scene: bool = True,
    ) -> bool:
        """只清理非活跃且所有权可验证的 Worktree。"""
        active = active_run_ids or set()
        if workspace.run_id in active:
            raise WorkspaceError("拒绝清理活跃 Run 的 Worktree")
        if not workspace.worktree_path.is_dir():
            return False
        if not allow_failed_scene:
            raise WorkspaceError("按策略保留失败现场")
        self.cleanup(workspace)
        return True
