"""Evidence Bundle：真实测试、补丁、完整性和执行轨迹。"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from workspace.manager import Workspace
from workspace.patch import PatchSet

from .baseline import BaselineResult, VerificationResult


class EvidenceWriter:
    def __init__(
        self,
        artifacts_root: Path,
        workspace: Workspace,
    ):
        self.root = Path(artifacts_root).resolve()
        self.workspace = workspace
        self.directory = self.root / workspace.run_id
        self.directory.mkdir(parents=True, exist_ok=True)
        self.events: list[dict[str, Any]] = []

    # ------------------------------------------------------------- 基础写
    def _atomic_write(self, name: str, text: str) -> Path:
        path = self.directory / name
        fd, tmp_name = tempfile.mkstemp(
            dir=self.directory, prefix=f".{name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(
                fd, "w", encoding="utf-8", newline=""
            ) as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
        return path

    def _write_json(self, name: str, data: Any) -> Path:
        return self._atomic_write(
            name,
            json.dumps(data, ensure_ascii=False, indent=2),
        )

    def _write_text(self, name: str, text: str) -> Path:
        return self._atomic_write(name, text)

    def record_baseline(self, result: BaselineResult) -> None:
        self._write_json("baseline.json", result.to_dict())
        self._write_text(
            "baseline.log",
            "=== target ===\n"
            + result.target.output
            + "\n=== regression ===\n"
            + (result.regression.output if result.regression else ""),
        )

    def record_patch(self, patch: PatchSet, actual_diff: str) -> None:
        self._write_text("patch.diff", actual_diff)
        self._write_json(
            "patch.json",
            {
                **patch.to_dict(),
                "artifact_sha256": _sha256(actual_diff),
                "actual_diff_bytes": len(
                    actual_diff.encode("utf-8")
                ),
            },
        )

    def record_verification(self, result: VerificationResult) -> None:
        self._write_json("target_tests.json", result.target.to_dict())
        self._write_text("target_tests.log", result.target.output)
        if result.regression is not None:
            self._write_json(
                "regression_tests.json", result.regression.to_dict()
            )
            self._write_text(
                "regression_tests.log", result.regression.output
            )
        if result.hidden is not None:
            self._write_json(
                "hidden_tests.json", result.hidden.to_dict()
            )
            self._write_text("hidden_tests.log", result.hidden.output)
        self._write_json("integrity.json", result.integrity.to_dict())
        self._write_json("verification.json", result.to_dict())

    def record_localization(self, localization: dict[str, Any]) -> None:
        self._write_json("localization.json", localization)
        candidates = localization.get("candidates") or []
        lines = [
            json.dumps({
                "query": localization.get("query"),
                "candidate": candidate,
                "evidence": (
                    (localization.get("evidence") or {}).get(
                        "items", []
                    )
                ),
            }, ensure_ascii=False)
            for candidate in candidates
        ]
        self._write_text(
            "retrieval_trace.jsonl",
            chr(10).join(lines) + (chr(10) if lines else ""),
        )

    def record_index_metadata(
        self,
        metrics: dict[str, Any],
        localization: dict[str, Any] | None = None,
    ) -> None:
        self._write_json("index_metadata.json", {
            "metrics": metrics,
            "workspace_version": (
                localization or {}
            ).get("workspace_version"),
            "unresolved_count": len(
                (localization or {}).get("unresolved", [])
            ),
            "fallback_reason": (
                localization or {}
            ).get("fallback_reason"),
        })

    def record_trajectory(self, events: list[dict[str, Any]]) -> None:
        self.events = events
        path = self.directory / "trajectory.jsonl"
        with path.open("w", encoding="utf-8") as handle:
            for event in events:
                handle.write(
                    json.dumps(event, ensure_ascii=False) + "\n"
                )

    # ------------------------------------------------------------- 终态
    def write_manifest(
        self,
        *,
        run_id: str,
        outcome: str,
        failure_kind: str,
        recovery_decision: str,
        patch: PatchSet | None,
        baseline: BaselineResult | None,
        verification: VerificationResult | None,
        rollback_state: str,
        tool_calls: int,
        duration_seconds: float,
        unverified: list[str] | None = None,
    ) -> dict[str, Any]:
        manifest = {
            "run_id": run_id,
            "repository": str(self.workspace.repo_path),
            "base_commit": self.workspace.base_commit,
            "base_revision": self.workspace.base_revision,
            "worktree": str(self.workspace.worktree_path),
            "patch_id": patch.patch_id if patch else None,
            "patch_sha256": (
                verification.artifact_sha256
                if verification and verification.verified
                else None
            ),
            "input_patch_sha256": patch.digest if patch else None,
            "files": list(patch.files) if patch else [],
            "baseline": baseline.to_dict() if baseline else None,
            "target_tests": (
                verification.target.to_dict() if verification else None
            ),
            "regression_tests": (
                verification.regression.to_dict()
                if verification and verification.regression else None
            ),
            "integrity": (
                verification.integrity.to_dict()
                if verification else None
            ),
            "outcome": outcome,
            "failure_kind": failure_kind,
            "recovery_decision": recovery_decision,
            "verification_level": "limited_trust",
            "unverified": unverified or [
                "pytest 与被测代码同进程运行，无法完全防止测试框架操纵",
                "Docker 不可用时不会执行真实测试",
                "根因解释由模型生成，需人工复核",
            ],
            "tool_calls": tool_calls,
            "duration_seconds": round(duration_seconds, 3),
            "rollback_state": rollback_state,
            "localization": (
                "localization.json"
                if (self.directory / "localization.json").is_file()
                else None
            ),
            "retrieval_trace": (
                "retrieval_trace.jsonl"
                if (self.directory / "retrieval_trace.jsonl").is_file()
                else None
            ),
            "index_metadata": (
                "index_metadata.json"
                if (self.directory / "index_metadata.json").is_file()
                else None
            ),
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._write_json("manifest.json", manifest)
        self._write_report(manifest)
        self.mark_ready(manifest)
        return manifest

    def mark_ready(self, manifest: dict[str, Any]) -> None:
        if not (self.directory / "trajectory.jsonl").is_file():
            self._write_text("trajectory.jsonl", "")
        required = ["manifest.json", "report.md", "trajectory.jsonl"]
        if manifest.get("baseline") is not None:
            required.extend(["baseline.json", "baseline.log"])
        if manifest.get("patch_sha256"):
            required.extend(["patch.diff", "patch.json"])
        if manifest.get("target_tests") is not None:
            required.extend(["target_tests.json", "target_tests.log"])
        if manifest.get("regression_tests") is not None:
            required.extend([
                "regression_tests.json", "regression_tests.log",
            ])
        if manifest.get("integrity") is not None:
            required.append("integrity.json")
        for key in ("localization", "retrieval_trace", "index_metadata"):
            name = manifest.get(key)
            if name:
                required.append(str(name))
        files: dict[str, dict[str, Any]] = {}
        for name in dict.fromkeys(required):
            path = self.directory / name
            if path.is_symlink() or not path.is_file():
                raise RuntimeError(
                    f"Evidence Bundle 缺少文件或为符号链接：{name}"
                )
            data = path.read_bytes()
            files[name] = {
                "size": len(data),
                "sha256": _sha256_bytes(data),
            }
        payload = {
            "run_id": manifest["run_id"],
            "manifest_sha256": _sha256(
                (self.directory / "manifest.json").read_text(
                    encoding="utf-8"
                )
            ),
            "base_commit": manifest.get("base_commit"),
            "patch_sha256": manifest.get("patch_sha256"),
            "files": files,
        }
        self._write_json("READY", payload)

    def is_complete(self) -> bool:
        ready_path = self.directory / "READY"
        manifest_path = self.directory / "manifest.json"
        if not ready_path.is_file() or not manifest_path.is_file():
            return False
        try:
            ready = json.loads(ready_path.read_text(encoding="utf-8"))
            manifest_text = manifest_path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return False
        if ready.get("manifest_sha256") != _sha256(manifest_text):
            return False
        root = self.directory.resolve()
        files = ready.get("files") or {}
        if not isinstance(files, dict) or not files:
            return False
        for name, expected in files.items():
            if (
                not isinstance(name, str)
                or not name
                or Path(name).is_absolute()
                or ".." in Path(name).parts
            ):
                return False
            path = self.directory / name
            if path.is_symlink() or not path.is_file():
                return False
            if not path.resolve().is_relative_to(root):
                return False
            data = path.read_bytes()
            if not isinstance(expected, dict):
                return False
            if expected.get("size") != len(data):
                return False
            if expected.get("sha256") != _sha256_bytes(data):
                return False
        patch_sha = ready.get("patch_sha256")
        if patch_sha:
            patch_path = self.directory / "patch.diff"
            if not patch_path.is_file():
                return False
            if _sha256_bytes(patch_path.read_bytes()) != patch_sha:
                return False
        return True

    def _read_test_run(self, name: str):
        path = self.directory / name
        if not path.is_file():
            return None
        from .results import TestRun, TestStatus
        data = json.loads(path.read_text(encoding="utf-8"))
        return TestRun(
            status=TestStatus(data.get("status", "ERROR")),
            exit_code=data.get("exit_code"),
            test_ids=tuple(data.get("test_ids", ())),
            output=str(data.get("output_tail", "")),
            duration_seconds=float(data.get("duration_seconds", 0)),
            command=tuple(data.get("command", ())),
            environment=dict(data.get("environment", {})),
            targets=tuple(data.get("targets", ())),
            failed_test_ids=tuple(
                data.get("failed_test_ids", ())
            ),
        )

    def read_verification(self):
        path = self.directory / "verification.json"
        if not path.is_file():
            return None
        from .baseline import VerificationResult
        from .integrity import IntegrityReport
        from state.models import FailureKind

        data = json.loads(path.read_text(encoding="utf-8"))
        target = self._read_test_run("target_tests.json")
        if target is None:
            return None
        regression = self._read_test_run("regression_tests.json")
        hidden = self._read_test_run("hidden_tests.json")
        integrity_data = data.get("integrity") or {}
        integrity = IntegrityReport(
            status=integrity_data.get("status", "FAIL"),
            before={},
            after={},
            changed=tuple(integrity_data.get("changed", ())),
            added=tuple(integrity_data.get("added", ())),
            deleted=tuple(integrity_data.get("deleted", ())),
        )
        failure_value = data.get("failure_kind")
        try:
            failure_kind = (
                FailureKind(failure_value) if failure_value else None
            )
        except ValueError:
            failure_kind = None
        patch_path = self.directory / "patch.diff"
        actual_diff = (
            patch_path.read_text(encoding="utf-8")
            if patch_path.is_file() else ""
        )
        return VerificationResult(
            verified=bool(data.get("verified")),
            target=target,
            regression=regression,
            hidden=hidden,
            integrity=integrity,
            actual_diff=actual_diff,
            failure_kind=failure_kind,
            message=str(data.get("message", "")),
            target_ids_match=bool(data.get("target_ids_match")),
            target_ids_before=tuple(data.get("target_ids_before", ())),
            target_ids_after=tuple(data.get("target_ids_after", ())),
            artifact_sha256=str(data.get("artifact_sha256", "")),
        )

    def read_patch(self):
        path = self.directory / "patch.json"
        patch_path = self.directory / "patch.diff"
        if not path.is_file() or not patch_path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        diff = patch_path.read_text(encoding="utf-8")
        return PatchSet(
            patch_id=str(data.get("patch_id", "")),
            run_id=str(data.get("run_id", "")),
            base_revision=str(data.get("base_revision", "")),
            base_commit=str(data.get("base_commit", "")),
            diff=diff,
            digest=str(data.get("patch_sha256", _sha256(diff))),
            files=tuple(data.get("files", ())),
        )

    def finalize_from_persisted(
        self,
        *,
        run_id: str,
        outcome: str | None = None,
        failure_kind: str = "none",
        recovery_decision: str = "none",
        rollback_state: str = "artifact_ready",
        tool_calls: int = 0,
        duration_seconds: float = 0.0,
    ) -> dict[str, Any] | None:
        if self.is_complete():
            return self.read_manifest()
        manifest = self.read_manifest()
        if manifest is not None:
            try:
                self.mark_ready(manifest)
            except Exception:
                pass
            if self.is_complete():
                return manifest
        verification = self.read_verification()
        patch = self.read_patch()
        baseline = self.read_baseline()
        if verification is None or patch is None:
            return None
        if verification.artifact_sha256:
            if _sha256_bytes(patch.diff.encode("utf-8")) != (
                verification.artifact_sha256
            ):
                return None
        return self.write_manifest(
            run_id=run_id,
            outcome=outcome or (
                "repaired" if verification.verified else "repair_failed"
            ),
            failure_kind=failure_kind,
            recovery_decision=recovery_decision,
            patch=patch,
            baseline=baseline,
            verification=verification,
            rollback_state=rollback_state,
            tool_calls=tool_calls,
            duration_seconds=duration_seconds,
        )

    def read_manifest(self) -> dict[str, Any] | None:
        path = self.directory / "manifest.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _write_report(self, manifest: dict[str, Any]) -> None:
        patch = manifest.get("patch_id") or "无"
        target = manifest.get("target_tests") or {}
        regression = manifest.get("regression_tests") or {}
        lines = [
            f"# RepoMedic Run {manifest['run_id']}",
            "",
            f"- Repository: `{manifest['repository']}`",
            f"- Base commit: `{manifest['base_commit']}`",
            f"- Patch: `{patch}`",
            f"- Outcome: `{manifest['outcome']}`",
            f"- Failure kind: `{manifest['failure_kind']}`",
            f"- Verification level: `{manifest['verification_level']}`",
            "",
            "## Test evidence",
            f"- Baseline reproduced: "
            f"`{(manifest.get('baseline') or {}).get('reproduced')}`",
            f"- Target: `{target.get('status')}` "
            f"(exit `{target.get('exit_code')}`)",
            f"- Regression: `{regression.get('status')}`",
            "",
            "## Verification boundary",
            *[f"- {item}" for item in manifest["unverified"]],
        ]
        self._write_text("report.md", "\n".join(lines) + "\n")

    def read_baseline(self) -> BaselineResult | None:
        path = self.directory / "baseline.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        # 只恢复可供 Resume 判断的最小字段；完整 TestRun 保留在 JSON。
        from .baseline import BaselineResult
        from .integrity import IntegrityReport
        from .results import TestRun, TestStatus
        from state.models import FailureKind

        def run(value):
            if not isinstance(value, dict):
                return None
            return TestRun(
                status=TestStatus(value.get("status", "ERROR")),
                exit_code=value.get("exit_code"),
                test_ids=tuple(value.get("test_ids", ())),
                output=value.get("output_tail", ""),
                duration_seconds=float(
                    value.get("duration_seconds", 0)
                ),
                targets=tuple(value.get("targets", ())),
            )

        target = run(data.get("target"))
        if target is None:
            return None
        integrity = IntegrityReport(
            status=(data.get("integrity") or {}).get(
                "status", "PASS"
            ),
            before={},
            after={},
        )
        failure_value = data.get("failure_kind")
        try:
            failure_kind = (
                FailureKind(failure_value) if failure_value else None
            )
        except ValueError:
            failure_kind = None
        return BaselineResult(
            ok=bool(data.get("ok")),
            reproduced=bool(data.get("reproduced")),
            target=target,
            regression=run(data.get("regression")),
            integrity=integrity,
            failure_kind=failure_kind,
            message=str(data.get("message", "")),
            target_ids_before=tuple(
                data.get("target_ids_before", ())
            ),
        )


def _sha256(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _sha256_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()
