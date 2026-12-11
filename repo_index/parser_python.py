"""Python ast parser for repository indexing (no import/exec)."""
from __future__ import annotations

import ast
import hashlib
from pathlib import Path
from typing import Iterable

from .models import (
    CallSite,
    ImportBinding,
    ParsedFile,
    Symbol,
    stable_symbol_id,
)


def module_name_for(file_path: str) -> str:
    path = Path(file_path.replace("\\", "/"))
    parts = list(path.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _CallCollector(ast.NodeVisitor):
    def __init__(self, lines: list[str]):
        self.lines = lines
        self.calls: list[CallSite] = []
        self.inherits: list[tuple[str, str]] = []

    def visit_Call(self, node: ast.Call):
        try:
            expression = ast.unparse(node.func)
        except Exception:
            expression = ""
        if isinstance(node.func, ast.Name):
            name = node.func.id
            receiver = None
        elif isinstance(node.func, ast.Attribute):
            name = node.func.attr
            try:
                receiver = ast.unparse(node.func.value)
            except Exception:
                receiver = None
        else:
            name = expression
            receiver = None
        self.calls.append(CallSite(
            expression=expression,
            name=name,
            receiver=receiver,
            line=getattr(node, "lineno", 0),
        ))
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        # 嵌套函数的调用由嵌套符号自己记录；不要归到外层函数。
        return

    def visit_AsyncFunctionDef(self, node):
        return

    def visit_ClassDef(self, node):
        return


class _Parser(ast.NodeVisitor):
    def __init__(
        self,
        file_path: str,
        module_name: str,
        source: str,
        content_hash: str,
    ):
        self.file_path = file_path
        self.module_name = module_name
        self.source = source
        self.lines = source.splitlines()
        self.content_hash = content_hash
        self.symbols: list[Symbol] = []
        self.imports: list[ImportBinding] = []
        self.calls: list[CallSite] = []
        self.inherits: list[tuple[str, str]] = []
        self.scope: list[tuple[str, str, str]] = []

    def _segment(self, node) -> tuple[int, int, str]:
        if isinstance(node, ast.Module):
            return 1, len(self.lines), self.source
        start = getattr(node, "lineno", 1)
        end = getattr(node, "end_lineno", start)
        text = "\n".join(self.lines[start - 1:end])
        return start, end, text

    def _add_symbol(
        self,
        node,
        name: str,
        kind: str,
        signature: str,
    ) -> Symbol:
        if self.scope:
            prefix = ".".join(item[0] for item in self.scope)
            qualified = f"{self.module_name}.{prefix}.{name}"
        elif kind == "module":
            qualified = self.module_name
        else:
            qualified = f"{self.module_name}.{name}"
        start, end, text = self._segment(node)
        parent_id = self.scope[-1][2] if self.scope else None
        symbol = Symbol(
            symbol_id=stable_symbol_id(
                self.file_path, qualified, kind
            ),
            file_path=self.file_path,
            qualified_name=qualified,
            kind=kind,
            start_line=start,
            end_line=end,
            signature=signature,
            content_hash=_sha(text),
            parent_id=parent_id,
            module_name=self.module_name,
            docstring=ast.get_docstring(node) or "",
            decorators=tuple(
                ast.unparse(item) for item in getattr(node, "decorator_list", [])
            ),
            source_text=text,
        )
        self.symbols.append(symbol)
        return symbol

    def visit_Module(self, node: ast.Module):
        self._add_symbol(
            node, self.module_name or "__module__", "module",
            f"module {self.module_name}",
        )
        for statement in node.body:
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                self._visit_import(statement)
            self.visit(statement)

    def _visit_import(self, node):
        if isinstance(node, ast.Import):
            for alias in node.names:
                self.imports.append(ImportBinding(
                    module=alias.name,
                    name=None,
                    alias=alias.asname or alias.name.split(".")[0],
                    level=0,
                    line=node.lineno,
                ))
            return
        module = node.module or ""
        for alias in node.names:
            self.imports.append(ImportBinding(
                module=module,
                name=alias.name,
                alias=alias.asname or alias.name,
                level=node.level,
                line=node.lineno,
            ))

    def visit_ClassDef(self, node: ast.ClassDef):
        symbol = self._add_symbol(
            node, node.name, "class",
            f"class {node.name}",
        )
        for base in node.bases:
            try:
                expression = ast.unparse(base)
            except Exception:
                expression = ""
            self.inherits.append((symbol.qualified_name, expression))
        self.scope.append((node.name, "class", symbol.symbol_id))
        for statement in node.body:
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                self._visit_import(statement)
            self.visit(statement)
        self.scope.pop()

    def _function(self, node, *, asynchronous: bool):
        in_class = bool(self.scope and self.scope[-1][1] == "class")
        kind = (
            "async_method" if asynchronous and in_class
            else "method" if in_class
            else "async_function" if asynchronous
            else "function"
        )
        try:
            args = ast.unparse(node.args)
        except Exception:
            args = ""
        prefix = "async def" if asynchronous else "def"
        symbol = self._add_symbol(
            node, node.name, kind, f"{prefix} {node.name}({args})"
        )
        self.scope.append((node.name, "function", symbol.symbol_id))
        collector = _CallCollector(self.lines)
        for statement in node.body:
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                self._visit_import(statement)
            collector.visit(statement)
        self.calls.extend(collector.calls)
        # 嵌套函数/类继续建立符号。
        for statement in node.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.visit(statement)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._function(node, asynchronous=False)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._function(node, asynchronous=True)


def parse_python_file(
    file_path: str,
    source: str,
    content_hash: str,
) -> ParsedFile:
    module_name = module_name_for(file_path)
    try:
        tree = ast.parse(source, filename=file_path)
    except (SyntaxError, ValueError) as exc:
        return ParsedFile(
            file_path=file_path,
            module_name=module_name,
            content_hash=content_hash,
            symbols=(),
            imports=(),
            calls=(),
            inherits=(),
            parse_error=f"{type(exc).__name__}: {exc}",
        )
    parser = _Parser(file_path, module_name, source, content_hash)
    parser.visit(tree)
    return ParsedFile(
        file_path=file_path,
        module_name=module_name,
        content_hash=content_hash,
        symbols=tuple(parser.symbols),
        imports=tuple(parser.imports),
        calls=tuple(parser.calls),
        inherits=tuple(parser.inherits),
    )
