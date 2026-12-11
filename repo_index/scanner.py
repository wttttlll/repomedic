"""Workspace Python file scanner; never imports/executes repository code."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from workspace.manager import Workspace
from workspace.paths import WorkspacePathError


@dataclass(frozen=True)
class ScannedFile:
    relative_path: str
    absolute_path: Path
    content_hash: str
    size: int
    source: str


@dataclass(frozen=True)
class ScanResult:
    files: tuple[ScannedFile, ...]
    skipped: tuple[str, ...]
    warnings: tuple[str, ...]
    workspace_version: str
    total_bytes: int


def _sha256(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _git_python_files(root: Path) -> list[str]:
    try:
        result = subprocess.run(
            [
                "git", "-C", str(root),
                "ls-files", "--cached", "--others",
                "--exclude-standard", "--", "*.py",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        if result.returncode == 0:
            return [
                line.strip() for line in result.stdout.splitlines()
                if line.strip()
            ]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return []


def scan_workspace(
    workspace: Workspace,
    *,
    max_files: int = 3000,
    max_file_bytes: int = 512 * 1024,
    max_total_bytes: int = 80 * 1024 * 1024,
) -> ScanResult:
    root = workspace.worktree_path
    policy = workspace.policy
    candidates = _git_python_files(root)
    if not candidates:
        candidates = [
            path.relative_to(root).as_posix()
            for path in root.rglob("*.py")
            if path.is_file()
        ]

    files: list[ScannedFile] = []
    skipped: list[str] = []
    warnings: list[str] = []
    total = 0
    for rel in sorted(dict.fromkeys(candidates)):
        if len(files) >= max_files:
            warnings.append(f"达到最大文件数 {max_files}")
            break
        try:
            target = policy.resolve_read(rel)
        except WorkspacePathError as exc:
            skipped.append(f"{rel}: {exc}")
            continue
        if not target.is_file() or target.is_symlink():
            skipped.append(f"{rel}: 不是普通文件")
            continue
        size = target.stat().st_size
        if size > max_file_bytes:
            skipped.append(f"{rel}: 超过单文件大小限制")
            continue
        if total + size > max_total_bytes:
            warnings.append(f"达到总扫描预算 {max_total_bytes}")
            break
        try:
            data = target.read_bytes()
            text = data.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            skipped.append(f"{rel}: {exc}")
            continue
        total += size
        files.append(ScannedFile(
            relative_path=rel.replace("\\", "/"),
            absolute_path=target,
            content_hash=_sha256(data),
            size=size,
            source=text,
        ))

    version = _version(files, workspace)
    return ScanResult(
        files=tuple(files),
        skipped=tuple(skipped),
        warnings=tuple(warnings),
        workspace_version=version,
        total_bytes=total,
    )


def _version(files: list[ScannedFile], workspace: Workspace) -> str:
    parts = [workspace.base_commit]
    for file in files:
        parts.append(f"{file.relative_path}:{file.content_hash}")
    return _sha256("\0".join(parts).encode("utf-8"))
