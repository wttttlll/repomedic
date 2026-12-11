"""跨进程工作区独占锁。

数据库 fencing token 只能保护参与校验的数据库写入；本锁用于阻止旧执行者
在失去 Lease 后继续对本 Run 的 Worktree 执行 git apply / 写文件等操作。
锁是操作系统级非阻塞锁：进程崩溃后由 OS 释放。
"""
from __future__ import annotations

import os
from pathlib import Path

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


class WorkspaceLockError(RuntimeError):
    """无法获取或已失去工作区独占锁。"""


class WorkspaceLock:
    def __init__(self, path: Path, owner_id: str):
        self.path = Path(path)
        self.owner_id = owner_id
        self._file = None
        self._locked = False

    @classmethod
    def for_workspace(cls, worktree: Path, run_id: str, owner_id: str):
        return cls(
            Path(worktree).parent / f".repomedic-{run_id}.lock",
            owner_id,
        )

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._file = self.path.open("a+b")
            self._file.seek(0)
            if self._file.read(1) == b"":
                self._file.write(b"0")
                self._file.flush()
            self._file.seek(0)
            if msvcrt is not None:
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            elif fcntl is not None:
                fcntl.flock(
                    self._file.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
            else:  # pragma: no cover
                raise WorkspaceLockError("当前平台没有可用的文件锁")
            self._locked = True
        except OSError as exc:
            self.close()
            raise WorkspaceLockError(
                f"工作区已被其他执行者占用：{exc}"
            ) from exc

    def assert_held(self) -> None:
        if not self._locked or self._file is None:
            raise WorkspaceLockError("当前执行者不持有工作区锁")

    def close(self) -> None:
        if self._file is None:
            return
        try:
            if self._locked:
                self._file.seek(0)
                if msvcrt is not None:
                    msvcrt.locking(
                        self._file.fileno(), msvcrt.LK_UNLCK, 1
                    )
                elif fcntl is not None:
                    fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._file.close()
            self._file = None
            self._locked = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
