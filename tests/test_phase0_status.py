"""Phase 0 回归：运行状态语义、回滚冲突与已验证补丁保护。"""
from __future__ import annotations

import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

import agent
from state import (
    FailureKind,
    RecoveryDecision,
    RunOutcome,
    RunStatus,
    SQLiteStateStore,
    StateConflict,
    StateManager,
)

WRONG = "def add(a, b):\n    return a - b\n"
RIGHT = "def add(a, b):\n    return a + b\n"
BAD = "def add(a, b):\n    return 404\n"
TEST_SOURCE = (
    "import unittest\n"
    "from calc import add\n"
    "class TestCalc(unittest.TestCase):\n"
    "    def test_add_positive(self): self.assertEqual(add(2, 3), 5)\n"
    "    def test_add_zero(self): self.assertEqual(add(-1, 1), 0)\n"
)

FAIL = {
    "status": "FAIL", "passed": False, "returncode": 1,
    "test_count": 2, "output": "Ran 2 tests - FAIL",
}
PASS = {
    "status": "PASS", "passed": True, "returncode": 0,
    "test_count": 2, "output": "Ran 2 tests - OK",
}
ERROR = {
    "status": "ERROR", "passed": False, "returncode": None,
    "test_count": 0, "output": "docker unavailable",
}
TIMEOUT = {
    "status": "TIMEOUT", "passed": False, "returncode": None,
    "test_count": 0, "output": "docker timed out",
}


class APIConnectionError(RuntimeError):
    pass


APIConnectionError.__module__ = "openai"


class FakeSessions:
    def __init__(self):
        self.data = [{"role": "system", "content": agent.SYSTEM_PROMPT}]

    def load(self, session_id):
        return copy.deepcopy(self.data)

    def save(self, session_id, messages):
        self.data = copy.deepcopy(messages)


class FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self.create)
        )

    def create(self, **kwargs):
        self.requests.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def tool_reply(calls, text=None):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="tool_calls" if calls else "stop",
            message=SimpleNamespace(
                content=text,
                tool_calls=[
                    SimpleNamespace(
                        id=f"call_{index}",
                        function=SimpleNamespace(
                            name=name,
                            arguments=json.dumps(args),
                        ),
                    )
                    for index, (name, args) in enumerate(calls, 1)
                ],
            ),
        )],
        usage=None,
    )


def text_reply(text="完成"):
    return tool_reply([], text=text)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    root = tmp_path / "demo_repo"
    root.mkdir()
    (root / "calc.py").write_text(WRONG, encoding="utf-8")
    (root / "test_calc.py").write_text(TEST_SOURCE, encoding="utf-8")
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)

    monkeypatch.setattr(agent, "ROOT", root)
    monkeypatch.setattr(agent, "BASE", tmp_path)
    monkeypatch.setattr(agent, "STATE_MANAGER", manager)
    monkeypatch.setattr(
        agent.COMPRESSOR, "build", lambda **kwargs: kwargs["messages"]
    )
    monkeypatch.setattr(
        agent.SKILL_LOADER, "format_skill_catalog", lambda: ""
    )
    return root, store, manager


def write_call(content=BAD):
    return ("write_file", {"path": "calc.py", "content": content})


def last_finished(store, run_id):
    events = [
        event for event in store.list_events(run_id)
        if event["event_type"] == "run.finished"
    ]
    assert events
    return events[-1]["payload"]


def test_three_failed_writes_are_not_success(runtime, monkeypatch):
    root, store, _ = runtime
    client = FakeClient(tool_reply([write_call() for _ in range(3)]))
    monkeypatch.setattr(agent, "execute_tests", lambda: FAIL)

    agent.run_agent("修复", client, FakeSessions(), "s", allow_write=True)

    run = store.list_runs(session_id="s")[0]
    assert run.status is RunStatus.FAILED
    assert run.outcome is RunOutcome.REPAIR_FAILED
    assert run.failure_kind is FailureKind.VERIFICATION_FAILED
    assert run.recovery_decision is RecoveryDecision.UNRECOVERABLE
    assert last_finished(store, run.run_id)["success"] is False
    assert (root / "calc.py").read_text(encoding="utf-8") == WRONG


