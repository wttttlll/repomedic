"""稳定逻辑操作标识与幂等键。"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from .tool_specs import IdempotencyStrategy, ToolSpec


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IdempotencyKey:
    run_id: str
    iteration_id: str
    tool_call_id: str
    operation_id: str
    invocation_id: str
    attempt_id: str
    arguments_digest: str
    idempotency_key: str


def _operation_id(
    name: str,
    args: dict,
    *,
    logical_scope: str,
    target_version: str,
) -> str:
    if name == "apply_patch":
        return "patch:" + _sha256(str(args.get("diff", "")))
    if name == "write_file":
        return "write:" + _sha256(
            str(args.get("path", ""))
            + "\0"
            + str(args.get("content", ""))
        )
    if name == "generate_ppt":
        return "ppt:" + _sha256(canonical_json(args))
    if name == "run_tests":
        return "tests:" + _sha256(
            str(args.get("suite", "target")) + "\0" + target_version
        )
    return "op:" + _sha256(
        name + "\0" + canonical_json(args) + "\0"
        + logical_scope + "\0" + target_version
    )


def build_idempotency(
    *,
    run_id: str,
    iteration_id: str,
    tool_call_id: str,
    name: str,
    args: dict,
    spec: ToolSpec,
    target_version: str = "",
    logical_scope: str = "",
    operation_id: str | None = None,
) -> IdempotencyKey:
    arguments_digest = _sha256(
        name + chr(0) + canonical_json(args)
    )
    if operation_id is None:
        # 兼容直接调用；Runner 应显式传入持久化的逻辑操作 ID。
        operation_id = _operation_id(
            name,
            args,
            logical_scope=logical_scope,
            target_version=target_version,
        )
    if spec.idempotency_strategy is IdempotencyStrategy.NONE:
        key = ""
    else:
        key = "idem:" + _sha256(
            run_id + "\0" + operation_id + "\0" + target_version
        )
    return IdempotencyKey(
        run_id=run_id,
        iteration_id=iteration_id,
        tool_call_id=tool_call_id,
        operation_id=operation_id,
        invocation_id=uuid.uuid4().hex,
        attempt_id=uuid.uuid4().hex,
        arguments_digest=arguments_digest,
        idempotency_key=key,
    )
