"""切片类型常量的唯一来源（跨语言共用）。

放在独立模块，避免 retriever / modules / chunks 三处各自定义导致口径漂移。
"""

from __future__ import annotations

# 类型级切片：参与“模块”视图、父子去重与 module_id 上溯
MODULE_CHUNK_TYPES = ("class", "interface", "enum", "module")
# 成员级切片：挂在类型级切片之下
MEMBER_CHUNK_TYPES = ("method", "constructor", "function")
