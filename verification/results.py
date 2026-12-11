"""结构化测试结果。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TestStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    ERROR = "ERROR"
    TIMEOUT = "TIMEOUT"
    NO_TESTS = "NO_TESTS"
    COLLECTION_ERROR = "COLLECTION_ERROR"
    INFRA = "INFRA"


@dataclass(frozen=True)
class TestRun:
    status: TestStatus
    exit_code: int | None
    test_ids: tuple[str, ...]
    output: str
    duration_seconds: float
    command: tuple[str, ...] = ()
    environment: dict[str, str] = field(default_factory=dict)
    targets: tuple[str, ...] = ()
    failed_test_ids: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return (
            self.status is TestStatus.PASS
            and self.exit_code == 0
            and len(self.test_ids) > 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "passed": self.passed,
            "exit_code": self.exit_code,
            "test_ids": list(self.test_ids),
            "failed_test_ids": list(self.failed_test_ids),
            "test_count": len(self.test_ids),
            "duration_seconds": round(self.duration_seconds, 3),
            "command": list(self.command),
            "environment": dict(self.environment),
            "targets": list(self.targets),
            "output_tail": self.output[-8000:],
        }
