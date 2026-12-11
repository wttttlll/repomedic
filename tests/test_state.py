"""Agent 状态持久化、Checkpoint 与恢复决策测试。"""
from __future__ import annotations

import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

import agent
from state import (
    AgentState,
    CheckpointManager,
    RecoveryAction,
    RecoveryError,
    RunStatus,
    SQLiteStateStore,
    StateConflict,
    StateManager,
    ToolPhase,
    ToolRecord,
    decide_recovery,
    is_side_effect_tool,
    rebuild_messages,
    validate_messages,
)


# ---------------------------------------------------------------- 测试工具
class FakeSessions:
    def __init__(self):
        self.data = [{"role": "system", "content": agent.SYSTEM_PROMPT}]

    def load(self, session_id):
        return copy.deepcopy(self.data)

    def save(self, session_id, messages):
        self.data = copy.deepcopy(messages)


class FakeClient:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.requests = []
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self.create)
        )

    def create(self, **kwargs):
        self.requests.append(kwargs)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def text_reply(text="完成"):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content=text, tool_calls=None),
        )],
        usage=None,
    )


def tool_reply(name, arguments, call_id="call_1"):
    call = SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(
            name=name,
            arguments=json.dumps(arguments, ensure_ascii=False),
        ),
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="tool_calls",
            message=SimpleNamespace(content=None, tool_calls=[call]),
        )],
        usage=None,
    )


@pytest.fixture
def state_runtime(tmp_path):
    root = tmp_path / "demo_repo"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)
    return root, store, manager


@pytest.fixture
def agent_runtime(tmp_path, monkeypatch, state_runtime):
    root, store, manager = state_runtime
    monkeypatch.setattr(agent, "ROOT", root)
    monkeypatch.setattr(agent, "BASE", tmp_path)
    monkeypatch.setattr(agent, "STATE_MANAGER", manager)
    monkeypatch.setattr(
        agent.COMPRESSOR, "build",
        lambda **kwargs: kwargs["messages"],
    )
    monkeypatch.setattr(
        agent.SKILL_LOADER, "format_skill_catalog", lambda: ""
    )
    return root, store, manager


def started_manager(store):
    manager = StateManager(store)
    state = manager.create("session-1", "task")
    manager.start(state)
    return manager, state


PENDING_WRITE = [{
    "id": "call_1",
    "type": "function",
    "function": {"name": "write_file", "arguments": "{}"},
}]


# ---------------------------------------------------------------- 数据模型
def test_run_id_is_unique_and_initial_status_is_pending():
    first = AgentState(session_id="s", task="t")
    second = AgentState(session_id="s", task="t")

    assert first.run_id and second.run_id
    assert first.run_id != second.run_id
    assert first.status is RunStatus.PENDING
    assert first.iteration == 0


# ---------------------------------------------------------------- 持久化
def test_state_survives_store_restart(tmp_path):
    path = tmp_path / "state.db"
    manager = StateManager(SQLiteStateStore(path))
    state = manager.create("session-1", "诊断")
    manager.start(state)
    manager.set_iteration(state, 3)

    reopened = SQLiteStateStore(path)
    loaded = reopened.load(state.run_id)

    assert loaded is not None
    assert loaded.status is RunStatus.RUNNING
    assert loaded.iteration == 3
    assert loaded.session_id == "session-1"
    assert loaded.task == "诊断"


def test_optimistic_version_conflict_is_rejected(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)
    state = manager.create("session-1", "task")
    stale = store.load(state.run_id)

    manager.start(state)
    with pytest.raises(StateConflict):
        store.commit(stale, "stale.update")

    assert store.load(state.run_id).version == 1


def test_checkpoint_roundtrip_and_state_pointer(tmp_path):
    path = tmp_path / "state.db"
    manager, state = started_manager(SQLiteStateStore(path))

    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "修复 calc.py"},
    ]
    checkpoint = manager.save_checkpoint(
        state,
        messages=messages,
        step=2,
        pending_tool_calls=PENDING_WRITE,
        next_tool_index=1,
    )

    reopened = SQLiteStateStore(path)
    latest = CheckpointManager(reopened).latest(state.run_id)
    loaded = reopened.load(state.run_id)

    assert latest is not None
    assert latest.checkpoint_id == checkpoint.checkpoint_id
    assert latest.messages == messages
    assert latest.pending_tool_calls == PENDING_WRITE
    assert latest.next_tool_index == 1
    assert loaded.checkpoint_id == checkpoint.checkpoint_id
    assert loaded.resume_cursor == 1
    assert loaded.pending_tool_calls == PENDING_WRITE