@pytest.mark.parametrize("failure", [ERROR, TIMEOUT])
def test_infrastructure_error_is_not_bug_failure(
    runtime, monkeypatch, failure
):
    root, store, _ = runtime
    client = FakeClient(tool_reply([write_call()]))
    monkeypatch.setattr(agent, "execute_tests", lambda: failure)

    agent.run_agent("修复", client, FakeSessions(), "s", allow_write=True)

    run = store.list_runs(session_id="s")[0]
    assert run.status is RunStatus.FAILED
    assert run.outcome is RunOutcome.INFRA_ERROR
    assert run.failure_kind is FailureKind.INFRA_UNAVAILABLE
    payload = last_finished(store, run.run_id)
    assert payload["success"] is False
    assert payload["outcome"] == "infra_error"
    assert (root / "calc.py").read_text(encoding="utf-8") == WRONG


def test_diagnosis_is_completed_success(runtime):
    _, store, _ = runtime
    client = FakeClient(text_reply("测试通过，没有发现 Bug"))
    agent.run_agent("诊断", client, FakeSessions(), "s", allow_write=False)

    run = store.list_runs(session_id="s")[0]
    assert run.status is RunStatus.COMPLETED
    assert run.outcome is RunOutcome.DIAGNOSED
    assert run.failure_kind is FailureKind.NONE
    assert last_finished(store, run.run_id)["success"] is True


def test_max_steps_is_not_success(runtime, monkeypatch):
    _, store, _ = runtime
    monkeypatch.setattr(agent, "MAX_STEPS", 2)
    client = FakeClient(
        tool_reply([("list_files", {})]),
        tool_reply([("list_files", {})]),
    )
    agent.run_agent("检查", client, FakeSessions(), "s")

    run = store.list_runs(session_id="s")[0]
    assert run.status is RunStatus.FAILED
    assert run.outcome is RunOutcome.MAX_ITERATIONS
    assert run.failure_kind is FailureKind.MAX_STEPS_EXHAUSTED
    assert last_finished(store, run.run_id)["success"] is False


def test_verified_patch_survives_later_api_exception(runtime, monkeypatch):
    root, store, _ = runtime
    client = FakeClient(
        tool_reply([write_call(RIGHT)]),
        APIConnectionError("api down"),
    )
    monkeypatch.setattr(agent, "execute_tests", lambda: PASS)

    with pytest.raises(APIConnectionError):
        agent.run_agent("修复", client, FakeSessions(), "s", allow_write=True)

    assert (root / "calc.py").read_text(encoding="utf-8") == RIGHT
    run = store.list_runs(session_id="s")[0]
    assert run.status is RunStatus.INTERRUPTED
    assert run.outcome is RunOutcome.REPAIRED
    assert run.failure_kind is FailureKind.LLM_API_ERROR
    assert run.recovery_decision is RecoveryDecision.AUTO_RESUME


def test_verified_patch_survives_interrupt(runtime, monkeypatch):
    root, store, _ = runtime
    client = FakeClient(
        tool_reply([write_call(RIGHT)]),
        KeyboardInterrupt(),
    )
    monkeypatch.setattr(agent, "execute_tests", lambda: PASS)

    with pytest.raises(KeyboardInterrupt):
        agent.run_agent("修复", client, FakeSessions(), "s", allow_write=True)

    assert (root / "calc.py").read_text(encoding="utf-8") == RIGHT
    run = store.list_runs(session_id="s")[0]
    assert run.status is RunStatus.INTERRUPTED
    assert run.outcome is RunOutcome.REPAIRED
    assert run.failure_kind is FailureKind.USER_INTERRUPTED
    assert run.recovery_decision is RecoveryDecision.AUTO_RESUME


def test_unverified_interrupt_rolls_back_and_blocks_auto_resume(
    runtime, monkeypatch
):
    root, store, _ = runtime
    sessions = FakeSessions()
    client = FakeClient(
        tool_reply([write_call(BAD)]),
        KeyboardInterrupt(),
    )
    monkeypatch.setattr(agent, "execute_tests", lambda: FAIL)

    with pytest.raises(KeyboardInterrupt):
        agent.run_agent(
            "修复", client, sessions, "s", allow_write=True
        )

    run = store.list_runs(session_id="s")[0]
    assert run.status is RunStatus.INTERRUPTED
    assert run.outcome is RunOutcome.INTERRUPTED
    assert run.failure_kind is FailureKind.USER_INTERRUPTED
    assert run.recovery_decision is RecoveryDecision.MANUAL_APPROVAL
    assert (root / "calc.py").read_text(encoding="utf-8") == WRONG

    # 工作区已回滚，但 Journal 仍记录着已执行的写入；自动 Resume
    # 必须 fail-closed 转为人工审批，不能假装可以直接继续。
    with pytest.raises(agent.ResumeBlocked):
        agent.resume_agent(
            run.run_id,
            FakeClient(text_reply("继续")),
            sessions,
        )
    blocked = store.load(run.run_id)
    assert blocked.status is RunStatus.WAITING_APPROVAL
    assert blocked.recovery_decision is RecoveryDecision.MANUAL_APPROVAL


