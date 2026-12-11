"""测试文件与验证配置完整性。"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from workspace.paths import PathPolicy


@dataclass(frozen=True)
class IntegrityReport:
    status: str
    before: dict[str, str]
    after: dict[str, str]
    changed: tuple[str, ...] = ()
    added: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.status == "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "changed": list(self.changed),
            "added": list(self.added),
            "deleted": list(self.deleted),
            "protected_file_count": len(self.before),
        }


@dataclass
class ProtectedFiles:
    policy: PathPolicy
    hashes: dict[str, str] = field(default_factory=dict)

    def snapshot(self) -> dict[str, str]:
        hashes: dict[str, str] = {}
        root = self.policy.root
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                rel = path.relative_to(root).as_posix()
            except ValueError:
                continue
            if self.policy.is_ignored(rel):
                continue
            if not self.policy.is_protected(rel):
                continue
            try:
                hashes[rel] = hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
            except OSError:
                continue
        self.hashes = hashes
        return hashes

    def verify(self) -> IntegrityReport:
        before = dict(self.hashes)
        after = self.snapshot()
        changed = tuple(
            sorted(
                rel for rel in before.keys() & after.keys()
                if before[rel] != after[rel]
            )
        )
        added = tuple(sorted(after.keys() - before.keys()))
        deleted = tuple(sorted(before.keys() - after.keys()))
        status = (
            "PASS"
            if not changed and not added and not deleted
            else "FAIL"
        )
        return IntegrityReport(
            status=status,
            before=before,
            after=after,
            changed=changed,
            added=added,
            deleted=deleted,
        )