# ---------------------------------------------------------------- 工具日志
def test_tool_lifecycle_records_arguments_and_result(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager, state = started_manager(store)

    manager.save_checkpoint(
        state,
        messages=[{"role": "user", "content": "task"}],
        pending_tool_calls=[{
            "id": "call_1",
            "type": "function",
            "function": {"name": "read_file", "arguments": "{}"},
        }],
    )

    manager.tool_started(
        state, "call_1", "read_file",
        '{"path": "calc.py"}', index=0,
    )
    prepared = store.get_tool(state.run_id, "call_1")
    assert prepared.phase is ToolPhase.PREPARED
    assert "calc.py" in prepared.arguments_json

    manager.tool_executing(state, "call_1")
    assert store.get_tool(state.run_id, "call_1").phase is ToolPhase.EXECUTING

    manager.tool_finished(state, "call_1", "executed", "文件内容")
    finished = store.get_tool(state.run_id, "call_1")

    assert finished.phase is ToolPhase.SUCCEEDED
    assert json.loads(finished.result_json)["output"] == "文件内容"
    assert state.current_tool_call_id is None


def test_failed_and_skipped_outcomes_are_recorded(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager, state = started_manager(store)

    manager.tool_started(state, "call_1", "read_file", "{}")
    manager.tool_finished(state, "call_1", "raised", "工具错误")

    manager.tool_started(state, "call_2", "write_file", "{}")
    manager.tool_finished(state, "call_2", "skipped", "未执行")

    records = {item.call_id: item for item in store.load_tools(state.run_id)}
    assert records["call_1"].phase is ToolPhase.FAILED
    assert records["call_2"].phase is ToolPhase.SKIPPED


# ---------------------------------------------------------------- 恢复决策
def _checkpoint_with_pending(manager, state, pending):
    manager.save_checkpoint(
        state,
        messages=[{"role": "user", "content": "task"}],
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    return CheckpointManager(manager.store)


def test_unknown_write_state_requires_approval(tmp_path):
    path = tmp_path / "state.db"
    manager, state = started_manager(SQLiteStateStore(path))
    checkpoints = _checkpoint_with_pending(manager, state, PENDING_WRITE)

    manager.tool_started(state, "call_1", "write_file", "{}", index=0)
    manager.tool_executing(state, "call_1")

    # 模拟进程在写工具执行期间退出，再从磁盘读取。
    checkpoints = CheckpointManager(SQLiteStateStore(path))
    plan = checkpoints.resume_plan(state.run_id)

    assert plan[0]["phase"] == "executing"
    assert plan[0]["action"] == RecoveryAction.REQUIRE_APPROVAL.value
    assert checkpoints.can_auto_resume(state.run_id) is False


def test_prepared_write_can_be_retried_safely(tmp_path):
    manager, state = started_manager(SQLiteStateStore(tmp_path / "state.db"))
    checkpoints = _checkpoint_with_pending(manager, state, PENDING_WRITE)

    manager.tool_started(state, "call_1", "write_file", "{}", index=0)

    plan = checkpoints.resume_plan(state.run_id)
    assert plan[0]["phase"] == "prepared"
    assert plan[0]["action"] == RecoveryAction.RETRY.value
    assert checkpoints.can_auto_resume(state.run_id) is True


def test_executing_readonly_tool_can_be_retried(tmp_path):
    manager, state = started_manager(SQLiteStateStore(tmp_path / "state.db"))
    pending = [{
        "id": "call_1",
        "type": "function",
        "function": {"name": "read_file", "arguments": "{}"},
    }]
    checkpoints = _checkpoint_with_pending(manager, state, pending)

    manager.tool_started(state, "call_1", "read_file", "{}", index=0)
    manager.tool_executing(state, "call_1")

    plan = checkpoints.resume_plan(state.run_id)
    assert plan[0]["action"] == RecoveryAction.RETRY.value
    assert checkpoints.can_auto_resume(state.run_id) is True


def test_succeeded_tool_replays_result(tmp_path):
    manager, state = started_manager(SQLiteStateStore(tmp_path / "state.db"))
    checkpoints = _checkpoint_with_pending(manager, state, PENDING_WRITE)

    manager.tool_started(state, "call_1", "write_file", "{}", index=0)
    manager.tool_executing(state, "call_1")
    manager.tool_finished(state, "call_1", "executed", "已写入")

    plan = checkpoints.resume_plan(state.run_id)
    assert plan[0]["action"] == RecoveryAction.REPLAY_RESULT.value
    assert plan[0]["result"]["output"] == "已写入"


def test_completed_run_is_not_resumable_but_interrupted_is(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    checkpoints = CheckpointManager(store)

    manager, state = started_manager(store)
    manager.save_checkpoint(
        state, messages=[{"role": "user", "content": "task"}]
    )
    manager.finish(state, "完成", messages=[
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "完成"},
    ])
    assert checkpoints.can_resume(state.run_id) is False

    other = manager.create("session-2", "task")
    manager.start(other)
    manager.save_checkpoint(
        other, messages=[{"role": "user", "content": "task"}]
    )
    manager.fail(other, "KeyboardInterrupt", interrupted=True, messages=[
        {"role": "user", "content": "task"},
    ])

    assert store.load(other.run_id).status is RunStatus.INTERRUPTED
    assert checkpoints.can_resume(other.run_id) is True


def test_events_are_persisted_in_order(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager, state = started_manager(store)
    manager.set_iteration(state, 1)
    manager.tool_started(state, "call_1", "list_files", "{}")

    events = [
        item["event_type"]
        for item in store.list_events(state.run_id)
    ]
    assert events[:3] == [
        "run.started", "run.iteration", "tool.started",
    ]


# ---------------------------------------------------------------- Runner 接入
def test_runner_persists_completed_run_and_tool_result(agent_runtime):
    _, store, manager = agent_runtime
    client = FakeClient(
        tool_reply("list_files", {}),
        text_reply("目录已检查"),
    )

    result = agent.run_agent(
        "查看目录", client, FakeSessions(), "session-run"
    )

    assert result == "目录已检查"
    runs = store.list_runs(session_id="session-run")
    assert len(runs) == 1
    run = runs[0]
    assert run.status is RunStatus.COMPLETED
    assert run.result == "目录已检查"
    assert run.iteration >= 1

    tools = store.load_tools(run.run_id)
    assert [item.name for item in tools] == ["list_files"]
    assert tools[0].phase is ToolPhase.SUCCEEDED
    assert "calc.py" in json.loads(tools[0].result_json)["output"]

    checkpoint = manager.checkpoints.latest(run.run_id)
    assert checkpoint is not None
    assert checkpoint.pending_tool_calls == []
    assert any(
        message.get("role") == "user"
        and message.get("content") == "查看目录"
        for message in checkpoint.messages
    )

    event_types = {
        item["event_type"]
        for item in store.list_events(run.run_id)
    }
    assert {
        "run.started",
        "run.iteration",
        "tools.planned",
        "tool.started",
        "tool.executing",
        "tool.finished",
        "iteration.completed",
        "run.finished",
    }.issubset(event_types)


def test_runner_records_write_tool_outcome(agent_runtime, monkeypatch):
    root, store, manager = agent_runtime
    monkeypatch.setattr(agent, "execute_tests", lambda: {
        "status": "PASS",
        "passed": True,
        "returncode": 0,
        "test_count": 2,
        "output": "Ran 2 tests - OK",
    })
    content = "def add(a, b):\n    return a + b\n"
    client = FakeClient(
        tool_reply("write_file", {"path": "calc.py", "content": content}),
        text_reply("修复完成"),
    )

    result = agent.run_agent(
        "修复 calc.py", client, FakeSessions(),
        "session-write", allow_write=True,
    )

    assert "Python 验证成功" in result
    assert (root / "calc.py").read_text(encoding="utf-8") == content

    run = store.list_runs(session_id="session-write")[0]
    tool = store.load_tools(run.run_id)[0]
    assert tool.name == "write_file"
    assert tool.phase is ToolPhase.SUCCEEDED
    assert "成功修改" in json.loads(tool.result_json)["output"]
    assert run.status is RunStatus.COMPLETED


def test_state_persistence_failure_does_not_break_agent(
    agent_runtime, monkeypatch
):
    class BrokenManager:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise RuntimeError("state database unavailable")
            return fail

    monkeypatch.setattr(agent, "STATE_MANAGER", BrokenManager())
    client = FakeClient(text_reply("完成"))

    result = agent.run_agent(
        "只读任务", client, FakeSessions(), "session-broken"
    )

    assert result == "完成"


def test_runner_marks_failed_run_on_exception(agent_runtime):
    _, store, manager = agent_runtime
    client = FakeClient(RuntimeError("模拟的 API 异常"))

    with pytest.raises(RuntimeError, match="模拟的 API 异常"):
        agent.run_agent("诊断", client, FakeSessions(), "session-fail")

    runs = store.list_runs(session_id="session-fail")
    assert len(runs) == 1
    assert runs[0].status is RunStatus.FAILED
    assert "模拟的 API 异常" in runs[0].error
    assert manager.checkpoints.latest(runs[0].run_id) is not None


# -------------------------------------------------- 副作用工具的关键写入保护
class FailingStateManager:
    """按方法名模拟状态写入失败，其余调用透传给真实 Manager。"""

    def __init__(self, inner, fail=()):
        self.inner = inner
        self.fail = set(fail)

    def __getattr__(self, name):
        if name in self.fail:
            def failing(*args, **kwargs):
                raise RuntimeError(f"{name} failed")
            return failing
        return getattr(self.inner, name)


def _tool_messages(sessions):
    return [
        message for message in sessions.data
        if message.get("role") == "tool"
    ]


def test_side_effect_tool_blocked_when_planned_checkpoint_fails(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    original = (root / "calc.py").read_text(encoding="utf-8")
    monkeypatch.setattr(
        agent, "STATE_MANAGER",
        FailingStateManager(manager, {"save_checkpoint"}),
    )
    sessions = FakeSessions()
    client = FakeClient(
        tool_reply("write_file", {
            "path": "calc.py",
            "content": "def add(a, b):\n    return a + b\n",
        }),
        text_reply("结束"),
    )

    result = agent.run_agent(
        "修复 calc.py", client, sessions,
        "session-guard-plan", allow_write=True,
    )

    assert "结束" in result
    assert (root / "calc.py").read_text(encoding="utf-8") == original
    assert "Checkpoint" in _tool_messages(sessions)[0]["content"]

    run = store.list_runs(session_id="session-guard-plan")[0]
    assert store.load_tools(run.run_id)[0].phase is ToolPhase.SKIPPED


def test_side_effect_tool_blocked_when_tool_journal_fails(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    original = (root / "calc.py").read_text(encoding="utf-8")
    monkeypatch.setattr(
        agent, "STATE_MANAGER",
        FailingStateManager(manager, {"tool_started"}),
    )
    sessions = FakeSessions()
    client = FakeClient(
        tool_reply("write_file", {
            "path": "calc.py",
            "content": "def add(a, b):\n    return a + b\n",
        }),
        text_reply("结束"),
    )

    agent.run_agent(
        "修复 calc.py", client, sessions,
        "session-guard-journal", allow_write=True,
    )

    assert (root / "calc.py").read_text(encoding="utf-8") == original
    assert "Tool Journal" in _tool_messages(sessions)[0]["content"]

    run = store.list_runs(session_id="session-guard-journal")[0]
    assert store.load_tools(run.run_id)[0].phase is ToolPhase.SKIPPED


def test_side_effect_tool_blocked_when_executing_state_fails(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    original = (root / "calc.py").read_text(encoding="utf-8")
    monkeypatch.setattr(
        agent, "STATE_MANAGER",
        FailingStateManager(manager, {"tool_executing"}),
    )
    sessions = FakeSessions()
    client = FakeClient(
        tool_reply("write_file", {
            "path": "calc.py",
            "content": "def add(a, b):\n    return a + b\n",
        }),
        text_reply("结束"),
    )

    agent.run_agent(
        "修复 calc.py", client, sessions,
        "session-guard-exec", allow_write=True,
    )

    assert (root / "calc.py").read_text(encoding="utf-8") == original
    assert "无法持久化" in _tool_messages(sessions)[0]["content"]

    run = store.list_runs(session_id="session-guard-exec")[0]
    assert store.load_tools(run.run_id)[0].phase is ToolPhase.SKIPPED


def test_readonly_tool_still_runs_when_state_writes_fail(
    agent_runtime, monkeypatch
):
    _, store, manager = agent_runtime
    proxy = FailingStateManager(
        manager, {"save_checkpoint", "tool_started", "tool_executing"}
    )
    monkeypatch.setattr(agent, "STATE_MANAGER", proxy)
    sessions = FakeSessions()
    client = FakeClient(
        tool_reply("list_files", {}),
        text_reply("完成"),
    )

    result = agent.run_agent(
        "查看目录", client, sessions, "session-readonly-degraded"
    )

    assert result == "完成"
    assert "calc.py" in _tool_messages(sessions)[0]["content"]


def test_side_effect_tool_blocked_when_state_creation_fails(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    original = (root / "calc.py").read_text(encoding="utf-8")
    monkeypatch.setattr(
        agent, "STATE_MANAGER",
        FailingStateManager(manager, {"create"}),
    )
    sessions = FakeSessions()
    client = FakeClient(
        tool_reply("write_file", {
            "path": "calc.py",
            "content": "def add(a, b):\n    return a + b\n",
        }),
        text_reply("结束"),
    )

    agent.run_agent(
        "修复 calc.py", client, sessions,
        "session-guard-create", allow_write=True,
    )

    assert (root / "calc.py").read_text(encoding="utf-8") == original
    assert "持久化失败" in _tool_messages(sessions)[0]["content"]
    assert store.list_runs(session_id="session-guard-create") == []


def test_side_effect_tool_classification():
    assert is_side_effect_tool("write_file")
    assert is_side_effect_tool("generate_ppt")
    assert is_side_effect_tool("unknown_remote_write")
    assert not is_side_effect_tool("read_file")
    assert not is_side_effect_tool("list_files")
    assert not is_side_effect_tool("run_tests")
    assert not is_side_effect_tool("delegate_test_analysis")


# ------------------------------------------------------ 批量工具一致性校验
def _pending(name, call_id):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }


def test_inspect_batch_classifies_all_three_tool_states(tmp_path):
    manager, state = started_manager(
        SQLiteStateStore(tmp_path / "state.db")
    )
    pending = [
        _pending("write_file", "c1"),
        _pending("read_file", "c2"),
        _pending("write_file", "c3"),
    ]
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": pending},
    ]
    manager.save_checkpoint(
        state,
        messages=messages,
        pending_tool_calls=pending,
        next_tool_index=0,
    )

    manager.tool_started(state, "c1", "write_file", "{}", index=0)
    manager.tool_executing(state, "c1")
    manager.tool_finished(state, "c1", "executed", "已完成")

    manager.tool_started(state, "c2", "read_file", "{}", index=1)
    manager.tool_finished(state, "c2", "skipped", "未执行")

    manager.tool_started(state, "c3", "write_file", "{}", index=2)
    manager.tool_executing(state, "c3")

    inspection = manager.checkpoints.inspect_batch(state.run_id)

    assert inspection.consistent, inspection.issues
    assert [item["call_id"] for item in inspection.completed] == ["c1"]
    assert [item["call_id"] for item in inspection.not_executed] == ["c2"]
    assert [item["call_id"] for item in inspection.uncertain] == ["c3"]


def test_inspect_batch_detects_missing_journal_before_cursor(tmp_path):
    manager, state = started_manager(
        SQLiteStateStore(tmp_path / "state.db")
    )
    pending = [
        _pending("write_file", "c1"),
        _pending("read_file", "c2"),
    ]
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": pending},
    ]
    manager.save_checkpoint(
        state,
        messages=messages,
        pending_tool_calls=pending,
        next_tool_index=2,
    )

    inspection = manager.checkpoints.inspect_batch(state.run_id)

    assert inspection.consistent is False
    assert sum(
        "缺少工具日志" in issue for issue in inspection.issues
    ) == 2


def test_inspect_batch_detects_pending_message_mismatch(tmp_path):
    manager, state = started_manager(
        SQLiteStateStore(tmp_path / "state.db")
    )
    pending = [_pending("write_file", "c1")]
    manager.save_checkpoint(
        state,
        messages=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "task"},
        ],
        pending_tool_calls=pending,
        next_tool_index=0,
    )

    inspection = manager.checkpoints.inspect_batch(state.run_id)

    assert inspection.consistent is False
    assert any(
        "没有 assistant tool_calls" in issue
        for issue in inspection.issues
    )


# ------------------------------------------------------ Messages 校验与重建
def _message_record(call_id, phase, output=None, name="write_file"):
    result_json = (
        None
        if output is None
        else json.dumps(
            {"output": output, "truncated": False},
            ensure_ascii=False,
        )
    )
    return ToolRecord(
        run_id="run",
        call_id=call_id,
        name=name,
        arguments_json="{}",
        phase=phase,
        result_json=result_json,
    )


def _messages_with_calls(*call_ids):
    return [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": "{}",
                    },
                }
                for call_id in call_ids
            ],
        },
    ]


