"""Java AST 层级切分：class / interface / enum → method / constructor。

层级规则：class / interface / enum 各成一个类型级切片；其下 method / constructor
各成成员级切片，通过 parent_temp_key 关联父类型（入库时映射为真实 parent_chunk_id）。
"""

from __future__ import annotations

import tree_sitter_java
from tree_sitter import Language, Parser

from app.services.indexing.chunker import ChunkData, split_fixed

_LANGUAGE = Language(tree_sitter_java.language())
_PARSER = Parser(_LANGUAGE)

TYPE_NODE_TYPES = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
}
MEMBER_NODE_TYPES = {
    "method_declaration": "method",
    "constructor_declaration": "constructor",
}


def _node_text(source: bytes, node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _name_of(source: bytes, node) -> str | None:
    name_node = node.child_by_field_name("name")
    return _node_text(source, name_node) if name_node is not None else None


def _signature_of(source: bytes, node) -> str:
    """取方法体/类体之前的头部文本，即修饰符 + 返回类型 + 名称 + 参数。"""
    body = node.child_by_field_name("body")
    head_end = body.start_byte if body is not None else node.end_byte
    return source[node.start_byte : head_end].decode("utf-8", errors="replace").strip()


def chunk_java_file(
    path: str, source: str
) -> tuple[list[ChunkData], list[ChunkData], bool]:
    """解析单个 Java 文件，返回 (ast_chunks, fixed_chunks, parse_ok)。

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

    def add(
        node,
        chunk_type: str,
        parent_temp_key: str | None,
        owner_name: str | None,
        temp_key: str | None = None,
    ) -> None:
        ast_chunks.append(
            ChunkData(
                chunk_type=chunk_type,
                name=_name_of(source_bytes, node),
                signature=_signature_of(source_bytes, node),
                content=_node_text(source_bytes, node),
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                strategy="ast",
                parent_temp_key=parent_temp_key,
                chunk_index=counter["idx"],
                owner_name=owner_name,
                temp_key=temp_key,
            )
        )
        counter["idx"] += 1

    def visit(node, parent_temp_key: str | None, enclosing_type_name: str | None) -> None:
        if node.type in TYPE_NODE_TYPES:
            temp_key = f"temp-{counter['temp']}"
            counter["temp"] += 1
            name = _name_of(source_bytes, node)
            add(node, TYPE_NODE_TYPES[node.type], parent_temp_key, owner_name=name, temp_key=temp_key)
            for child in node.children:
                visit(child, temp_key, name)
        elif node.type in MEMBER_NODE_TYPES:
            add(node, MEMBER_NODE_TYPES[node.type], parent_temp_key, owner_name=enclosing_type_name)
            # 不递归成员内部，避免把局部类/匿名类误当切片
        else:
            for child in node.children:
                visit(child, parent_temp_key, enclosing_type_name)

    for child in root.children:
        visit(child, None, None)

    return ast_chunks, fixed_chunks, True
