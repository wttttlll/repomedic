import fnmatch
from contextlib import contextmanager
from pathlib import PurePosixPath

class HookDenied(PermissionError):
    """工具调用被 Hook拒绝。"""


_PROTECTED_BASENAMES = {
    "conftest.py", "pytest.ini", "tox.ini", "noxfile.py",
    "setup.cfg", "pyproject.toml",
}


def _looks_protected(path: str) -> bool:
    """Hook 层的最小防线；最终边界由 Workspace PathPolicy 强制。"""
    value = str(path).replace("\\", "/").strip("/")
    parts = PurePosixPath(value).parts
    if any(part in {"tests", "test", "testing"} for part in parts):
        return True
    name = parts[-1] if parts else ""
    if name in _PROTECTED_BASENAMES:
        return True
    return fnmatch.fnmatch(name, "test_*.py") or fnmatch.fnmatch(
        name, "*_test.py"
    ) or fnmatch.fnmatch(name, "requirements*.txt")


class HookManager:
    def __init__(self, logger=print):
        self.logger = logger

    def pre_tool_use(self, name, arguments, *, allow_write):
        """工具执行前：检查权限。"""

        if name in {"write_file", "apply_patch"}:
            if not allow_write:
                self.logger(f"[PreToolUse] {name}: DENY")
                raise HookDenied("当前会话未授权写入")

        if name == "write_file":
            # 旧兼容模式的路径约束最终由 Workspace PathPolicy/工具层执行；
            # 这里保留最小防线，避免明显测试文件进入执行层。
            path = arguments.get("path")
            if not isinstance(path, str):
                self.logger("[PreToolUse] write_file: DENY")
                raise HookDenied("write_file 缺少有效 path")
            if _looks_protected(path):
                self.logger("[PreToolUse] write_file: DENY")
                raise HookDenied("只允许修改非受保护源码文件")

        if name == "apply_patch":
            diff = arguments.get("diff")
            if not isinstance(diff, str) or not diff.strip():
                self.logger("[PreToolUse] apply_patch: DENY")
                raise HookDenied("apply_patch 缺少有效 diff")

        if name == "generate_ppt":
            if not allow_write:
                self.logger("[PreToolUse] generate_ppt: DENY")
                raise HookDenied("当前会话没有 PPT 写入权限")

        self.logger(f"[PreToolUse] {name}: ALLOW")

    def post_tool_use(self, name, *, success):
        """工具执行后：记录结果，不记录文件内容。"""

        status = "OK" if success else "ERROR"
        self.logger(f"[PostToolUse] {name}: {status}")

    def on_verification_fail(self, status):
        """测试失败或验证环境异常时记录事件。"""

        if status not in {"FAIL", "ERROR", "TIMEOUT"}:
            raise ValueError("不是有效的验证失败状态")

        self.logger(f"[OnVerificationFail] {status}")


    @contextmanager
    def guard(self, name, arguments, *, allow_write):
        """
        统一管理工具执行前后的 Hook。
        PreToolUse:
            执行工具前检查权限。
        PostToolUse:
            工具结束后记录成功或异常。
        """
        # 1. 执行前检查
        self.pre_tool_use(name,arguments,allow_write=allow_write)

        try:
            # 2. 执行真实工具
            yield

        except Exception:
            # 3. 工具执行发生异常
            self.post_tool_use(name,success=False)
            raise

        else:
            # 4. 工具正常返回
            self.post_tool_use(name,success=True)