def test_validate_messages_rejects_missing_tool_result():
    with pytest.raises(RecoveryError, match="缺少 Tool Result"):
        validate_messages(_messages_with_calls("c1"))


def test_validate_messages_accepts_complete_history():
    messages = _messages_with_calls("c1") + [
        {"role": "tool", "tool_call_id": "c1", "content": "ok"}
    ]
    assert validate_messages(messages) is True
    assert rebuild_messages(messages, {}) == messages


def test_rebuild_messages_replays_recorded_result():
    rebuilt = rebuild_messages(
        _messages_with_calls("c1"),
        {"c1": _message_record(
            "c1", ToolPhase.SUCCEEDED, "文件内容"
        )},
    )

    assert rebuilt[-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "文件内容",
    }


def test_rebuild_messages_marks_not_executed_tools():
    for phase in (ToolPhase.PREPARED, ToolPhase.SKIPPED):
        rebuilt = rebuild_messages(
            _messages_with_calls("c1"),
            {"c1": _message_record("c1", phase)},
        )
        assert "未执行" in rebuilt[-1]["content"]

    no_record = rebuild_messages(_messages_with_calls("c1"), {})
    assert "未执行" in no_record[-1]["content"]


def test_rebuild_messages_rejects_uncertain_tool_state():
    with pytest.raises(RecoveryError, match="无法确定"):
        rebuild_messages(
            _messages_with_calls("c1"),
            {"c1": _message_record("c1", ToolPhase.EXECUTING)},
        )


