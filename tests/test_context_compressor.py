"""增量上下文压缩：事务提交、质量校验与失败回退测试。"""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from context.context_compressor import (
    ContextBudgetError,
    ContextCompressor,
    SummaryValidationError,
)
from context.context_manager import ContextManager

SESSION_ID = "a" * 32


# ---------------------------------------------------------------- 测试工具
class FakeCompletions:
    """按顺序返回预设摘要；异常项直接抛出，模拟 API 失败。"""

    def __init__(self, results, usage=None):
        self.results = list(results)
        self.usage = usage
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)

        if isinstance(result, Exception):
            raise result

        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=result),
                )
            ],
            usage=self.usage,
        )


class FakeClient:
    def __init__(self, results, usage=None):
        self.completions = FakeCompletions(results, usage)
        self.chat = SimpleNamespace(completions=self.completions)


def make_messages(turn_count: int, *, with_tool: bool = False) -> list[dict]:
    messages = [{"role": "system", "content": "系统提示"}]

    for index in range(turn_count):
        messages.append(
            {
                "role": "user",
                "content": f"第{index}轮任务：" + "细节" * 80,
            }
        )

        if with_tool and index == 0:
            messages.append(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": "{}",
                            },
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "content": "文件内容",
                }
            )

        messages.append(
            {"role": "assistant", "content": f"第{index}轮回复"}
        )

    return messages


@pytest.fixture
def compressor(tmp_path):
    selector = ContextManager(max_turns=2, max_chars=5000)
    return ContextCompressor(
        memory_dir=tmp_path / "summary_data",
        selector=selector,
        total_budget=10_000,
        max_summary_chars=1_200,
        batch_chars=150,
    )


def write_state(compressor, messages, covered, summary, digest=None):
    turns = compressor._split_turns(messages)
    state = {
        "covered_turns": covered,
        "summary": summary,
        "digest": digest or compressor._digest(turns, covered),
    }
    path = compressor._path(SESSION_ID)
    path.write_text(
        json.dumps(state, ensure_ascii=False),
        encoding="utf-8",
    )
    return path, state


def read_state(compressor):
    return json.loads(
        compressor._path(SESSION_ID).read_text(encoding="utf-8")
    )


def spy_save(monkeypatch, compressor):
    saved = []
    original = compressor._save

    def wrapper(session_id, state):
        saved.append(copy.deepcopy(state))
        original(session_id, state)

    monkeypatch.setattr(compressor, "_save", wrapper)
    return saved


def has_summary_message(messages):
    return any(
        "程序生成的较早对话摘要" in str(m.get("content", ""))
        for m in messages
    )


# ---------------------------------------------------------------- 事务式压缩
def test_second_batch_failure_keeps_old_summary(
    compressor, monkeypatch
):
    messages = make_messages(6)  # 最近 2 轮保留，cutoff = 4
    path, old_state = write_state(
        compressor, messages, covered=2, summary="旧摘要"
    )
    saved = spy_save(monkeypatch, compressor)

    # 剩余 2 轮各成一批：第一批成功，第二批 API 异常
    client = FakeClient(["新摘要", RuntimeError("API 失败")])

    result = compressor.build(
        SESSION_ID, messages, client=client, model="mock"
    )

    # 第一批结果不能落盘
    assert saved == []
    assert read_state(compressor) == old_state

    # 安全回退复用已通过校验的摘要（旧摘要 + 第一批已归档内容），
    # 而不是直接丢掉被裁剪的历史
    assert has_summary_message(result)
    assert "新摘要" in result[1]["content"]
    assert result[2:] == compressor.selector.build(messages)[1:]
    assert len(client.completions.calls) == 2

    # 增量机制仍然生效：只摘要未归档轮次，并把已保存摘要作为起点
    first_prompt = client.completions.calls[0]["messages"][1]["content"]
    assert "旧摘要" in first_prompt
    assert "第2轮任务" in first_prompt
    assert "第0轮任务" not in first_prompt

    # 第二批使用内存中尚未提交的摘要
    second_prompt = client.completions.calls[1]["messages"][1]["content"]
    assert "新摘要" in second_prompt


