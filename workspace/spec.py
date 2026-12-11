"""WorkspaceSpec：一个 Run 的目标仓库、测试配置和路径边界。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class WorkspaceSpec:
    """描述本次修复的目标仓库和隔离工作区配置。

    默认从 base_revision 创建 detached worktree；用户未提交修改不会被
    带入工作区，也不会被 stash/reset/checkout。
    """

    repo_path: Path
    base_revision: str = "HEAD"
    target_tests: tuple[str, ...] = ()
    regression_tests: tuple[str, ...] = ()
    allowed_read_paths: tuple[str, ...] = (".",)
    allowed_write_paths: tuple[str, ...] = (".",)
    protected_paths: tuple[str, ...] = ()
    worktree_root: Path | None = None
    artifacts_root: Path | None = None
    test_image: str = "repomedic-pytest:3.12"
    test_timeout: float = 120.0
    max_patch_bytes: int = 512_000
    max_patch_files: int = 50
    keep_worktree: bool = True
    hidden_tests_path: Path | None = None
    metadata: dict = field(default_factory=dict)

    def validate(self, *, require_tests: bool = True) -> None:
        if not isinstance(self.repo_path, Path):
            raise ValueError("repo_path 必须是 Path")
        if not self.repo_path.is_dir():
            raise ValueError(f"目标仓库目录不存在：{self.repo_path}")
        if self.base_revision.strip() == "":
            raise ValueError("base_revision 不能为空")
        if require_tests and not self.target_tests:
            raise ValueError("必须至少指定一个 target_test")
        if self.test_timeout <= 0:
            raise ValueError("test_timeout 必须大于 0")
        if self.max_patch_bytes <= 0 or self.max_patch_files <= 0:
            raise ValueError("补丁大小/文件数限制必须为正数")
        for value in (*self.target_tests, *self.regression_tests):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("测试标识必须是非空字符串")
            if value.startswith("-"):
                raise ValueError("测试标识不能以 - 开头，禁止注入 pytest 选项")
        for value in (
            *self.allowed_read_paths,
            *self.allowed_write_paths,
            *self.protected_paths,
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("路径规则必须是非空字符串")