def test_rebuild_messages_rejects_orphan_tool_message():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "tool", "tool_call_id": "c1", "content": "x"},
    ]

    with pytest.raises(RecoveryError, match="没有对应的 assistant"):
        rebuild_messages(messages, {})


def test_prepare_messages_rebuilds_from_journal(tmp_path):
    manager, state = started_manager(
        SQLiteStateStore(tmp_path / "state.db")
    )
    pending = [_pending("write_file", "c1")]
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": pending},
    ]
    manager.save_checkpoint(
        state,
        messages=messages,
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(state, "c1", "write_file", "{}", index=0)
    manager.tool_executing(state, "c1")
    manager.tool_finished(state, "c1", "executed", "写入完成")

    prepared = manager.checkpoints.prepare_messages(state.run_id)

    assert prepared[-1]["role"] == "tool"
    assert prepared[-1]["content"] == "写入完成"


def test_prepare_messages_rejects_uncertain_tool(tmp_path):
    manager, state = started_manager(
        SQLiteStateStore(tmp_path / "state.db")
    )
    pending = [_pending("write_file", "c1")]
    manager.save_checkpoint(
        state,
        messages=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "task"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": pending,
            },
        ],
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(state, "c1", "write_file", "{}", index=0)
    manager.tool_executing(state, "c1")

    with pytest.raises(RecoveryError, match="无法确定"):
        manager.checkpoints.prepare_messages(state.run_id)


