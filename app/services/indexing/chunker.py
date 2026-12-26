"""切片公共模型与 fixed 固定切分基线（语言无关）。

Java / Python 的 AST 解析分别在 ``chunker_java.py`` / ``chunker_python.py``，
由 ``languages.py`` 按语言调度；这里只保留两边共用的数据结构与 fixed 切片。

enhanced_text：向量化输入 = 语义前缀（[类型: 所属容器] 签名） + 原文。
"""

from __future__ import annotations

from dataclasses import dataclass

# fixed 基线窗口参数：每片 40 行，相邻重叠 10 行
WINDOW_LINES = 40
OVERLAP_LINES = 10


@dataclass
class ChunkData:
    """单个切片的中间表示（入库前）。"""

    chunk_type: str
    name: str | None
    signature: str | None
    content: str
    start_line: int
    end_line: int
    strategy: str
    parent_temp_key: str | None
    chunk_index: int
    # 成员切片的所属容器名（Java 为类名，Python 为类名或模块点分名），用于增强文本
    owner_name: str | None = None
    temp_key: str | None = None    # 类型级切片自身的临时键，供入库时映射子切片的父 id

    @property
    def enriched_text(self) -> str:
        """拼接语义前缀后的向量化输入文本。"""
        if self.chunk_type == "fixed":
            prefix = f"[fixed: {self.start_line}-{self.end_line}]"
        else:
            owner = self.owner_name or self.name or ""
            label = f"[{self.chunk_type}: {owner}]" if owner else f"[{self.chunk_type}]"
            prefix = f"{label} {self.signature}".strip() if self.signature else label
        return f"{prefix}\n{self.content}"


def split_fixed(source: str) -> list[ChunkData]:
    """按固定行窗口切分，作为 AST 切分的对照组基线（与语言无关）。"""
    lines = source.splitlines()
    chunks: list[ChunkData] = []
    if not lines:
        return chunks

    step = WINDOW_LINES - OVERLAP_LINES
    start = 0
    idx = 0
    while start < len(lines):
        end = min(start + WINDOW_LINES, len(lines))
        chunks.append(
            ChunkData(
                chunk_type="fixed",
                name=None,
                signature=None,
                content="\n".join(lines[start:end]),
                start_line=start + 1,
                end_line=end,
                strategy="fixed",
                parent_temp_key=None,
                chunk_index=idx,
                owner_name=None,
            )
        )
        idx += 1
        if end >= len(lines):
            break
        start += step
    return chunks
