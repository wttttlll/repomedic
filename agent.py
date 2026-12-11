"""RepoMedic CLI 入口与向后兼容接口。

核心逻辑在 core/ 和 tools/：
- core.runner: Agent Loop
- core.tool_dispatcher: Hook / MCP / Sub-agent 路由
- core.repair: 快照、重试与回滚
- core.verification: Docker 测试证据校验
- tools.local_tools: 本地文件工具
- tools.definitions: Function Calling Schema

保留原 run_agent / run_tool / execute_tests 等入口，以兼容现有测试和 Benchmark。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from config import (
    BASE,
    ROOT,
    CODE_SKILL_ALLOWLIST,
    ENABLE_PPT,
    MAX_FILE_BYTES,
    MAX_STEPS,
    MAX_REPAIR_ATTEMPTS,
    MAX_DELEGATIONS_PER_TASK,
    SUBAGENT_MAX_STEPS,
    SUBAGENT_MAX_TOOL_CALLS,
    SUBAGENT_REQUEST_TIMEOUT,
    MCP_REMOTE_TOOLS,
    PPT_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    WORKSPACE_SYSTEM_PROMPT,
)
from context.context_compressor import ContextCompressor
from context.context_manager import ContextManager
from core.repair import restore_file
from core.runner import (
    AgentServices,
    ResumeBlocked,
    ResumeError,
    resume_agent as _resume_agent_loop,
    run_agent as _run_agent_loop,
)
from core.test_runner import run_unittest
from core.verification import checked_test_result as _verify_result
from core.verification import execute_tests as _docker_execute_tests
from hooks.hook_manager import HookManager
from sessions.session_manager import SessionManager
from skills.skill_loader import SkillLoader, format_skill_context
from state import ApprovalError, SQLiteStateStore, StateManager
from subagents.test_analyst import TestAnalystSubAgent
from tools.definitions import TOOLS
from tools.local_tools import run_tool as _run_local_tool
from tools.repo_tools import RepoWorkspaceTools
from repo_index.indexer import RepositoryIndex
from repo_index.tools import RepositoryIndexTools
from verification.evidence import EvidenceWriter
from verification.executor import DockerPytestExecutor
from verification.baseline import Verifier
from workspace.manager import GitWorkspaceManager, Workspace
from workspace.patch import PatchTransaction
from workspace.spec import WorkspaceSpec
from core.patch_controller import PatchController

SKILL_ALLOWLIST = (
    CODE_SKILL_ALLOWLIST | {"ppt-generator"}
    if ENABLE_PPT
    else CODE_SKILL_ALLOWLIST
)
SKILL_LOADER = SkillLoader(
    BASE / "skills",
    allowlist=SKILL_ALLOWLIST,
)
HOOKS = HookManager()
CONTEXT = ContextManager(max_turns=4, max_chars=37000)
COMPRESSOR = ContextCompressor(
    memory_dir=BASE / "data" / "summary_data",
    selector=CONTEXT,
    total_budget=40_000,
    max_summary_chars=1_200,
)
STATE_STORE = SQLiteStateStore(BASE / "data" / "state_data" / "agent_state.db")

STATE_MANAGER = StateManager(STATE_STORE)

# 兼容层：这些 wrapper 读取 agent 模块的当前全局引用。
# 现有单元测试对 agent.ROOT / agent.run_tool / agent.execute_tests 的 patch 仍能生效。
def _checked_test_result(value: object) -> dict:
    return _verify_result(value)


def execute_tests() -> dict:
    return _docker_execute_tests(ROOT, runner=run_unittest, checked_result=_checked_test_result)


def restore_original(
    content: bytes,
    *,
    expected_current: bytes | None = None,
) -> None:
    restore_file(ROOT, content, expected_current=expected_current)


def run_tool(name: str, args: dict, allow_write: bool = False) -> str:
    return _run_local_tool(
        name,
        args,
        allow_write=allow_write,
        root=ROOT,
        base=BASE,
        max_file_bytes=MAX_FILE_BYTES,
        execute_tests=execute_tests,
    )


def _build_services(
    workspace: Workspace | None = None,
    state=None,
    test_executor=None,
) -> AgentServices:
    """每次调用时读取模块全局，保持测试对 agent.* 的 patch 生效。"""
    system_prompt = SYSTEM_PROMPT
    root = workspace.worktree_path if workspace else ROOT
    repo_tools = None
    controller = None
    evidence = None
    repo_index = None
    index_tools = None
    run_tool_fn = run_tool
    execute_tests_fn = execute_tests

    if workspace is not None:
        system_prompt += "\n\n" + WORKSPACE_SYSTEM_PROMPT
        executor = test_executor or DockerPytestExecutor(
            image=workspace.spec.test_image
        )
        evidence = EvidenceWriter(
            workspace.spec.artifacts_root
            or (BASE / "data" / "artifacts"),
            workspace,
        )
        verifier = Verifier(workspace, executor)
        persist = None
        if state is not None and STATE_MANAGER is not None:
            def persist(patch, patch_state, detail):
                detail = dict(detail or {})
                detail["diff"] = patch.diff
                detail["base_revision"] = patch.base_revision
                STATE_MANAGER.record_patch_transaction(
                    state,
                    patch_id=patch.patch_id,
                    patch_state=patch_state.value,
                    base_commit=patch.base_commit,
                    patch_sha256=patch.digest,
                    files=list(patch.files),
                    detail=detail,
                )
        transaction = PatchTransaction(
            workspace,
            max_patch_bytes=workspace.spec.max_patch_bytes,
            max_patch_files=workspace.spec.max_patch_files,
            on_state=persist,
        )
        controller = PatchController(
            workspace,
            transaction=transaction,
            verifier=verifier,
            evidence=evidence,
            max_attempts=MAX_REPAIR_ATTEMPTS,
            persist=persist,
        )
        if state is not None and STATE_MANAGER is not None:
            controller.load_transactions = (
                lambda: STATE_MANAGER.load_patch_transactions(state)
            )
        repo_tools = RepoWorkspaceTools(
            workspace, executor=executor
        )
        artifacts_root = (
            workspace.spec.artifacts_root
            or (BASE / "data" / "artifacts")
        )
        index_db = (
            Path(artifacts_root) / workspace.run_id
            / "index" / "repo_index.sqlite3"
        )
        repo_index = RepositoryIndex(workspace, index_db)
        index_tools = RepositoryIndexTools(repo_index)

        def workspace_run_tool(name, args, allow_write=False):
            return _run_local_tool(
                name,
                args,
                allow_write=allow_write,
                root=root,
                base=BASE,
                max_file_bytes=MAX_FILE_BYTES,
                execute_tests=execute_tests_fn,
            )

        def workspace_execute_tests():
            try:
                result = executor.run(
                    workspace,
                    workspace.spec.target_tests,
                    timeout=workspace.spec.test_timeout,
                )
                return result.to_dict()
            except Exception as exc:
                return {
                    "status": "ERROR",
                    "passed": False,
                    "returncode": None,
                    "test_count": 0,
                    "output": f"测试执行失败：{exc}",
                }

        run_tool_fn = workspace_run_tool
        execute_tests_fn = workspace_execute_tests

    if ENABLE_PPT:
        system_prompt += "\n\n" + PPT_SYSTEM_PROMPT

    return AgentServices(
        root=root,
        system_prompt=system_prompt,
        enable_ppt=ENABLE_PPT,
        tools=TOOLS,
        hooks=HOOKS,
        skill_loader=SKILL_LOADER,
        format_skill_context=format_skill_context,
        context=CONTEXT,
        compressor=COMPRESSOR,
        run_tool=run_tool_fn,
        execute_tests=execute_tests_fn,
        restore_original=restore_original,
        checked_test_result=_checked_test_result,
        subagent_cls=TestAnalystSubAgent,
        mcp_remote_tools=MCP_REMOTE_TOOLS,
        max_steps=MAX_STEPS,
        max_repair_attempts=MAX_REPAIR_ATTEMPTS,
        max_delegations=MAX_DELEGATIONS_PER_TASK,
        subagent_max_steps=SUBAGENT_MAX_STEPS,
        subagent_max_tool_calls=SUBAGENT_MAX_TOOL_CALLS,
        subagent_request_timeout=SUBAGENT_REQUEST_TIMEOUT,
        workspace=workspace,
        repo_tools=repo_tools,
        patch_controller=controller,
        evidence_writer=evidence,
        repo_index=repo_index,
        index_tools=index_tools,
        use_patchset=workspace is not None,
    )


def run_agent(
    task: str,
    client,
    sessions: SessionManager,
    session_id: str,
    allow_write: bool = False,
    mcp_tools: list[dict] | None = None,
    mcp_executor=None,
    *,
    workspace_spec=None,
    workspace_manager=None,
    test_executor=None,
) -> str:
    """向后兼容的 Agent API；真正循环由 core.runner.run_agent 执行。"""
    if workspace_spec is not None:
        if workspace_manager is None:
            workspace_manager = GitWorkspaceManager(
                artifacts_root=BASE / "data" / "artifacts"
            )
        return _run_agent_loop(
            task=task,
            client=client,
            sessions=sessions,
            session_id=session_id,
            allow_write=allow_write,
            mcp_tools=mcp_tools,
            mcp_executor=mcp_executor,
            services=None,
            services_factory=lambda workspace, state: _build_services(
                workspace, state, test_executor
            ),
            workspace_spec=workspace_spec,
            workspace_manager=workspace_manager,
            state_manager=STATE_MANAGER,
        )
    return _run_agent_loop(
        task=task,
        client=client,
        sessions=sessions,
        session_id=session_id,
        allow_write=allow_write,
        mcp_tools=mcp_tools,
        mcp_executor=mcp_executor,
        services=_build_services(),
        state_manager=STATE_MANAGER,
    )


def resume_agent(
    run_id: str,
    client,
    sessions: SessionManager,
    allow_write: bool | None = None,
    mcp_tools: list[dict] | None = None,
    mcp_executor=None,
    *,
    workspace_manager=None,
    test_executor=None,
) -> str:
    """恢复已有 Run（同一个 run_id），不重新开始任务。

    无法安全恢复时抛出 ResumeBlocked，并把 Run 标记为
    WAITING_APPROVAL；状态不可恢复时抛出 ResumeError。
    """
    if workspace_manager is None:
        workspace_manager = GitWorkspaceManager(
            artifacts_root=BASE / "data" / "artifacts"
        )
    return _resume_agent_loop(
        run_id=run_id,
        client=client,
        sessions=sessions,
        allow_write=allow_write,
        mcp_tools=mcp_tools,
        mcp_executor=mcp_executor,
        services=None,
        services_factory=lambda workspace, state: _build_services(
            workspace, state, test_executor
        ),
        workspace_manager=workspace_manager,
        state_manager=STATE_MANAGER,
    )


def _load_run_state(run_id: str):
    try:
        state = STATE_MANAGER.load(run_id)
    except (ValueError, KeyError, TypeError) as exc:
        raise ResumeError(
            run_id, f"运行状态数据损坏：{exc}"
        ) from exc
    if state is None:
        raise ResumeError(run_id, "找不到运行记录")
    return state


def confirm_tool_executed(
    run_id: str,
    call_id: str,
    result: str,
    *,
    verified: bool = False,
    success: bool = True,
):
    """人工确认工具已执行并补记结果。

    write_file 会校验目标文件内容与备份/验证信息；
    generate_ppt、MCP 写工具、Shell/未知工具必须显式 verified=True。
    """
    state = _load_run_state(run_id)
    STATE_MANAGER.prepare_manual(state)
    STATE_MANAGER.confirm_tool_executed(
        state,
        call_id,
        result,
        root=ROOT,
        verified=verified,
        success=success,
    )
    return state


def confirm_tool_not_executed(
    run_id: str,
    call_id: str,
    *,
    verified: bool = False,
    expected_content: str | None = None,
):
    """人工确认工具未执行，允许后续 Resume 安全重试。

    write_file 可用 expected_content 校验工作区；无法核对副作用的工具
    必须显式 verified=True。
    """
    state = _load_run_state(run_id)
    STATE_MANAGER.prepare_manual(state)
    STATE_MANAGER.confirm_tool_not_executed(
        state,
        call_id,
        root=ROOT,
        verified=verified,
        expected_content=expected_content,
    )
    return state


def abandon_resume(
    run_id: str,
    reason: str = "人工放弃恢复",
):
    """放弃恢复，不改动工作区，保留 Checkpoint/Tool Journal 审计数据。"""
    state = _load_run_state(run_id)
    STATE_MANAGER.prepare_manual(state)
    STATE_MANAGER.abandon(state, reason)
    return state


def _repair_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="repomedic repair",
        description="在隔离 Git Worktree 中执行证据驱动的多文件修复",
    )
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--issue", required=True)
    parser.add_argument("--base-revision", default="HEAD")
    parser.add_argument(
        "--target-test", action="append", default=[],
        help="目标测试标识，可重复，例如 tests/test_order.py::test_discount",
    )
    parser.add_argument(
        "--regression-test", action="append", default=[],
        help="回归测试标识，可重复；默认尝试 tests/",
    )
    parser.add_argument("--worktree-root", type=Path)
    parser.add_argument("--artifacts-root", type=Path)
    parser.add_argument(
        "--test-image",
        default=os.getenv(
            "REPOMEDIC_TEST_IMAGE", "repomedic-pytest:3.12"
        ),
    )
    parser.add_argument("--test-timeout", type=float, default=120.0)
    parser.add_argument("--hidden-tests", type=Path)
    parser.add_argument("--max-patch-bytes", type=int, default=512_000)
    args = parser.parse_args(argv)

    from openai import OpenAI

    key = os.getenv("apikey") or os.getenv("DEEPSEEK_API_KEY")
    if not key:
        raise SystemExit("请先设置 apikey 或 DEEPSEEK_API_KEY 环境变量")
    if not args.target_test:
        raise SystemExit("repair 模式必须至少指定一个 --target-test")

    repo = args.repo.resolve()
    regression = tuple(args.regression_test)
    if not regression and (repo / "tests").is_dir():
        regression = ("tests",)
    spec = WorkspaceSpec(
        repo_path=repo,
        base_revision=args.base_revision,
        target_tests=tuple(args.target_test),
        regression_tests=regression,
        worktree_root=args.worktree_root,
        artifacts_root=args.artifacts_root,
        test_image=args.test_image,
        test_timeout=args.test_timeout,
        max_patch_bytes=args.max_patch_bytes,
        hidden_tests_path=args.hidden_tests,
    )
    manager = GitWorkspaceManager(
        worktree_root=args.worktree_root,
        artifacts_root=args.artifacts_root,
    )
    client = OpenAI(
        api_key=key,
        base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
    )
    sessions = SessionManager(BASE / "data" / "session_data")
    session_id = sessions.create(SYSTEM_PROMPT)
    try:
        answer = run_agent(
            task=args.issue,
            client=client,
            sessions=sessions,
            session_id=session_id,
            allow_write=True,
            workspace_spec=spec,
            workspace_manager=manager,
        )
    finally:
        client.close()

    print("\nAgent 最终回答：")
    print(answer)
    runs = STATE_MANAGER.store.list_runs(session_id=session_id, limit=1)
    if runs:
        run_id = runs[0].run_id
        print(f"\nRun ID: {run_id}")
        print(
            "Evidence Bundle: "
            f"{args.artifacts_root or (BASE / 'data' / 'artifacts')}"
            f"/{run_id}"
        )
        print(f"Run 状态: {runs[0].status.value} / "
              f"{runs[0].outcome.value}")
    return 0


def _interactive_main() -> None:
    import asyncio
    from openai import OpenAI
    from repomedic_mcp.bridge import run_agent_with_mcp

    key = os.getenv("apikey") or os.getenv("DEEPSEEK_API_KEY")
    if not key:
        raise SystemExit("请先设置 apikey 或 DEEPSEEK_API_KEY 环境变量")

    client = OpenAI(
        api_key=key,
        base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
    )
    sessions = SessionManager(BASE / "data" / "session_data")
    session_id = input("请输入旧 Session ID（直接回车创建新会话）：").strip()
    if session_id:
        try:
            sessions.load(session_id)
        except (FileNotFoundError, ValueError) as exc:
            raise SystemExit(f"无法恢复 Session: {exc}") from exc
    else:
        session_id = sessions.create(SYSTEM_PROMPT)

    print(f"\n当前 Session ID: {session_id}")
    print("输入 exit 结束会话。\n")

    while True:
        try:
            print("请输入任务（支持多行，单独输入 END 结束）：")
            lines = []
            while True:
                line = input()
                if line.strip() == "END":
                    break
                lines.append(line)
            task = "\n".join(lines).strip()

        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            break

        if task.lower() in {"exit", "quit"}:
            print("已退出。")
            break
        if not task:
            continue
        mode = input("请选择模式（1=只读诊断，2=授权修改文件并自动测试）：").strip()
        if mode not in {"1", "2"}:
            print("模式无效，请输入 1 或 2。")
            continue

        try:
            result = asyncio.run(run_agent_with_mcp(
                task=task,
                llm_client=client,
                sessions=sessions,
                session_id=session_id,
                allow_write=(mode == "2"),
                run_agent_fn=run_agent,
                server_path=BASE / "repomedic_mcp" / "server.py",
                repo_root=ROOT,
            ))
            print("\nAgent 最终回答：")
            print(result)
        except Exception as exc:
            import traceback
            traceback.print_exception(exc)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "repair":
        raise SystemExit(_repair_cli(sys.argv[2:]))
    _interactive_main()


if __name__ == "__main__":
    main()