def test_prepare_messages_rejects_inconsistent_journal(tmp_path):
    manager, state = started_manager(
        SQLiteStateStore(tmp_path / "state.db")
    )
    pending = [_pending("write_file", "c1")]
    manager.save_checkpoint(
        state,
        messages=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "task"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": pending,
            },
        ],
        pending_tool_calls=pending,
        next_tool_index=1,
    )

    with pytest.raises(RecoveryError, match="不一致"):
        manager.checkpoints.prepare_messages(state.run_id)


def test_failed_tool_replays_recorded_result():
    record = _message_record("c1", ToolPhase.FAILED, "工具错误")
    assert decide_recovery(record) is RecoveryAction.REPLAY_RESULT


# -------------------------------------------------------------- Agent Resume
def _pending_call(name, call_id, arguments=None):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments or {}, ensure_ascii=False),
        },
    }


def _resume_base_messages(task="任务"):
    return [
        {"role": "system", "content": agent.SYSTEM_PROMPT},
        {"role": "user", "content": task},
    ]


def _planned_messages(task, pending):
    return _resume_base_messages(task) + [{
        "role": "assistant",
        "content": None,
        "tool_calls": pending,
    }]


def _counting_run_tool(monkeypatch):
    calls = []
    original = agent.run_tool

    def wrapper(name, args, allow_write=False):
        calls.append((name, args))
        return original(name, args, allow_write=allow_write)

    monkeypatch.setattr(agent, "run_tool", wrapper)
    return calls


def _verification_output(write_output, status="PASS", passed=True):
    return (
        write_output
        + "\n[Python 自动验证]\n"
        + json.dumps({
            "status": status,
            "passed": passed,
            "returncode": 0 if passed else 1,
            "test_count": 2,
            "output": f"Ran 2 tests - {status}",
        }, ensure_ascii=False)
    )


def test_resume_completes_multi_tool_batch_across_restart(
    agent_runtime, monkeypatch
):
    _, store, manager = agent_runtime
    session_id = "session-resume-multi"
    task = "检查目录"
    pending = [
        _pending_call("list_files", "c1"),
        _pending_call("read_file", "c2", {"path": "calc.py"}),
        _pending_call("list_files", "c3"),
    ]

    state = manager.create(session_id, task)
    state.metadata["allow_write"] = False
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(state, "c1", "list_files", "{}", index=0)
    manager.tool_executing(state, "c1")
    manager.tool_finished(state, "c1", "executed", '["calc.py"]')
    # c2/c3 尚未开始：模拟进程在多工具批次中断。

    restarted = StateManager(SQLiteStateStore(store.path))
    monkeypatch.setattr(agent, "STATE_MANAGER", restarted)
    calls = _counting_run_tool(monkeypatch)
    sessions = FakeSessions()
    client = FakeClient(text_reply("恢复完成"))

    result = agent.resume_agent(
        state.run_id, client, sessions
    )

    assert result == "恢复完成"
    # c1 直接复用日志，只执行 c2/c3。
    assert calls == [
        ("read_file", {"path": "calc.py"}),
        ("list_files", {}),
    ]

    runs = restarted.store.list_runs(session_id=session_id)
    assert len(runs) == 1
    assert runs[0].run_id == state.run_id
    assert runs[0].status is RunStatus.COMPLETED

    validate_messages(sessions.data)
    tool_messages = [
        message for message in sessions.data
        if message.get("role") == "tool"
    ]
    assert [message["tool_call_id"] for message in tool_messages] == [
        "c1", "c2", "c3",
    ]
    assert tool_messages[0]["content"] == '["calc.py"]'

    c1_starts = [
        event for event in restarted.store.list_events(state.run_id)
        if event["event_type"] == "tool.started"
        and event["payload"].get("call_id") == "c1"
    ]
    assert len(c1_starts) == 1