def test_all_batches_succeed_saves_once(compressor, monkeypatch):
    messages = make_messages(5)  # cutoff = 3
    path = compressor._path(SESSION_ID)
    saved = spy_save(monkeypatch, compressor)

    client = FakeClient(["摘要一", "摘要二", "摘要三"])

    result = compressor.build(
        SESSION_ID, messages, client=client, model="mock"
    )

    assert len(saved) == 1
    assert len(client.completions.calls) == 3

    state = read_state(compressor)
    assert state["covered_turns"] == 3
    assert state["summary"] == "摘要三"

    turns = compressor._split_turns(messages)
    assert state["digest"] == compressor._digest(turns, 3)

    assert result[0] == messages[0]
    assert has_summary_message(result)


# ---------------------------------------------------------------- 质量校验
def test_summary_missing_key_constraint_refuses_fallback(
    compressor, monkeypatch
):
    messages = make_messages(4)  # cutoff = 2
    messages[1]["content"] = (
        "必须保留 demo_repo/app.py 里的 handler，不能删除。"
    )
    saved = spy_save(monkeypatch, compressor)

    # 摘要完全丢失文件标识，且没有旧摘要可以安全回退
    client = FakeClient(["用户讨论了代码修改。"])

    with pytest.raises(ContextBudgetError, match="拒绝静默裁剪"):
        compressor.build(
            SESSION_ID, messages, client=client, model="mock"
        )

    assert saved == []
    assert not compressor._path(SESSION_ID).exists()
    assert len(client.completions.calls) == 1


def test_summary_keeps_key_constraint(compressor, monkeypatch):
    messages = make_messages(4)
    messages[1]["content"] = (
        "必须保留 demo_repo/app.py 里的 handler，不能删除。"
    )

    client = FakeClient(
        [
            "用户要求保留 demo_repo/app.py 的 handler。",
            "用户要求保留 demo_repo/app.py 的 handler。",
        ]
    )

    result = compressor.build(
        SESSION_ID, messages, client=client, model="mock"
    )

    state = read_state(compressor)
    assert state["summary"] == "用户要求保留 demo_repo/app.py 的 handler。"
    assert has_summary_message(result)


def test_unverifiable_semantic_constraint_is_not_claimed(
    compressor
):
    messages = make_messages(2)
    turns = compressor._split_turns(messages)
    turns[0][0]["content"] = "必须小心处理这段逻辑。"

    # 没有可校验标识：不误报失败，也不会被标记为通过
    verified, unverified = compressor._validate_summary(
        "摘要", turns[:1]
    )
    assert verified == 0
    assert unverified == 1


def test_negation_conflict_is_rejected(compressor):
    messages = make_messages(2)
    turns = compressor._split_turns(messages)
    turns[0][0]["content"] = "禁止修改 auth.py"

    # 否定约束不能被摘要改写成肯定要求
    with pytest.raises(SummaryValidationError, match="冲突"):
        compressor._validate_summary("需要修改 auth.py", turns[:1])

    verified, unverified = compressor._validate_summary(
        "不要修改 auth.py", turns[:1]
    )
    assert (verified, unverified) == (1, 0)


def test_require_conflict_is_rejected(compressor):
    messages = make_messages(2)
    turns = compressor._split_turns(messages)
    turns[0][0]["content"] = "必须修改 auth.py"

    with pytest.raises(SummaryValidationError, match="冲突"):
        compressor._validate_summary("禁止修改 auth.py", turns[:1])


def test_keep_conflict_is_rejected(compressor):
    messages = make_messages(2)
    turns = compressor._split_turns(messages)
    turns[0][0]["content"] = "必须保留 auth.py"

    # “保留”约束不能被摘要改写成删除
    with pytest.raises(SummaryValidationError, match="冲突"):
        compressor._validate_summary("删除 auth.py", turns[:1])

    verified, unverified = compressor._validate_summary(
        "保留 auth.py", turns[:1]
    )
    assert (verified, unverified) == (1, 0)


def test_task_status_conflict_is_rejected(compressor):
    messages = make_messages(2)
    turns = compressor._split_turns(messages)
    turns[0][0]["content"] = "TODO: 修复 auth.py"

    # 未完成任务不能被摘要标记为已完成
    with pytest.raises(SummaryValidationError, match="冲突"):
        compressor._validate_summary("auth.py 已修复", turns[:1])


def test_ambiguous_semantics_are_not_marked_verified(compressor):
    messages = make_messages(2)
    turns = compressor._split_turns(messages)
    turns[0][0]["content"] = "禁止修改 auth.py"

    # 只提到文件、没有表达约束方向：不报错，但也不标记为通过
    verified, unverified = compressor._validate_summary(
        "auth.py 是入口文件", turns[:1]
    )
    assert verified == 0
    assert unverified == 1


