"""工作区路径边界、敏感文件与测试文件保护。"""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path
from typing import Iterable


class WorkspacePathError(ValueError):
    """路径越界、符号链接逃逸或访问敏感文件。"""


DEFAULT_IGNORED_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "dist",
    "build",
    "target",
    ".idea",
    ".vscode",
    "site-packages",
})

# 默认保护测试收集相关文件；用户可以通过 protected_paths 追加。
DEFAULT_PROTECTED_PATTERNS = (
    "test",
    "tests",
    "testing",
    "test/",
    "tests/",
    "testing/",
    "test_*.py",
    "*_test.py",
    "conftest.py",
    "pytest.ini",
    "tox.ini",
    "noxfile.py",
    "setup.cfg",
    "pyproject.toml",
    "requirements*.txt",
    ".github/",
    ".gitlab-ci.yml",
)

SECRET_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.crt",
    "*.der",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "credentials",
    "credentials.*",
    "secrets",
    "secrets.*",
    "*.kdbx",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".aws/",
    ".ssh/",
)


def _posix(value: str | Path) -> str:
    text = str(value).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.strip("/")


def _matches(rel: str, pattern: str) -> bool:
    rel = rel.strip("/")
    raw = pattern.strip()
    if not raw or raw == ".":
        return True
    if raw.endswith("/"):
        prefix = raw.rstrip("/")
        return rel == prefix or rel.startswith(prefix + "/")
    pattern = raw.strip("/")
    return fnmatch.fnmatch(rel, pattern) or rel == pattern


class PathPolicy:
    """把“相对路径”解析为工作区内可安全访问的绝对路径。"""

    def __init__(
        self,
        root: Path,
        *,
        allowed_read_paths: Iterable[str] = (".",),
        allowed_write_paths: Iterable[str] = (".",),
        protected_paths: Iterable[str] = (),
    ):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise WorkspacePathError(f"工作区不是目录：{self.root}")
        self.allowed_read = tuple(allowed_read_paths)
        self.allowed_write = tuple(allowed_write_paths)
        self.protected = (
            DEFAULT_PROTECTED_PATTERNS + tuple(protected_paths)
        )

    # ------------------------------------------------------------- 基础判断
    def _relative(self, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise WorkspacePathError("路径必须是非空字符串")
        raw = value.replace("\\", "/")
        path = Path(raw)
        if path.is_absolute() or path.drive:
            raise WorkspacePathError(f"禁止绝对路径：{value}")
        parts = [part for part in path.parts if part not in {"", "."}]
        if any(part == ".." for part in parts):
            raise WorkspacePathError(f"禁止路径穿越：{value}")
        rel = "/".join(parts)
        return rel

    def _under_allowed(
        self,
        rel: str,
        allowed: Iterable[str],
    ) -> bool:
        if not rel:
            return True
        return any(_matches(rel, pattern) for pattern in allowed)

    def is_protected(self, rel: str) -> bool:
        rel = _posix(rel)
        return any(_matches(rel, pattern) for pattern in self.protected)

    def is_secret(self, rel: str) -> bool:
        rel = _posix(rel)
        parts = [part for part in rel.split("/") if part]
        for part in parts:
            if any(
                fnmatch.fnmatch(part, pattern.strip("/"))
                for pattern in SECRET_PATTERNS
            ):
                return True
        return any(
            _matches(rel, pattern)
            for pattern in SECRET_PATTERNS
            if "/" in pattern
        )

    def is_ignored(self, rel: str) -> bool:
        rel = _posix(rel)
        parts = [part for part in rel.split("/") if part]
        return any(part in DEFAULT_IGNORED_DIRS for part in parts)

    # ------------------------------------------------------------- 符号链接
    def _reject_symlink_components(self, rel: str) -> None:
        current = self.root
        for part in Path(rel).parts:
            current = current / part
            if current.exists() or current.is_symlink():
                if current.is_symlink():
                    raise WorkspacePathError(
                        f"禁止访问符号链接：{rel}"
                    )

    def _absolute(self, rel: str) -> Path:
        target = self.root / Path(rel)
        # 不调用 resolve()，避免符号链接被静默跟随。
        if not target == self.root and not target.is_relative_to(self.root):
            raise WorkspacePathError(f"路径越界：{rel}")
        self._reject_symlink_components(rel)
        return target

    # ------------------------------------------------------------- 解析入口
    def resolve_read(self, value: str) -> Path:
        rel = self._relative(value)
        if not rel:
            return self.root
        if self.is_ignored(rel):
            raise WorkspacePathError(f"禁止读取忽略目录：{value}")
        if self.is_secret(rel):
            raise WorkspacePathError(f"禁止读取敏感文件：{value}")
        if not self._under_allowed(rel, self.allowed_read):
            raise WorkspacePathError(f"路径不在允许读取范围：{value}")
        return self._absolute(rel)

    def resolve_write(self, value: str) -> Path:
        rel = self._relative(value)
        if not rel:
            raise WorkspacePathError("不能把工作区根目录作为写入目标")
        if self.is_ignored(rel):
            raise WorkspacePathError(f"禁止写入忽略目录：{value}")
        if self.is_secret(rel):
            raise WorkspacePathError(f"禁止写入敏感文件：{value}")
        if self.is_protected(rel):
            raise WorkspacePathError(f"禁止修改受保护文件：{value}")
        if not self._under_allowed(rel, self.allowed_write):
            raise WorkspacePathError(f"路径不在允许写入范围：{value}")
        return self._absolute(rel)

    def relative(self, path: Path) -> str:
        try:
            return path.resolve(strict=False).relative_to(
                self.root
            ).as_posix()
        except ValueError as exc:
            raise WorkspacePathError(f"路径不在工作区：{path}") from exc

    @staticmethod
    def is_normcase_relative(root: Path, candidate: Path) -> bool:
        root_text = os.path.normcase(str(root.resolve()))
        candidate_text = os.path.normcase(str(candidate.resolve()))
        return candidate_text == root_text or candidate_text.startswith(
            root_text + os.sep
        )
