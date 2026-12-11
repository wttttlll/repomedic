"""测试执行器：生产默认 Docker，本地子进程仅用于可信 fixture/测试。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Protocol

from workspace.manager import Workspace

from .results import TestRun, TestStatus


class TestExecutor(Protocol):
    def run(
        self,
        workspace: Workspace,
        targets: tuple[str, ...],
        *,
        timeout: float,
    ) -> TestRun: ...


def _validate_targets(targets: tuple[str, ...]) -> None:
    if not targets:
        raise ValueError("测试目标不能为空")
    for target in targets:
        if not isinstance(target, str) or not target.strip():
            raise ValueError("测试目标必须是非空字符串")
        if target.startswith("-"):
            raise ValueError("测试目标不能是 pytest 选项")


def _safe_env() -> dict[str, str]:
    allowed = {
        "PATH", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE",
        "TEMP", "TMP", "LANG", "LC_ALL", "PYTHONIOENCODING",
    }
    return {
        key: value for key, value in os.environ.items()
        if key in allowed
    }


def _junit_results(
    path: Path,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if not path.is_file():
        return (), ()
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return (), ()
    ids = []
    failed = []
    for case in root.iter("testcase"):
        file_name = case.attrib.get("file", "")
        class_name = case.attrib.get("classname", "")
        name = case.attrib.get("name", "")
        prefix = file_name or class_name.replace(".", "/")
        test_id = f"{prefix}::{name}" if prefix else name
        if test_id:
            ids.append(test_id)
        if any(
            child.tag in {"failure", "error"}
            for child in list(case)
        ):
            failed.append(test_id)
    return tuple(ids), tuple(failed)


def _classify(
    exit_code: int | None,
    test_ids: tuple[str, ...],
    *,
    timed_out: bool = False,
    infra: str | None = None,
) -> TestStatus:
    if infra is not None:
        return TestStatus.INFRA
    if timed_out or exit_code is None:
        return TestStatus.TIMEOUT
    if exit_code in {2, 3, 4}:
        return TestStatus.COLLECTION_ERROR
    if exit_code == 5 or not test_ids:
        return TestStatus.NO_TESTS
    if exit_code == 0:
        return TestStatus.PASS
    if exit_code == 1:
        return TestStatus.FAIL
    return TestStatus.ERROR


def _tail(text: str, limit: int = 200_000) -> str:
    return text if len(text) <= limit else text[-limit:]


class LocalSubprocessExecutor:
    """可信 fixture/单元测试使用；生产 CLI 不使用。

    运行在宿主机，因此不得用于不可信用户仓库。生产路径必须使用
    DockerPytestExecutor，Docker 不可用时返回 INFRA。
    """

    def __init__(self, *, python: str | None = None):
        self.python = python or sys.executable
        self.name = "local-subprocess"

    def run(
        self,
        workspace: Workspace,
        targets: tuple[str, ...],
        *,
        timeout: float,
    ) -> TestRun:
        _validate_targets(targets)
        results = Path(tempfile.mkdtemp(prefix="repomedic-junit-"))
        xml_path = results / "result.xml"
        command = [
            self.python, "-m", "pytest", "-q",
            "-p", "no:cacheprovider", "--tb=long",
            f"--junitxml={xml_path}",
            *targets,
        ]
        started = time.perf_counter()
        timed_out = False
        env = _safe_env()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            proc = subprocess.run(
                command,
                cwd=str(workspace.worktree_path),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
            code = proc.returncode
            output = proc.stdout
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            code = None
            output = (exc.stdout or "") + "\n[测试执行超时]"
        except OSError as exc:
            shutil.rmtree(results, ignore_errors=True)
            return TestRun(
                status=TestStatus.INFRA,
                exit_code=None,
                test_ids=(),
                output=f"无法启动测试执行器：{exc}",
                duration_seconds=time.perf_counter() - started,
                command=tuple(command),
                environment={"executor": self.name},
                targets=targets,
            )

        ids, failed_ids = _junit_results(xml_path)
        shutil.rmtree(results, ignore_errors=True)
        status = _classify(code, ids, timed_out=timed_out)
        return TestRun(
            status=status,
            exit_code=code,
            test_ids=ids,
            failed_test_ids=failed_ids,
            output=_tail(output),
            duration_seconds=time.perf_counter() - started,
            command=tuple(command),
            environment={"executor": self.name, "python": self.python},
            targets=targets,
        )


class DockerPytestExecutor:
    """在只读 Docker 容器中运行 pytest；Docker 不可用时 fail-closed。"""

    def __init__(
        self,
        *,
        image: str = "repomedic-pytest:3.12",
        docker_bin: str | None = None,
    ):
        self.image = image
        self.docker_bin = docker_bin or shutil.which("docker")
        self.name = "docker-pytest"

    def run(
        self,
        workspace: Workspace,
        targets: tuple[str, ...],
        *,
        timeout: float,
    ) -> TestRun:
        _validate_targets(targets)
        started = time.perf_counter()
        if not self.docker_bin:
            return self._infra("找不到 docker 命令", started, targets)
        if not 1 <= timeout <= 600:
            return self._infra("timeout 必须在 1..600 秒", started, targets)

        results = Path(tempfile.mkdtemp(prefix="repomedic-results-"))
        xml_path = results / "result.xml"
        name = "repomedic-test-" + workspace.run_id[:12]
        command = [
            self.docker_bin, "run", "--rm", "--name", name,
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--pids-limit=256",
            "--memory=512m",
            "--cpus=1.0",
            "--ulimit=nofile=256:256",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
            "--mount",
            f"type=bind,src={workspace.worktree_path},"
            "dst=/workspace,readonly",
            "--mount",
            f"type=bind,src={results},dst=/results",
            "--workdir", "/workspace",
            "--env", "HOME=/tmp",
            "--env", "TMPDIR=/tmp",
            "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--env", "PYTHONIOENCODING=utf-8",
        ]
        hidden = workspace.spec.hidden_tests_path
        if hidden is not None:
            command.extend([
                "--mount",
                f"type=bind,src={Path(hidden).resolve()},"
                "dst=/hidden,readonly",
            ])
        command.extend([
            self.image,
            "python", "-m", "pytest", "-q",
            "-p", "no:cacheprovider", "--tb=long",
            "--junitxml=/results/result.xml",
            *targets,
        ])

        timed_out = False
        try:
            proc = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout + 10,
                check=False,
            )
            code = proc.returncode
            output = proc.stdout
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            code = None
            output = (exc.stdout or "") + "\n[Docker 测试执行超时]"
        except OSError as exc:
            shutil.rmtree(results, ignore_errors=True)
            return self._infra(f"Docker 执行失败：{exc}", started, targets)

        ids, failed_ids = _junit_results(xml_path)
        shutil.rmtree(results, ignore_errors=True)

        lowered = output.lower()
        if code in {125, 126, 127} or any(
            marker in lowered for marker in (
                "failed to connect to the docker",
                "cannot connect to the docker",
                "docker daemon",
                "permission denied while trying to connect",
            )
        ):
            status = TestStatus.INFRA
            output = (
                "Docker 无法正常启动测试容器（检查镜像/daemon/挂载）。"
                + chr(10)
                + output
            )
        else:
            status = _classify(code, ids, timed_out=timed_out)
        return TestRun(
            status=status,
            exit_code=code,
            test_ids=ids,
            failed_test_ids=failed_ids,
            output=_tail(output),
            duration_seconds=time.perf_counter() - started,
            command=tuple(command),
            environment={
                "executor": self.name,
                "image": self.image,
                "network": "none",
            },
            targets=targets,
        )

    def _infra(
        self,
        message: str,
        started: float,
        targets: tuple[str, ...],
    ) -> TestRun:
        return TestRun(
            status=TestStatus.INFRA,
            exit_code=None,
            test_ids=(),
            output=message,
            duration_seconds=time.perf_counter() - started,
            environment={"executor": self.name, "image": self.image},
            targets=targets,
        )