def test_empty_and_overlong_summary_rejected(compressor):
    messages = make_messages(2)
    turns = compressor._split_turns(messages)

    with pytest.raises(SummaryValidationError):
        compressor._validate_summary("   ", turns)

    with pytest.raises(SummaryValidationError):
        compressor._validate_summary(
            "长" * (compressor.max_summary_chars + 1), turns
        )


def test_overlong_summary_keeps_old_state(compressor, monkeypatch):
    messages = make_messages(4)  # cutoff = 2
    _, old_state = write_state(
        compressor, messages, covered=1, summary="旧摘要"
    )

    client = FakeClient(["长" * 1_300])

    result = compressor.build(
        SESSION_ID, messages, client=client, model="mock"
    )

    assert read_state(compressor) == old_state
    assert has_summary_message(result)
    assert "旧摘要" in result[1]["content"]


# ---------------------------------------------------------------- Digest
def test_digest_mismatch_regenerates_from_scratch(
    compressor, monkeypatch
):
    messages = make_messages(6)  # cutoff = 4
    write_state(
        compressor,
        messages,
        covered=2,
        summary="过期摘要",
        digest="f" * 64,
    )
    saved = spy_save(monkeypatch, compressor)

    client = FakeClient(["摘要一", "摘要二", "摘要三", "摘要四"])

    result = compressor.build(
        SESSION_ID, messages, client=client, model="mock"
    )

    # 从第 0 轮重新摘要，而不是复用前缀
    assert len(client.completions.calls) == 4
    first_prompt = client.completions.calls[0]["messages"][1]["content"]
    assert "过期摘要" not in first_prompt

    state = read_state(compressor)
    assert state["covered_turns"] == 4
    assert state["summary"] == "摘要四"
    assert state["digest"] == compressor._digest(
        compressor._split_turns(messages), 4
    )
    assert len(saved) == 1
    assert has_summary_message(result)


# ---------------------------------------------------------------- 失败回退
def test_fallback_keeps_full_session_and_tool_pairs(compressor):
    messages = make_messages(6, with_tool=True)
    client = FakeClient([RuntimeError("API 失败")])

    result = compressor.build(
        SESSION_ID, messages, client=client, model="mock"
    )

    assert result == compressor.selector.build(messages)
    assert result[0] == messages[0]
    assert not has_summary_message(result)

    # Tool Call / Tool Result 仍然配对，当前轮次完整保留
    tool_call_ids = {
        call["id"]
        for message in result
        for call in (message.get("tool_calls") or [])
    }
    tool_result_ids = {
        message["tool_call_id"]
        for message in result
        if message.get("role") == "tool"
    }
    assert tool_call_ids == tool_result_ids

    current_turn = [
        message
        for message in result
        if message.get("role") == "user"
    ][-1]
    assert current_turn == messages[-2]


def test_fallback_refuses_to_drop_early_constraint(compressor):
    messages = make_messages(6)  # 最近 2 轮保留，早期约束会被裁掉
    messages[1]["content"] = "禁止修改 auth.py"
    client = FakeClient([RuntimeError("API 失败")])

    with pytest.raises(ContextBudgetError, match="auth.py"):
        compressor.build(
            SESSION_ID, messages, client=client, model="mock"
        )

    # 没有落盘，也没有假装回退成功
    assert not compressor._path(SESSION_ID).exists()


def test_fallback_uses_valid_old_summary_to_keep_constraint(
    compressor,
):
    messages = make_messages(6)
    messages[1]["content"] = "禁止修改 auth.py"
    write_state(
        compressor,
        messages,
        covered=1,
        summary="用户禁止修改 auth.py。",
    )

    client = FakeClient([RuntimeError("API 失败")])

    result = compressor.build(
        SESSION_ID, messages, client=client, model="mock"
    )

    assert has_summary_message(result)
    assert "禁止修改 auth.py" in result[1]["content"]
    assert result[2:] == compressor.selector.build(messages)[1:]


def test_fallback_rejects_conflicting_old_summary(compressor):
    messages = make_messages(6)
    messages[1]["content"] = "禁止修改 auth.py"
    write_state(
        compressor,
        messages,
        covered=1,
        summary="需要修改 auth.py。",
    )

    client = FakeClient([RuntimeError("API 失败")])

    # 旧摘要本身与用户约束冲突，不能拿来安全回退
    with pytest.raises(ContextBudgetError, match="拒绝静默裁剪"):
        compressor.build(
            SESSION_ID, messages, client=client, model="mock"
        )


