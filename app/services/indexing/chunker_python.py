"""Python AST 层级切分：module → class → function / method。

层级规则：
- 每个文件一个 ``module`` 切片作为文件级容器（name 为点分模块名，signature 为模块 docstring 首行）；
- 模块级 ``class_definition`` 各成 ``class`` 切片，类内函数为 ``method``；
- 模块级 ``function_definition`` 为 ``function``；
- ``decorated_definition`` 取内层声明，切片跨度包含装饰器行，但 signature 不含装饰器；
- 不递归函数内部，避免把嵌套函数/闭包重复计数（与 Java 侧“不递归成员内部”一致）。
"""

from __future__ import annotations

import re
from pathlib import Path

import tree_sitter_python
from tree_sitter import Language, Parser

from app.services.indexing.chunker import ChunkData, split_fixed

_LANGUAGE = Language(tree_sitter_python.language())
_PARSER = Parser(_LANGUAGE)

DEF_NODE_TYPES = ("class_definition", "function_definition")

_STRING_PREFIX_RE = re.compile(r'^[rRuUbBfF]{0,2}("""|\'\'\'|"|\')')
_TRIPLE_QUOTES = ('"""', "'''")


def _node_text(source: bytes, node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _name_of(source: bytes, node) -> str | None:
    name_node = node.child_by_field_name("name")
    return _node_text(source, name_node) if name_node is not None else None


def _signature_of(source: bytes, node) -> str:
    """取函数体/类体之前的头部文本：``def f(a, b=1) -> int:`` / ``class A(Base):``。"""
    body = node.child_by_field_name("body")
    head_end = body.start_byte if body is not None else node.end_byte
    return source[node.start_byte : head_end].decode("utf-8", errors="replace").strip()


def _module_name(rel_path: str) -> str:
    """相对路径 → 点分模块名；``__init__.py`` 取所在包名。"""
    normalized = rel_path.replace("\\", "/")
    if normalized.endswith(".pyi"):
        normalized = normalized[: -len(".pyi")]
    elif normalized.endswith(".py"):
        normalized = normalized[: -len(".py")]
    parts = [seg for seg in normalized.split("/") if seg]
    if parts and parts[-1] == "__init__" and len(parts) > 1:
        parts = parts[:-1]
    return ".".join(parts) or Path(rel_path).stem


def _module_docstring(source: bytes, root) -> str | None:
    """模块首个语句为字符串字面量时，取其首行作为签名（截断 200 字符）。"""
    first = next((child for child in root.children if child.is_named), None)
    if first is None or first.type != "expression_statement":
        return None
    text = _node_text(source, first).strip()
    match = _STRING_PREFIX_RE.match(text)
    if match is None:
        return None
    body = text[match.end() :]
    for quotes in _TRIPLE_QUOTES:
        if body.endswith(quotes):
            body = body[: -len(quotes)]
            break
    body = body.strip().strip("\"'").strip()
    first_line = body.splitlines()[0].strip() if body else ""
    return first_line[:200] or None


def _unwrap(node) -> tuple[object | None, object]:
    """``decorated_definition`` → (内层声明, 起始节点)；其余节点原样返回。"""
    if node.type == "decorated_definition":
        def_node = next(
            (child for child in node.children if child.type in DEF_NODE_TYPES), None
        )
        if def_node is not None:
            decorator = next(
                (child for child in node.children if child.type == "decorator"), node
            )
            return def_node, decorator
    return node, node


def chunk_python_file(
    path: str, source: str, rel_path: str
) -> tuple[list[ChunkData], list[ChunkData], bool]:
    """解析单个 Python 文件，返回 (ast_chunks, fixed_chunks, parse_ok)。

    解析失败时 ast_chunks 为空、parse_ok=False，fixed_chunks 仍作为兜底产出。
    """
    fixed_chunks = split_fixed(source)
    source_bytes = source.encode("utf-8")

    try:
        tree = _PARSER.parse(source_bytes)
    except Exception:
        return [], fixed_chunks, False

    root = tree.root_node
    if root.has_error:
        return [], fixed_chunks, False

    ast_chunks: list[ChunkData] = []
    counter = {"idx": 0, "temp": 0}

    def new_temp_key() -> str:
        key = f"temp-{counter['temp']}"
        counter["temp"] += 1
        return key

    def add(
        def_node,
        start_node,
        chunk_type: str,
        signature: str | None,
        parent_temp_key: str | None,
        owner_name: str | None,
        temp_key: str | None = None,
    ) -> None:
        # 有装饰器时切片从装饰器开始，否则就是声明自身
        content = (
            _node_text(source_bytes, def_node)
            if start_node is def_node
            else _span_text(start_node, def_node)
        )
        ast_chunks.append(
            ChunkData(
                chunk_type=chunk_type,
                name=_name_of(source_bytes, def_node),
                signature=signature,
                content=content,
                start_line=start_node.start_point[0] + 1,
                end_line=def_node.end_point[0] + 1,
                strategy="ast",
                parent_temp_key=parent_temp_key,
                chunk_index=counter["idx"],
                owner_name=owner_name,
                temp_key=temp_key,
            )
        )
        counter["idx"] += 1

    def _span_text(start_node, end_node) -> str:
        return source_bytes[start_node.start_byte : end_node.end_byte].decode(
            "utf-8", errors="replace"
        )

    def visit_body(block, parent_temp_key: str, container_name: str, in_class: bool) -> None:
        for child in block.children:
            if child.type not in DEF_NODE_TYPES and child.type != "decorated_definition":
                continue
            def_node, start_node = _unwrap(child)
            if def_node is None:
                continue
            signature = _signature_of(source_bytes, def_node)
            if def_node.type == "class_definition":
                temp_key = new_temp_key()
                add(
                    def_node,
                    start_node,
                    "class",
                    signature,
                    parent_temp_key,
                    owner_name=_name_of(source_bytes, def_node),
                    temp_key=temp_key,
                )
                body = def_node.child_by_field_name("body")
                if body is not None:
                    visit_body(
                        body,
                        temp_key,
                        _name_of(source_bytes, def_node) or "",
                        True,
                    )
            elif def_node.type == "function_definition":
                add(
                    def_node,
                    start_node,
                    "method" if in_class else "function",
                    signature,
                    parent_temp_key,
                    owner_name=container_name,
                )
                # 不递归函数内部，避免嵌套函数/闭包重复计数

    # 文件级 module 切片
    module_name = _module_name(rel_path)
    module_temp = new_temp_key()
    ast_chunks.append(
        ChunkData(
            chunk_type="module",
            name=module_name,
            signature=_module_docstring(source_bytes, root),
            content=source,
            start_line=1,
            end_line=max(1, len(source.splitlines())),
            strategy="ast",
            parent_temp_key=None,
            chunk_index=counter["idx"],
            owner_name=module_name,
            temp_key=module_temp,
        )
    )
    counter["idx"] += 1

    visit_body(root, module_temp, module_name, False)
    return ast_chunks, fixed_chunks, True
