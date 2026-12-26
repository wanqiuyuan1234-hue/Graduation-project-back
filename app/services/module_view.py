"""模块视图的派生逻辑（纯函数，便于单测与复用）。

这里集中实现 v2 文档里的 C 档规则：
- summary  ← chunk.signature 清洗/截断
- tags     ← 路径段 + 继承关系 + 装饰器/注解白名单 + 类型
- complexity ← 行数 + 分支关键字计数（非严格 McCabe）
- parameters ← signature 括号内按顶层逗号解析（Java / Python 语法分别处理）
- ast_path ← parent_chunk_id 链
- token_count ← content 字符数估算

语言相关口径（分支关键字、装饰器白名单）统一来自 languages.LanguageSpec，
避免在视图层再写一份语言知识。
"""

from __future__ import annotations

import math
import os
import re
from functools import lru_cache
from typing import Iterable

from app.services.indexing.languages import get_spec

MAX_SUMMARY_LEN = 120

CHUNK_TYPE_TO_MODULE_TYPE = {
    "class": "class",
    "interface": "interface",
    "enum": "enum",
    "module": "module",
    "function": "function",
    "method": "function",
    "constructor": "function",
}

_INHERIT_RE = re.compile(r"\b(?:extends|implements)\s+([\w.]+)")
_PY_CLASS_HEAD_RE = re.compile(r"^\s*class\s+\w+\s*")
_DECORATOR_RE = re.compile(r"@([\w.]+)")


def map_module_type(chunk_type: str) -> str:
    """切片类型 → 前端 ModuleType。"""
    return CHUNK_TYPE_TO_MODULE_TYPE.get(chunk_type, "function")


@lru_cache(maxsize=8)
def _branch_re(language: str) -> re.Pattern:
    """按语言的分支关键字构造成复杂度估算用的正则。"""
    keywords = get_spec(language).branch_keywords
    return re.compile(r"\b(" + "|".join(keywords) + r")\b")


def build_summary(
    signature: str | None,
    chunk_type: str,
    name: str | None,
    start_line: int,
    end_line: int,
) -> str:
    """用 signature 生成声明式摘要（不是语义摘要）。

    规则：剔除 `@` 开头的注解/装饰器行 → 折叠空白 → 去掉行尾 `{` → 超长在空格处截断。
    signature 为空（fixed 切片）时按行号兜底。
    """
    if not signature:
        if chunk_type == "fixed":
            return f"固定窗口：第 {start_line}-{end_line} 行"
        return f"{name}（无签名）" if name else chunk_type

    lines = [ln for ln in signature.splitlines() if not ln.strip().startswith("@")]
    s = " ".join(" ".join(lines).split()).rstrip("{").strip()
    if len(s) > MAX_SUMMARY_LEN:
        cut = s[:MAX_SUMMARY_LEN].rsplit(" ", 1)[0]
        s = (cut if cut else s[:MAX_SUMMARY_LEN]) + "…"
    return s or f"{chunk_type} {name or ''}".strip()