def test_fallback_refuses_unverifiable_dropped_constraint(compressor):
    messages = make_messages(6)
    messages[1]["content"] = "必须小心处理旧逻辑"
    client = FakeClient([RuntimeError("API 失败")])

    # 没有标识也没有摘要，无法证明约束仍被保留
    with pytest.raises(ContextBudgetError, match="拒绝静默裁剪"):
        compressor.build(
            SESSION_ID, messages, client=client, model="mock"
        )


def test_unfittable_context_raises_explicit_error(tmp_path):
    selector = ContextManager(max_turns=2, max_chars=300)
    compressor = ContextCompressor(
        memory_dir=tmp_path / "summary_data",
        selector=selector,
        total_budget=1_000,
        max_summary_chars=100,
        batch_chars=100,
    )
    messages = [
        {"role": "system", "content": "系统提示"},
        {"role": "user", "content": "超长" * 500},
    ]

    with pytest.raises(ContextBudgetError, match="无法从完整 Session"):
        compressor.build(
            SESSION_ID,
            messages,
            client=FakeClient([]),
            model="mock",
        )


# ---------------------------------------------------------------- Micro Compact
def make_tool_heavy_messages(
    turn_count: int = 4,
    tool_chars: int = 2_000,
) -> list[dict]:
    messages = [{"role": "system", "content": "系统提示"}]

    for index in range(turn_count):
        call_id = f"call_{index}"
        messages.append(
            {"role": "user", "content": f"第{index}轮任务"}
        )
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": "{}",
                        },
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": f"[{index}]" + chr(65 + index) * tool_chars,
            }
        )
        messages.append(
            {"role": "assistant", "content": f"第{index}轮回复"}
        )

    return messages


def make_wide_compressor(tmp_path, **kwargs):
    selector = ContextManager(max_turns=10, max_chars=50_000)
    options = {
        "memory_dir": tmp_path / "summary_data",
        "selector": selector,
        "total_budget": 60_000,
        "max_summary_chars": 1_200,
        "batch_chars": 12_000,
        "micro_keep_recent_tool_results": 1,
        "micro_tool_max_chars": 400,
    }
    options.update(kwargs)
    return ContextCompressor(**options)


def test_micro_compact_reduces_context_and_keeps_session(tmp_path):
    messages = make_tool_heavy_messages(4)
    messages[1]["content"] = "禁止修改 auth.py"
    snapshot = copy.deepcopy(messages)

    off = make_wide_compressor(
        tmp_path / "off", micro_compact=False
    )
    before = off.build(
        SESSION_ID, messages, client=FakeClient([]), model="mock"
    )

    on = make_wide_compressor(tmp_path / "on")
    after = on.build(
        SESSION_ID, messages, client=FakeClient([]), model="mock"
    )

    # 原始 Session 完全不变
    assert messages == snapshot

    # 上下文副本明显变小
    before_chars = on._size(before)
    after_chars = on._size(after)
    assert after_chars < before_chars * 0.75

    # 角色顺序、Tool Call / Tool Result 配对不变
    assert [m["role"] for m in after] == [
        m["role"] for m in before
    ]
    call_ids = {
        call["id"]
        for message in after
        for call in (message.get("tool_calls") or [])
    }
    result_ids = {
        message["tool_call_id"]
        for message in after
        if message.get("role") == "tool"
    }
    assert call_ids == result_ids

    # 用户约束原样保留
    assert any(
        message.get("content") == "禁止修改 auth.py"
        for message in after
    )

    tool_contents = [
        message["content"]
        for message in after
        if message.get("role") == "tool"
    ]

    # 最近两条工具结果（含当前轮次）不精简
    assert tool_contents[-1].startswith("[3]")
    assert tool_contents[-2].startswith("[2]")

    # 更旧的工具输出被精简，保留首尾
    assert "Micro Compact" in tool_contents[0]
    assert "Micro Compact" in tool_contents[1]
    assert tool_contents[0].startswith("[0]")
    assert len(tool_contents[0]) < 500


