"""Phase 1 workspace isolation and patch transaction primitives."""
from .lock import WorkspaceLock, WorkspaceLockError
from .manager import (
    GitWorkspaceManager,
    Workspace,
    WorkspaceError,
)
from .patch import (
    PatchApplyError,
    PatchSet,
    PatchState,
    PatchTransaction,
    PatchValidationError,
)
from .paths import PathPolicy, WorkspacePathError
from .spec import WorkspaceSpec

__all__ = [
    "GitWorkspaceManager",
    "PatchApplyError",
    "PatchSet",
    "PatchState",
    "PatchTransaction",
    "PatchValidationError",
    "PathPolicy",
    "Workspace",
    "WorkspaceError",
    "WorkspaceLock",
    "WorkspaceLockError",
    "WorkspacePathError",
    "WorkspaceSpec",
]