def _paren_content(signature: str) -> str | None:
    """取第一对配对括号内的文本（支持嵌套），找不到返回 None。"""
    start = signature.find("(")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(signature)):
        ch = signature[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return signature[start + 1 : i]
    return None


def _split_top_level(raw: str) -> list[str]:
    """按顶层逗号切分参数串（括号/尖括号/方括号内的逗号不算）。"""
    parts: list[str] = []
    depth = 0
    buf = ""
    for ch in raw:
        if ch in "<([":
            depth += 1
        elif ch in ">)]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(buf)
            buf = ""
        else:
            buf += ch
    if buf.strip():
        parts.append(buf)
    return parts


def _leading_decorators(text: str | None) -> set[str]:
    """收集声明开头连续的装饰器名（遇到第一条非装饰器行即停止）。"""
    names: set[str] = set()
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("@"):
            match = _DECORATOR_RE.match(stripped)
            if match:
                names.add(match.group(1))
            continue
        break
    return names


def _python_base_classes(signature: str | None) -> list[str]:
    """``class X(A, pkg.B[T]):`` → ["A", "B"]。"""
    if not signature:
        return []
    head = _PY_CLASS_HEAD_RE.match(signature)
    if head is None:
        return []
    raw = _paren_content(signature[head.end() :])
    if not raw:
        return []
    bases: list[str] = []
    for part in _split_top_level(raw):
        item = part.strip()
        if not item or "=" in item:          # 跳过 metaclass=... 这类关键字参数
            continue
        item = item.split("[")[0].strip()    # 去掉泛型参数
        base = item.split(".")[-1].strip()
        if base and base not in bases:
            bases.append(base)
    return bases


def derive_tags(
    file_path: str,
    signature: str | None,
    chunk_type: str,
    language: str | None = None,
    max_tags: int = 4,
    content: str | None = None,
) -> list[str]:
    """结构化标签：路径末两段 + 继承类型 + 白名单装饰器/注解 + 类型。"""
    tags: list[str] = []
    spec = get_spec(language)

    normalized = file_path.replace("\\", "/")
    dirs = [seg for seg in normalized.split("/")[:-1] if seg]
    # 取最后 1–2 段目录作为业务域线索（如 internal / bind）
    for seg in dirs[-2:]:
        if seg not in tags:
            tags.append(seg)

    if signature:
        if spec.name == "python":
            inherited_list = _python_base_classes(signature)
        else:
            match = _INHERIT_RE.search(signature)
            inherited_list = [match.group(1).split(".")[-1]] if match else []
        for inherited in inherited_list:
            if inherited and inherited not in tags:
                tags.append(inherited)

        if spec.name == "python":
            present = _leading_decorators(content)
            for name in spec.tag_decorators:
                if name in present and f"@{name}" not in tags:
                    tags.append(f"@{name}")
        else:
            for name in spec.tag_decorators:
                if f"@{name}" in signature and f"@{name}" not in tags:
                    tags.append(f"@{name}")

    module_type = map_module_type(chunk_type)
    if module_type not in tags:
        tags.append(module_type)

    return tags[:max_tags]


def estimate_complexity(
    content: str, line_count: int, language: str | None = None
) -> str:
    """复杂度分级：分支关键字数 + 每 50 行折算 1。

    不是严格圈复杂度（不含 &&/||/?: 与嵌套深度），论文中需注明公式。
    分支关键字按语言取（Python 没有 switch/catch，多了 elif/except/and/or）。
    """
    branch_count = len(_branch_re((language or "java").lower()).findall(content))
    score = branch_count + math.ceil(line_count / 50)
    if score <= 5:
        return "low"
    if score <= 15:
        return "medium"
    return "high"


def estimate_token_count(content: str | None) -> int:
    """字符数估算 token（一期），二期改用 tokenizer 精确计数。"""
    if not content:
        return 0
    return max(1, round(len(content) / 4.0))


def _parse_params_java(signature: str) -> list[dict]:
    """Java：``@Anno final String name`` → 类型 + 参数名，必填恒为 True。"""
    raw = _paren_content(signature)
    if raw is None:
        return []

    out: list[dict] = []
    for part in _split_top_level(raw):
        cleaned = re.sub(r"@\w+(\([^)]*\))?", "", part)
        cleaned = re.sub(r"\bfinal\b", "", cleaned)
        tokens = cleaned.strip().split()
        if len(tokens) < 2:
            continue
        out.append(
            {
                "name": tokens[-1].replace("...", "").replace("[]", ""),
                "type": " ".join(tokens[:-1]),
                "required": True,
                "description": "",
                "default": None,
            }
        )
    return out


def _parse_params_python(signature: str) -> list[dict]:
    """Python：``self, url, params=None, *, timeout: float = 5.0, **kwargs``。

    与 Java 的差异：参数可以只有名字、可以有默认值、有 ``*``/``**`` 形式，
    因此 ``required`` 按“没有默认值且不是可变参数”判定。
    类声明的括号里是基类而不是参数，直接返回空（由调用方退到 ``__init__``）。
    """
    if signature.lstrip().startswith("class "):
        return []

    raw = _paren_content(signature)
    if raw is None:
        return []

    out: list[dict] = []
    for part in _split_top_level(raw):
        item = part.strip()
        if not item or item == "/":
            continue

        # 一元 * 只是 keyword-only 分隔符，不产出参数
        if item == "*":
            continue

        default: str | None = None
        head = item
        # 按顶层 = 切出默认值（dict(a=1) 这类在括号内，不会被误切）
        depth = 0
        for idx, ch in enumerate(item):
            if ch in "([{<":
                depth += 1
            elif ch in ")]}>":
                depth -= 1
            elif ch == "=" and depth == 0:
                head, default = item[:idx], item[idx + 1 :].strip()
                break

        head = head.strip()
        variadic = head.startswith("*")
        head = head.lstrip("*").strip()

        type_text = ""
        depth = 0
        for idx, ch in enumerate(head):
            if ch in "([{<":
                depth += 1
            elif ch in ")]}>":
                depth -= 1
            elif ch == ":" and depth == 0:
                type_text = head[idx + 1 :].strip()
                head = head[:idx].strip()
                break

        name = head.strip()
        if not name:
            continue
        out.append(
            {
                "name": name,
                "type": type_text,
                "required": default is None and not variadic,
                "description": "",
                "default": default,
            }
        )
    return out


def parse_params(signature: str | None, language: str | None = None) -> list[dict]:
    """从 signature 解析参数名与类型（按语言分派）。"""
    if not signature or "(" not in signature:
        return []
    if get_spec(language).name == "python":
        return _parse_params_python(signature)
    return _parse_params_java(signature)


def build_ast_path(file_path: str, names: Iterable[str]) -> str:
    """文件名 > 外层类型 > ... > 当前类型。"""
    basename = os.path.basename(file_path)
    chain = [basename] + [n for n in names if n]
    return " > ".join(chain)


def read_git_branch(clone_dir: str | None) -> str | None:
    """从 clone_dir/.git/HEAD 读取分支名；detached 时返回短 hash；读不到返回 None。"""
    if not clone_dir:
        return None
    head = os.path.join(clone_dir, ".git", "HEAD")
    try:
        with open(head, "r", encoding="utf-8") as f:
            content = f.read().strip()
    except OSError:
        return None
    if content.startswith("ref:"):
        return content.rsplit("/", 1)[-1].strip() or None
    return content[:8] or None