def test_micro_compact_and_main_token_stats(tmp_path):
    messages = make_tool_heavy_messages(4)
    compressor = make_wide_compressor(tmp_path)

    compressor.build(
        SESSION_ID, messages, client=FakeClient([]), model="mock"
    )

    report = compressor.token_report()
    assert report["micro_compactions"] == 1
    assert report["micro_trimmed_messages"] == 2
    assert report["micro_saved_chars"] > 0

    compressor.record_main_usage(
        SimpleNamespace(prompt_tokens=100, completion_tokens=20)
    )
    compressor.record_main_usage(
        SimpleNamespace(prompt_tokens=50, completion_tokens=10)
    )

    report = compressor.token_report()
    assert report["main_input"] == 150
    assert report["main_output"] == 30
    assert report["total_tokens"] == 180


def test_summary_usage_and_compaction_stats(compressor):
    messages = make_messages(5)  # cutoff = 3，每轮一批
    usage = SimpleNamespace(prompt_tokens=11, completion_tokens=7)
    client = FakeClient(
        ["摘要一", "摘要二", "摘要三"], usage=usage
    )

    compressor.build(
        SESSION_ID, messages, client=client, model="mock"
    )

    report = compressor.token_report()
    assert report["summary_calls"] == 3
    assert report["summary_input"] == 33
    assert report["summary_output"] == 21
    assert report["compactions"] == 1
    assert report["total_tokens"] == 54


def test_micro_compact_does_not_bypass_constraint_validation(
    compressor,
):
    messages = make_messages(4)
    messages[1]["content"] = "禁止修改 auth.py"

    # 摘要把否定约束改写成肯定要求：仍必须拒绝
    client = FakeClient(["需要修改 auth.py"])

    with pytest.raises(ContextBudgetError, match="auth.py"):
        compressor.build(
            SESSION_ID, messages, client=client, model="mock"
        )

    assert compressor.token_report()["compactions"] == 0
    assert not compressor._path(SESSION_ID).exists()


def test_micro_compact_protects_constraint_anchor_tool_output(
    tmp_path,
):
    messages = make_tool_heavy_messages(4)
    messages[1]["content"] = "禁止修改 auth.py"
    messages[7]["content"] = "[1]auth.py " + "B" * 2_000

    compressor = make_wide_compressor(tmp_path)
    result = compressor.build(
        SESSION_ID, messages, client=FakeClient([]), model="mock"
    )

    tool_contents = [
        message["content"]
        for message in result
        if message.get("role") == "tool"
    ]

    # 含 auth.py 的旧工具输出保持原样，其余旧输出仍可精简
    assert tool_contents[1] == messages[7]["content"]
    assert "Micro Compact" in tool_contents[0]
    assert compressor.token_report()["micro_trimmed_messages"] == 1


def test_micro_compact_keeps_constraint_after_compression(tmp_path):
    messages = make_tool_heavy_messages(6)
    messages[1]["content"] = "禁止修改 auth.py"
    selector = ContextManager(max_turns=4, max_chars=50_000)
    compressor = make_wide_compressor(
        tmp_path, selector=selector
    )

    client = FakeClient(
        ["用户禁止修改 auth.py。", "用户禁止修改 auth.py。"]
    )

    result = compressor.build(
        SESSION_ID, messages, client=client, model="mock"
    )

    summary_text = "\n".join(
        message["content"]
        for message in result
        if message.get("role") == "user"
    )
    assert "禁止修改 auth.py" in summary_text
    assert compressor.token_report()["micro_trimmed_messages"] > 0


def test_oversized_current_turn_tool_output_is_trimmed_before_selector(
    compressor,
):
    """当前轮工具输出本身超预算时，不能被 Selector 直接拒绝。"""
    before_selector = {
        "status": "FAIL",
        "passed": False,
        "returncode": 1,
        "test_count": 2,
        "output": "x" * 50_000,
    }
    messages = [
        {"role": "system", "content": "系统提示"},
        {"role": "user", "content": "修复 calc.py"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call_big",
                "type": "function",
                "function": {
                    "name": "run_tests",
                    "arguments": "{}",
                },
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "call_big",
            "content": json.dumps(before_selector),
        },
    ]
    original = copy.deepcopy(messages)

    result = compressor.build(
        SESSION_ID, messages, client=None, model="mock"
    )

    assert messages == original
    tool_messages = [m for m in result if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "call_big"
    assert "Context 已截断超大工具输出" in tool_messages[0]["content"]
    assistant = [
        m for m in result
        if m.get("role") == "assistant" and m.get("tool_calls")
    ]
    assert assistant[0]["tool_calls"][0]["id"] == "call_big"
