"""语言注册表：扩展名 → 语言 → 解析器，统一文件发现与解析调度。

设计要点：
- 语言判定只有这一处真相，``code_file.language`` 与 Chroma metadata 都从这里取值；
- 扫描先按目录名剪枝再按扩展名匹配，避免 ``.venv/site-packages`` 拖慢扫描；
- 未知语言/未实现语言只告警跳过，不让服务起不来。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from app.config import settings
from app.services.indexing.chunker import ChunkData
from app.services.indexing.chunker_java import chunk_java_file
from app.services.indexing.chunker_python import chunk_python_file


@dataclass(frozen=True)
class LanguageSpec:
    """单个语言的解析与派生口径（节点类型映射由各 chunker 自己维护）。"""

    name: str
    extensions: tuple[str, ...]
    branch_keywords: tuple[str, ...]
    tag_decorators: tuple[str, ...]


@dataclass(frozen=True)
class SourceFile:
    """待解析的源文件。"""

    abs_path: str
    rel_path: str      # 正斜杠归一，与 code_file.path 口径一致
    language: str


JAVA_SPEC = LanguageSpec(
    name="java",
    extensions=(".java",),
    branch_keywords=("if", "for", "while", "switch", "catch"),
    tag_decorators=("Deprecated", "FunctionalInterface", "SerializedName"),
)

PYTHON_SPEC = LanguageSpec(
    name="python",
    extensions=(".py", ".pyi"),
    branch_keywords=("if", "elif", "for", "while", "except", "with", "and", "or", "case"),
    tag_decorators=(
        "dataclass",
        "property",
        "staticmethod",
        "classmethod",
        "abstractmethod",
        "cached_property",
        "app.route",
    ),
)

LANGUAGE_SPECS: dict[str, LanguageSpec] = {
    JAVA_SPEC.name: JAVA_SPEC,
    PYTHON_SPEC.name: PYTHON_SPEC,
}

_EXTENSION_TO_LANGUAGE = {
    ext: spec.name for spec in LANGUAGE_SPECS.values() for ext in spec.extensions
}


def detect_language(path: str) -> str | None:
    """按扩展名判断语言；``.pyi`` 存根默认不索引（可用配置打开）。"""
    suffix = Path(path).suffix.lower()
    language = _EXTENSION_TO_LANGUAGE.get(suffix)
    if language == "python" and suffix == ".pyi" and not settings.index_python_stubs:
        return None
    return language


def get_spec(language: str | None) -> LanguageSpec:
    """取语言规格；空值/未知语言回退到 Java（保持旧调用方行为）。"""
    return LANGUAGE_SPECS.get((language or "java").lower(), JAVA_SPEC)


def enabled_specs() -> list[LanguageSpec]:
    """按 ``INDEX_LANGUAGES`` 解析启用的语言；全部非法时回退为全量。"""
    configured = settings.enabled_languages
    unknown = [name for name in configured if name not in LANGUAGE_SPECS]
    if unknown:
        print(f"[索引] 忽略未支持的语言：{', '.join(unknown)}")

    specs = [LANGUAGE_SPECS[name] for name in configured if name in LANGUAGE_SPECS]
    return specs or list(LANGUAGE_SPECS.values())


def discover_files(
    root: str | Path,
    specs: list[LanguageSpec] | None = None,
    exclude_dirs: set[str] | None = None,
) -> list[SourceFile]:
    """递归扫描仓库，返回按相对路径排序的源文件列表。"""
    base = Path(root)
    specs = specs if specs is not None else enabled_specs()
    excluded = (
        exclude_dirs if exclude_dirs is not None else settings.exclude_dir_names
    ) | {".git"}
    ext_map = {ext: spec.name for spec in specs for ext in spec.extensions}

    found: list[SourceFile] = []
    for dirpath, dirnames, filenames in os.walk(base):
        # 先剪枝，避免进入 .venv / node_modules 这类大目录
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in excluded)
        for filename in sorted(filenames):
            suffix = Path(filename).suffix.lower()
            language = ext_map.get(suffix)
            if language is None:
                continue
            if suffix == ".pyi" and not settings.index_python_stubs:
                continue
            abs_path = Path(dirpath) / filename
            found.append(
                SourceFile(
                    abs_path=str(abs_path),
                    rel_path=abs_path.relative_to(base).as_posix(),
                    language=language,
                )
            )
    found.sort(key=lambda item: item.rel_path)
    return found


def parse_file(
    spec: LanguageSpec, path: str, rel_path: str, source: str
) -> tuple[list[ChunkData], list[ChunkData], bool]:
    """按语言调度到对应解析器，统一返回 (ast_chunks, fixed_chunks, parse_ok)。"""
    if spec.name == "java":
        return chunk_java_file(path, source)
    if spec.name == "python":
        return chunk_python_file(path, source, rel_path)
    raise ValueError(f"未实现的语言解析器：{spec.name}")
