"""Static import/call/inheritance resolution with explicit confidence."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

from .models import Edge, ParsedFile, Symbol


@dataclass(frozen=True)
class UnresolvedReference:
    source_symbol_id: str
    expression: str
    file_path: str
    line: int
    reason: str


@dataclass(frozen=True)
class ResolutionResult:
    edges: tuple[Edge, ...]
    unresolved: tuple[UnresolvedReference, ...]


def _is_test_file(path: str) -> bool:
    parts = PurePosixPath(path).parts
    name = parts[-1] if parts else ""
    return (
        any(part in {"tests", "test", "testing"} for part in parts)
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


class Resolver:
    def __init__(self, files: dict[str, ParsedFile]):
        self.files = files
        self.module_files: dict[str, str] = {
            item.module_name: path for path, item in files.items()
        }
        self.module_symbols: dict[str, Symbol] = {}
        self.symbols: dict[str, Symbol] = {}
        self.symbols_by_file: dict[str, list[Symbol]] = {}
        self.by_qualified: dict[str, Symbol] = {}
        for item in files.values():
            for symbol in item.symbols:
                self.symbols[symbol.symbol_id] = symbol
                self.symbols_by_file.setdefault(path := symbol.file_path, []).append(symbol)
                self.by_qualified[symbol.qualified_name] = symbol
                if symbol.kind == "module":
                    self.module_symbols[symbol.module_name] = symbol
        self.edges: list[Edge] = []
        self.unresolved: list[UnresolvedReference] = []

    def resolve(self) -> ResolutionResult:
        for path, parsed in self.files.items():
            module_symbol = self.module_symbols.get(parsed.module_name)
            if module_symbol is None:
                continue
            for symbol in parsed.symbols:
                if symbol.kind == "module":
                    continue
                if symbol.parent_id:
                    self._edge(
                        symbol.parent_id, symbol.symbol_id,
                        "CONTAINS", path, symbol.start_line,
                    )
                else:
                    self._edge(
                        module_symbol.symbol_id, symbol.symbol_id,
                        "CONTAINS", path, symbol.start_line,
                    )
            bindings = self._import_bindings(parsed)
            for import_ in parsed.imports:
                target = self._resolve_import_module(parsed, import_)
                if target and target in self.module_symbols:
                    self._edge(
                        module_symbol.symbol_id,
                        self.module_symbols[target].symbol_id,
                        "IMPORTS", path, import_.line,
                    )
            for qualified, base_expr in parsed.inherits:
                owner = self.by_qualified.get(qualified)
                if owner is None:
                    continue
                target = self._resolve_name(
                    parsed, bindings, base_expr.split(".")[-1],
                    line=owner.start_line, owner=owner,
                )
                if target is not None:
                    self._edge(
                        owner.symbol_id, target.symbol_id,
                        "INHERITS", path, owner.start_line,
                        1.0, "inheritance-name",
                    )
                else:
                    self.unresolved.append(UnresolvedReference(
                        owner.symbol_id, base_expr, path,
                        owner.start_line, "无法解析基类",
                    ))

            for call in parsed.calls:
                owner = self._owner_for_line(parsed, call.line)
                if owner is None:
                    continue
                target = self._resolve_call(
                    parsed, bindings, call, owner
                )
                if target is None:
                    self.unresolved.append(UnresolvedReference(
                        owner.symbol_id, call.expression, path,
                        call.line, "无法静态解析调用目标",
                    ))
                    continue
                relation = (
                    "TEST_REFERENCES"
                    if _is_test_file(path)
                    and not _is_test_file(target.symbol.file_path)
                    else "CALLS"
                )
                self._edge(
                    owner.symbol_id, target.symbol.symbol_id, relation,
                    path, call.line, target.confidence, target.method,
                )
        return ResolutionResult(
            edges=tuple(self.edges),
            unresolved=tuple(self.unresolved),
        )

    def _edge(
        self,
        source_id: str,
        target_id: str,
        relation: str,
        file_path: str,
        line: int,
        confidence: float = 1.0,
        method: str = "ast",
    ) -> None:
        if source_id == target_id:
            return
        self.edges.append(Edge(
            source_symbol_id=source_id,
            target_symbol_id=target_id,
            relation_type=relation,
            source_file=file_path,
            source_line=line,
            confidence=confidence,
            resolution_method=method,
        ))

    def _owner_for_line(
        self, parsed: ParsedFile, line: int
    ) -> Symbol | None:
        candidates = [
            symbol for symbol in parsed.symbols
            if symbol.kind != "module"
            and symbol.start_line <= line <= symbol.end_line
        ]
        if not candidates:
            return None
        return min(
            candidates,
            key=lambda item: item.end_line - item.start_line,
        )

    def _import_bindings(
        self, parsed: ParsedFile
    ) -> dict[str, tuple[str, str | None, int]]:
        result: dict[str, tuple[str, str | None, int]] = {}
        for item in parsed.imports:
            module = item.module
            if item.level:
                module = (
                    self._resolve_import_module(parsed, item)
                    or module
                )
            if item.name is None:
                result[item.alias] = (module, None, item.level)
                continue
            # from pkg import module 也可能绑定到模块而非符号。
            qualified_module = f"{module}.{item.name}"
            if qualified_module in self.module_files:
                result[item.alias] = (
                    qualified_module, None, item.level
                )
            else:
                result[item.alias] = (
                    module, item.name, item.level
                )
        return result

    def _resolve_import_module(
        self, parsed: ParsedFile, import_
    ) -> str | None:
        if import_.level == 0:
            return import_.module if import_.module in self.module_files else None
        module_parts = parsed.module_name.split(".")
        current_file = parsed.file_path.endswith("__init__.py")
        base = module_parts if current_file else module_parts[:-1]
        drop = import_.level - 1
        if drop > 0:
            base = base[:-drop] if drop <= len(base) else []
        candidate = ".".join(
            [*base] + ([import_.module] if import_.module else [])
        )
        return candidate if candidate in self.module_files else None

    def _resolve_name(
        self,
        parsed: ParsedFile,
        bindings: dict,
        name: str,
        *,
        line: int,
        owner: Symbol,
    ) -> Symbol | None:
        # 1) enclosing class method
        parent_id = owner.parent_id
        while parent_id:
            parent = self.symbols.get(parent_id)
            if parent is None:
                break
            if parent.kind == "class":
                target = self.by_qualified.get(f"{parent.qualified_name}.{name}")
                if target is not None:
                    return target
            parent_id = parent.parent_id
        # 2) same file: module-level definitions, then any unique
        local = [
            symbol for symbol in self.symbols_by_file.get(
                parsed.file_path, []
            )
            if symbol.name == name and symbol.kind != "module"
        ]
        top = [symbol for symbol in local if symbol.parent_id is None]
        if len(top) == 1:
            return top[0]
        if len(local) == 1:
            return local[0]
        # 3) import binding
        binding = bindings.get(name)
        if binding is not None:
            module, imported_name, level = binding
            if imported_name is None:
                target = self.module_symbols.get(module)
                if target is not None:
                    return target
            else:
                target = self.by_qualified.get(f"{module}.{imported_name}")
                if target is not None:
                    return target
                target = self.module_symbols.get(f"{module}.{imported_name}")
                if target is not None:
                    return target
        # 4) qualified name from other file is not guessed.
        return None

    def _resolve_call(self, parsed, bindings, call, owner):
        receiver = call.receiver
        if receiver in {"self", "cls"}:
            parent_id = owner.parent_id
            while parent_id:
                parent = self.symbols.get(parent_id)
                if parent and parent.kind == "class":
                    target = self.by_qualified.get(
                        f"{parent.qualified_name}.{call.name}"
                    )
                    if target:
                        return _Resolved(target, 1.0, "self-method")
                parent_id = parent.parent_id if parent else None
            return None
        if receiver and "." not in receiver:
            binding = bindings.get(receiver)
            if binding is not None:
                module, imported_name, _ = binding
                module_name = (
                    module if imported_name is None
                    else module
                )
                target = self.by_qualified.get(
                    f"{module_name}.{call.name}"
                )
                if target is not None:
                    return _Resolved(target, 0.9, "module-attribute")
                target = self.module_symbols.get(module_name)
                if target is not None:
                    return _Resolved(target, 0.6, "module-heuristic")
                return None
        target = self._resolve_name(
            parsed, bindings, call.name, line=call.line, owner=owner
        )
        if target is not None:
            return _Resolved(target, 1.0, "name-resolution")
        return None


@dataclass(frozen=True)
class _Resolved:
    symbol: Symbol
    confidence: float
    method: str