def test_rollback_conflict_does_not_overwrite_external_edit(
    runtime, monkeypatch
):
    root, store, _ = runtime
    external = WRONG + "# user edit\n"
    calls = [FAIL, FAIL, FAIL]

    def execute_tests():
        # 第三次写入后的验证阶段模拟其他进程修改文件。
        if len(calls) == 1:
            (root / "calc.py").write_bytes(external.encode("utf-8"))
        return calls.pop(0)

    client = FakeClient(tool_reply([write_call() for _ in range(3)]))
    monkeypatch.setattr(agent, "execute_tests", execute_tests)

    answer = agent.run_agent(
        "修复", client, FakeSessions(), "s", allow_write=True
    )

    assert "回滚冲突" in answer
    assert (root / "calc.py").read_bytes() == external.encode("utf-8")
    run = store.list_runs(session_id="s")[0]
    assert run.status is RunStatus.FAILED
    assert run.outcome is RunOutcome.REPAIR_FAILED
    assert run.failure_kind is FailureKind.ROLLBACK_CONFLICT
    assert run.recovery_decision is RecoveryDecision.UNRECOVERABLE


def test_legacy_state_json_loads_with_defaults(tmp_path):
    path = tmp_path / "legacy.db"
    store = SQLiteStateStore(path)
    legacy = {
        "session_id": "legacy-session",
        "task": "legacy task",
        "run_id": "legacy-run",
        "status": "completed",
        "iteration": 1,
        "version": 0,
        "metadata": {},
        "pending_tool_calls": [],
    }
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO agent_runs "
            "(run_id, session_id, status, version, state_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "legacy-run",
                "legacy-session",
                "completed",
                0,
                json.dumps(legacy),
            ),
        )
        conn.commit()

    loaded = store.load("legacy-run")
    assert loaded is not None
    assert loaded.outcome is RunOutcome.NONE
    assert loaded.failure_kind is FailureKind.NONE
    assert loaded.recovery_decision is RecoveryDecision.NONE


def test_state_conflict_downgrades_success_to_state_conflict(runtime):
    _, store, manager = runtime

    def conflict(*args, **kwargs):
        raise StateConflict("simulated optimistic conflict")

    manager.tool_finished = conflict
    client = FakeClient(
        tool_reply([("list_files", {})]),
        text_reply("检查完成"),
    )

    answer = agent.run_agent("检查", client, FakeSessions(), "s")

    assert "状态一致性冲突" in answer
    run = store.list_runs(session_id="s")[0]
    assert run.status is RunStatus.FAILED
    assert run.outcome is RunOutcome.STATE_CONFLICT
    assert run.failure_kind is FailureKind.STATE_CONFLICT
    assert run.recovery_decision is RecoveryDecision.UNRECOVERABLE
    assert last_finished(store, run.run_id)["success"] is False


def test_finish_persists_business_outcome(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)
    state = manager.create("s", "task")
    manager.start(state)
    manager.finish(
        state,
        "infra failed",
        success=False,
        outcome=RunOutcome.INFRA_ERROR,
        failure_kind=FailureKind.INFRA_UNAVAILABLE,
        recovery_decision=RecoveryDecision.UNRECOVERABLE,
        messages=[{"role": "system", "content": "s"}],
    )

    loaded = store.load(state.run_id)
    assert loaded.status is RunStatus.FAILED
    assert loaded.outcome is RunOutcome.INFRA_ERROR
    assert loaded.failure_kind is FailureKind.INFRA_UNAVAILABLE
    payload = last_finished(store, state.run_id)
    assert payload["success"] is False
    assert payload["outcome"] == "infra_error"
    assert payload["failure_kind"] == "infra_unavailable"
