"""Parse pytest/unittest/Python tracebacks into repository frames."""
from __future__ import annotations

import re
from pathlib import Path

from .models import TraceFrame, TracebackInfo


_FILE_FRAME = re.compile(
    r'File "(?P<file>[^"]+)", line (?P<line>\d+), in (?P<func>.+)'
)
_PYTEST_FRAME = re.compile(
    r"^(?P<file>[^\s:]+\.py):(?P<line>\d+): in (?P<func>.+)$"
)
_PYTEST_LOCATION = re.compile(
    r"^(?P<file>[^\s:]+\.py):(?P<line>\d+):\s+"
    r"(?P<exc>[A-Za-z_][\w.]*(?:Error|Exception|Warning)?)$"
)
_TEST_ID = re.compile(
    r"^(?:FAILED|ERROR)\s+(?P<id>[^\s]+(?:::\S+)?)"
)
_EXCEPTION = re.compile(
    r"^(?P<type>[A-Za-z_][\w.]*(?:Error|Exception|Warning|"
    r"AssertionError|StopIteration|KeyboardInterrupt))\s*:?\s*(?P<msg>.*)$"
)
_EXTERNAL_MARKERS = (
    "site-packages", "dist-packages", "/lib/python", "\\lib\\python",
    "/usr/lib/", "\\usr\\lib\\", "<frozen importlib", "pluggy",
    "_pytest", "unittest/case.py", "unittest\\case.py",
)


def _relative(path: str, workspace_root: Path | None) -> str:
    raw = path.replace("\\", "/")
    if raw.startswith("/workspace/"):
        return raw[len("/workspace/"):]
    if workspace_root is not None:
        try:
            return Path(raw).resolve().relative_to(
                Path(workspace_root).resolve()
            ).as_posix()
        except (OSError, ValueError):
            pass
    return raw.lstrip("./")


def _is_repo(path: str, known_files: set[str] | None) -> bool:
    lowered = path.lower()
    if any(marker.lower() in lowered for marker in _EXTERNAL_MARKERS):
        return False
    if known_files is None:
        return not path.startswith("/") and ".." not in Path(path).parts
    return path in known_files


def parse_traceback(
    text: str,
    *,
    workspace_root: Path | None = None,
    known_files: set[str] | None = None,
) -> TracebackInfo:
    text = text or ""
    frames: list[TraceFrame] = []
    test_ids: list[str] = []
    exception_type = ""
    message = ""
    assertion = ""
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if stripped.startswith("E   "):
            stripped = stripped[4:].strip()
        match = _FILE_FRAME.search(line)
        if match is None:
            match = _PYTEST_FRAME.match(stripped)
        if match is not None:
            relative = _relative(match.group("file"), workspace_root)
            frames.append(TraceFrame(
                file_path=relative,
                line=int(match.group("line")),
                function=match.group("func").strip(),
                in_repository=_is_repo(relative, known_files),
            ))
            continue
        location = _PYTEST_LOCATION.match(stripped)
        if location is not None:
            relative = _relative(location.group("file"), workspace_root)
            frames.append(TraceFrame(
                file_path=relative,
                line=int(location.group("line")),
                function="",
                in_repository=_is_repo(relative, known_files),
            ))
            continue
        test = _TEST_ID.match(stripped)
        if test is not None:
            test_ids.append(test.group("id"))
        if stripped.startswith("E   assert") or stripped.startswith(
            "AssertionError"
        ):
            assertion = stripped[:500]
        exception = _EXCEPTION.match(stripped)
        if exception is not None:
            exception_type = exception.group("type")
            message = exception.group("msg").strip()[:1000]
    # 同一路径/行去重，保留首次出现顺序。
    seen = set()
    ordered = []
    for frame in frames:
        key = (frame.file_path, frame.line, frame.function)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(frame)
    return TracebackInfo(
        exception_type=exception_type,
        message=message,
        frames=tuple(ordered),
        test_ids=tuple(dict.fromkeys(test_ids)),
        assertion=assertion,
    )