def test_resume_replays_write_and_restores_repair_snapshot(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    session_id = "session-resume-write"
    task = "修复 calc.py"
    new_content = "def add(a, b):\n    return a + b\n"
    write_args = {"path": "calc.py", "content": new_content}

    write_output = agent.run_tool(
        "write_file", write_args, allow_write=True
    )
    pass_result = {
        "status": "PASS",
        "passed": True,
        "returncode": 0,
        "test_count": 2,
        "output": "Ran 2 tests - OK",
    }
    record_output = (
        write_output
        + "\n[Python 自动验证]\n"
        + json.dumps(pass_result, ensure_ascii=False)
    )
    pending = [
        _pending_call("write_file", "c1", write_args),
        _pending_call("read_file", "c2", {"path": "calc.py"}),
    ]

    state = manager.create(session_id, task)
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(
        state, "c1", "write_file",
        json.dumps(write_args, ensure_ascii=False), index=0,
    )
    manager.tool_executing(state, "c1")
    manager.tool_finished(state, "c1", "executed", record_output)

    calls = _counting_run_tool(monkeypatch)
    client = FakeClient(text_reply("修复完成"))
    sessions = FakeSessions()

    result = agent.resume_agent(state.run_id, client, sessions)

    assert calls == [("read_file", {"path": "calc.py"})]
    assert "Python 验证成功" in result
    assert "共修改 1 次" in result
    assert (root / "calc.py").read_text(encoding="utf-8") == new_content

    run = manager.load(state.run_id)
    assert run.status is RunStatus.COMPLETED


def test_resume_blocks_uncertain_side_effect_tool(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    session_id = "session-resume-uncertain"
    task = "修复 calc.py"
    pending = [_pending_call(
        "write_file", "c1",
        {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"},
    )]

    state = manager.create(session_id, task)
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(
        state, "c1", "write_file", pending[0]["function"]["arguments"],
        index=0,
    )
    manager.tool_executing(state, "c1")

    calls = _counting_run_tool(monkeypatch)
    client = FakeClient()

    with pytest.raises(agent.ResumeBlocked) as excinfo:
        agent.resume_agent(state.run_id, client, FakeSessions())

    assert excinfo.value.status is RunStatus.WAITING_APPROVAL
    assert "人工确认" in str(excinfo.value)
    assert calls == []
    assert client.requests == []

    run = manager.load(state.run_id)
    assert run.status is RunStatus.WAITING_APPROVAL
    assert "executing" in run.error


def test_resume_refuses_changed_workspace_after_write(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    session_id = "session-resume-workspace"
    task = "修复 calc.py"
    new_content = "def add(a, b):\n    return a + b\n"
    write_args = {"path": "calc.py", "content": new_content}
    write_output = agent.run_tool(
        "write_file", write_args, allow_write=True
    )
    pass_result = {
        "status": "PASS",
        "passed": True,
        "returncode": 0,
        "test_count": 2,
        "output": "Ran 2 tests - OK",
    }
    record_output = (
        write_output
        + "\n[Python 自动验证]\n"
        + json.dumps(pass_result, ensure_ascii=False)
    )
    pending = [_pending_call("write_file", "c1", write_args)]

    state = manager.create(session_id, task)
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(
        state, "c1", "write_file",
        json.dumps(write_args, ensure_ascii=False), index=0,
    )
    manager.tool_executing(state, "c1")
    manager.tool_finished(state, "c1", "executed", record_output)

    # 工作区在崩溃后被外部修改，快照无法证明当前状态。
    (root / "calc.py").write_text("tampered\n", encoding="utf-8")
    client = FakeClient()
    calls = _counting_run_tool(monkeypatch)

    with pytest.raises(agent.ResumeBlocked) as excinfo:
        agent.resume_agent(state.run_id, client, FakeSessions())

    assert "工作区" in str(excinfo.value)
    assert calls == []
    assert client.requests == []
    assert manager.load(state.run_id).status is RunStatus.WAITING_APPROVAL


def test_resume_refuses_failed_write_without_snapshot(
    agent_runtime, monkeypatch
):
    _, store, manager = agent_runtime
    session_id = "session-resume-failed-write"
    task = "修复 calc.py"
    pending = [_pending_call(
        "write_file", "c1",
        {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"},
    )]

    state = manager.create(session_id, task)
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(
        state, "c1", "write_file", pending[0]["function"]["arguments"],
        index=0,
    )
    manager.tool_executing(state, "c1")
    manager.tool_finished(
        state, "c1", "raised",
        "工具错误: PermissionError: 当前是只读模式",
    )

    client = FakeClient()
    calls = _counting_run_tool(monkeypatch)

    with pytest.raises(agent.ResumeBlocked) as excinfo:
        agent.resume_agent(state.run_id, client, FakeSessions())

    assert "快照" in str(excinfo.value)
    assert calls == []
    assert client.requests == []
    assert manager.load(state.run_id).status is RunStatus.WAITING_APPROVAL


def test_resume_pending_write_still_uses_state_guard(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    session_id = "session-resume-guard"
    task = "修复 calc.py"
    new_content = "def add(a, b):\n    return a + b\n"
    pending = [_pending_call(
        "write_file", "c1",
        {"path": "calc.py", "content": new_content},
    )]
    original = (root / "calc.py").read_text(encoding="utf-8")

    state = manager.create(session_id, task)
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )

    monkeypatch.setattr(
        agent, "STATE_MANAGER",
        FailingStateManager(manager, {"tool_started"}),
    )
    sessions = FakeSessions()
    client = FakeClient(text_reply("结束"))

    result = agent.resume_agent(state.run_id, client, sessions)

    assert "结束" in result
    assert (root / "calc.py").read_text(encoding="utf-8") == original
    assert "持久化失败" in _tool_messages(sessions)[0]["content"]
    assert manager.load(state.run_id).status is RunStatus.COMPLETED


def test_resume_continues_after_completed_iteration(agent_runtime):
    _, store, manager = agent_runtime
    session_id = "session-resume-next-iteration"
    task = "检查 calc.py"
    tool_call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "list_files", "arguments": "{}"},
    }
    completed_messages = _resume_base_messages(task) + [
        {"role": "assistant", "content": None, "tool_calls": [tool_call]},
        {"role": "tool", "tool_call_id": "call_1", "content": '["calc.py"]'},
    ]

    state = manager.create(session_id, task)
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=completed_messages,
        pending_tool_calls=[],
        next_tool_index=0,
        event_type="iteration.completed",
    )

    client = FakeClient(text_reply("继续完成"))
    sessions = FakeSessions()
    result = agent.resume_agent(state.run_id, client, sessions)

    assert result == "继续完成"
    assert len(client.requests) == 1
    assert len([
        message for message in sessions.data
        if message.get("role") == "user"
    ]) == 1
    iteration_events = [
        event["payload"].get("step")
        for event in manager.store.list_events(state.run_id)
        if event["event_type"] == "run.iteration"
    ]
    assert 2 in iteration_events
    assert manager.load(state.run_id).status is RunStatus.COMPLETED


def test_resume_retries_current_iteration_without_duplicating_task(
    agent_runtime, monkeypatch
):
    _, store, manager = agent_runtime
    session_id = "session-resume-iteration"
    task = "检查 calc.py"

    state = manager.create(session_id, task)
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    # 模拟模型调用前中断：最新事件是 run.iteration，没有待执行工具。

    client = FakeClient(text_reply("继续完成"))
    sessions = FakeSessions()
    result = agent.resume_agent(state.run_id, client, sessions)

    assert result == "继续完成"
    assert len([
        message for message in sessions.data
        if message.get("role") == "user"
    ]) == 1
    assert manager.load(state.run_id).status is RunStatus.COMPLETED


# ------------------------------------------------------ 人工处理与收尾策略
def test_manual_confirmed_execution_after_uncommitted_journal(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    session_id = "session-manual-executed"
    task = "修复 calc.py"
    new_content = "def add(a, b):\n    return a + b\n"
    write_args = {"path": "calc.py", "content": new_content}

    write_output = agent.run_tool(
        "write_file", write_args, allow_write=True
    )
    record_output = _verification_output(write_output)
    pending = [_pending_call("write_file", "c1", write_args)]

    state = manager.create(session_id, task)
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(
        state, "c1", "write_file",
        json.dumps(write_args, ensure_ascii=False), index=0,
    )
    manager.tool_executing(state, "c1")
    # 文件已写入，但 tool_finished 尚未提交。

    calls = _counting_run_tool(monkeypatch)
    with pytest.raises(agent.ResumeBlocked):
        agent.resume_agent(state.run_id, FakeClient(), FakeSessions())

    assert calls == []
    assert manager.load(state.run_id).status is RunStatus.WAITING_APPROVAL
    assert (root / "calc.py").read_text(encoding="utf-8") == new_content

    with pytest.raises(agent.ApprovalError):
        agent.confirm_tool_executed(state.run_id, "c1", "done")

    updated = agent.confirm_tool_executed(
        state.run_id, "c1", record_output
    )
    assert updated.status is RunStatus.INTERRUPTED
    record = store.get_tool(state.run_id, "c1")
    assert record.phase is ToolPhase.SUCCEEDED
    assert "备份位置" in json.loads(record.result_json)["output"]

    result = agent.resume_agent(
        state.run_id,
        FakeClient(text_reply("修复完成")),
        FakeSessions(),
    )
    assert calls == []
    assert (root / "calc.py").read_text(encoding="utf-8") == new_content
    assert "Python 验证成功" in result
    assert manager.load(state.run_id).status is RunStatus.COMPLETED


def test_manual_not_executed_retries_write_after_workspace_check(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    session_id = "session-manual-retry"
    task = "修复 calc.py"
    original = (root / "calc.py").read_text(encoding="utf-8")
    new_content = "def add(a, b):\n    # fixed\n    return a + b\n"
    pending = [_pending_call(
        "write_file", "c1",
        {"path": "calc.py", "content": new_content},
    )]

    state = manager.create(session_id, task)
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(
        state, "c1", "write_file",
        pending[0]["function"]["arguments"], index=0,
    )
    manager.tool_executing(state, "c1")

    calls = _counting_run_tool(monkeypatch)
    with pytest.raises(agent.ResumeBlocked):
        agent.resume_agent(state.run_id, FakeClient(), FakeSessions())

    with pytest.raises(agent.ApprovalError):
        agent.confirm_tool_not_executed(
            state.run_id, "c1", expected_content="wrong"
        )

    updated = agent.confirm_tool_not_executed(
        state.run_id, "c1", expected_content=original
    )
    assert updated.status is RunStatus.INTERRUPTED
    assert store.get_tool(state.run_id, "c1").phase is ToolPhase.MANUAL_RETRY

    monkeypatch.setattr(agent, "execute_tests", lambda: {
        "status": "PASS",
        "passed": True,
        "returncode": 0,
        "test_count": 2,
        "output": "Ran 2 tests - OK",
    })
    result = agent.resume_agent(
        state.run_id,
        FakeClient(text_reply("修复完成")),
        FakeSessions(),
    )

    assert calls == [(
        "write_file",
        {"path": "calc.py", "content": new_content},
    )]
    assert (root / "calc.py").read_text(encoding="utf-8") == new_content
    assert "Python 验证成功" in result
    assert store.get_tool(state.run_id, "c1").phase is ToolPhase.SUCCEEDED


def test_manual_not_executed_rejects_when_workspace_matches_target(
    agent_runtime,
):
    root, store, manager = agent_runtime
    new_content = "def add(a, b):\n    return a + b\n"
    write_args = {"path": "calc.py", "content": new_content}
    agent.run_tool("write_file", write_args, allow_write=True)

    pending = [_pending_call("write_file", "c1", write_args)]
    state = manager.create("session-manual-reject", "修复 calc.py")
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages("修复 calc.py")
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages("修复 calc.py", pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(
        state, "c1", "write_file",
        json.dumps(write_args, ensure_ascii=False), index=0,
    )
    manager.tool_executing(state, "c1")
    manager.wait_for_approval(state, "副作用未知")

    with pytest.raises(agent.ApprovalError, match="目标内容|已经执行"):
        agent.confirm_tool_not_executed(
            state.run_id, "c1", verified=True
        )

    assert store.get_tool(state.run_id, "c1").phase is ToolPhase.EXECUTING


def test_non_verifiable_tool_requires_manual_verified_retry(
    agent_runtime, monkeypatch
):
    _, store, manager = agent_runtime
    session_id = "session-manual-ppt"
    pending = [_pending_call(
        "generate_ppt", "c1",
        {"filename": "a.pptx", "slides": [{"title": "x"}]},
    )]

    state = manager.create(session_id, "生成 PPT")
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages("生成 PPT")
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages("生成 PPT", pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )

    calls = _counting_run_tool(monkeypatch)
    with pytest.raises(agent.ResumeBlocked) as excinfo:
        agent.resume_agent(state.run_id, FakeClient(), FakeSessions())

    assert "人工处理" in str(excinfo.value)
    assert calls == []
    assert manager.load(state.run_id).status is RunStatus.WAITING_APPROVAL

    with pytest.raises(agent.ApprovalError, match="verified=True"):
        agent.confirm_tool_not_executed(state.run_id, "c1")

    updated = agent.confirm_tool_not_executed(
        state.run_id, "c1", verified=True
    )
    assert updated.status is RunStatus.INTERRUPTED
    assert store.get_tool(state.run_id, "c1").phase is ToolPhase.MANUAL_RETRY

    executed = []

    def fake_run_tool(name, args, allow_write=False):
        executed.append((name, args))
        return "PPT 已生成"

    monkeypatch.setattr(agent, "run_tool", fake_run_tool)
    result = agent.resume_agent(
        state.run_id,
        FakeClient(text_reply("完成")),
        FakeSessions(),
    )

    assert executed == [(
        "generate_ppt",
        {"filename": "a.pptx", "slides": [{"title": "x"}]},
    )]
    assert "完成" in result
    assert manager.load(state.run_id).status is RunStatus.COMPLETED


def test_corrupted_checkpoint_refuses_resume_without_tool_execution(
    agent_runtime, monkeypatch
):
    root, store, manager = agent_runtime
    session_id = "session-corrupt"
    task = "检查目录"
    pending = [_pending_call("list_files", "c1")]
    original = (root / "calc.py").read_text(encoding="utf-8")

    state = manager.create(session_id, task)
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )

    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE checkpoints SET messages_json = '{'"
        )

    calls = _counting_run_tool(monkeypatch)
    with pytest.raises(agent.ResumeError, match="损坏"):
        agent.resume_agent(state.run_id, FakeClient(), FakeSessions())

    assert calls == []
    assert (root / "calc.py").read_text(encoding="utf-8") == original
    assert manager.load(state.run_id).status is RunStatus.RUNNING


def test_repeated_resume_does_not_repeat_tools(
    agent_runtime, monkeypatch
):
    _, store, manager = agent_runtime
    session_id = "session-repeat"
    task = "检查目录"
    pending = [_pending_call("list_files", "c1")]

    state = manager.create(session_id, task)
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages(task)
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages(task, pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )

    calls = _counting_run_tool(monkeypatch)
    first = agent.resume_agent(
        state.run_id,
        FakeClient(text_reply("完成")),
        FakeSessions(),
    )
    assert first == "完成"
    assert calls == [("list_files", {})]
    assert len(store.load_tools(state.run_id)) == 1

    client = FakeClient()
    with pytest.raises(agent.ResumeError, match="不可恢复"):
        agent.resume_agent(
            state.run_id, client, FakeSessions()
        )

    assert client.requests == []
    assert calls == [("list_files", {})]
    assert len(store.load_tools(state.run_id)) == 1


def test_checkpoint_retention_prunes_only_terminal_runs(tmp_path):
    store = SQLiteStateStore(tmp_path / "state.db")
    manager = StateManager(store)
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
    ]

    running = manager.create("session-running", "task")
    manager.start(running)
    for step in range(1, 5):
        manager.set_iteration(
            running, step, messages=messages
        )
    assert len(store.list_checkpoints(running.run_id)) == 4
    assert store.prune_checkpoints(
        keep_per_run=2, run_id=running.run_id
    ) == 0
    assert len(store.list_checkpoints(running.run_id)) == 4

    finished = manager.create("session-finished", "task")
    manager.start(finished)
    for step in range(1, 5):
        manager.set_iteration(
            finished, step, messages=messages
        )
    manager.finish(finished, "done", messages=messages)

    assert len(store.list_checkpoints(finished.run_id)) == 5
    assert store.prune_checkpoints(keep_per_run=2) == 3
    assert len(store.list_checkpoints(finished.run_id)) == 2
    assert len(store.list_checkpoints(running.run_id)) == 4
    assert store.latest_checkpoint(finished.run_id) is not None


def test_manual_confirmed_execution_rejects_external_change(
    agent_runtime,
):
    root, store, manager = agent_runtime
    new_content = "def add(a, b):\n    # fixed\n    return a + b\n"
    pending = [_pending_call(
        "write_file", "c1",
        {"path": "calc.py", "content": new_content},
    )]

    state = manager.create("session-external", "修复 calc.py")
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages("修复 calc.py")
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages("修复 calc.py", pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(
        state, "c1", "write_file",
        json.dumps(
            {"path": "calc.py", "content": new_content},
            ensure_ascii=False,
        ),
        index=0,
    )
    manager.tool_executing(state, "c1")
    manager.wait_for_approval(state, "副作用未知")

    # 崩溃后文件被外部修改，既不是目标内容，也不是可核对状态。
    (root / "calc.py").write_text(
        "external change\n", encoding="utf-8"
    )

    with pytest.raises(agent.ApprovalError, match="不一致"):
        agent.confirm_tool_executed(state.run_id, "c1", "done")

    assert store.get_tool(state.run_id, "c1").phase is ToolPhase.EXECUTING


def test_abandon_resume_keeps_workspace_and_audit_data(
    agent_runtime,
):
    root, store, manager = agent_runtime
    original = (root / "calc.py").read_text(encoding="utf-8")
    pending = [_pending_call(
        "write_file", "c1",
        {"path": "calc.py", "content": "other\n"},
    )]

    state = manager.create("session-abandon", "修复 calc.py")
    state.metadata["allow_write"] = True
    manager.start(state)
    manager.set_iteration(
        state, 1, messages=_resume_base_messages("修复 calc.py")
    )
    manager.save_checkpoint(
        state,
        messages=_planned_messages("修复 calc.py", pending),
        pending_tool_calls=pending,
        next_tool_index=0,
    )
    manager.tool_started(
        state, "c1", "write_file",
        pending[0]["function"]["arguments"], index=0,
    )
    manager.tool_executing(state, "c1")
    manager.wait_for_approval(state, "副作用未知")

    updated = agent.abandon_resume(
        state.run_id, "人工确认放弃"
    )

    assert updated.status is RunStatus.FAILED
    assert updated.metadata.get("abandoned") is True
    assert (root / "calc.py").read_text(encoding="utf-8") == original
    assert store.latest_checkpoint(state.run_id) is not None
    assert store.load_tools(state.run_id)

    with pytest.raises(agent.ResumeError, match="不可恢复"):
        agent.resume_agent(
            state.run_id, FakeClient(), FakeSessions()
        )
