# Code RAG 多语言扩展（Python）详细设计

> 生成时间：2026-12-22
> 状态：**待评审**（需要拍板的决策点集中在第 8 节）
> 定位：在现有 Java-only 索引与问答链路上增加 Python 识别能力，**只做设计，不改动业务代码**
> 基线文档：`docs/plans/2026-11-02-code-rag-indexing-design.md`（一期索引管线）

---

## 0. 结论摘要

现有系统从「克隆 → 扫描 → 解析切片 → 入库 → 向量化」到「检索 → 组 prompt → 回答 → 引用」的链路是完整的，
**语言绑定只集中在 5 个位置**，其余部分（RRF 融合、父子去重、超长切片处理、引用快照）本身与语言无关。

必须改的 5 个硬编码点：

| # | 位置 | 现状 | 影响 |
|---|------|------|------|
| 1 | `app/services/ingest.py:309` | `walk_paths(str(staging), ".java")` | 只扫 Java 文件，Python 仓库直接判定"未找到 .java 文件"并失败 |
| 2 | `app/services/ingest.py:337` | `chunk_java_file(path, source)` | 解析器单例写死 `tree_sitter_java` |
| 3 | `app/services/ingest.py:388` | `save_code_file(..., "java", ...)` | `code_file.language` 恒为 `java`，所有按语言的统计失真 |
| 4 | `app/services/ingest.py:523` | `_build_metadata` 里 `"language": "java"` | Chroma 元数据写死，检索无法按语言过滤 |
| 5 | `app/services/indexing/chunker.py:17-18` | 模块级 `_LANGUAGE/_PARSER` 单例 | 无法同时挂载多语言语法 |

其余需要"跟随扩展"的是**类型枚举口径**：`MODULE_CHUNK_TYPES`（三处重复定义）、`_LANGUAGE_STATS_SQL` 的模块数口径、
`ModuleOut.type` 映射、`parse_params` / `derive_tags` / `estimate_complexity` 中的 Java 语法假设。

**兼容性结论：已有 Java 数据不需要重建。** `code_file.language`、Chroma `metadata.language` 早已写入 `java`，
本次扩展只新增取值、不改语义；需要重建的只有"升级前已入库、且仓库内同时含 .py 文件"的混合语言仓库（因为它当时没被扫描）。

---

## 1. 现状盘点（改造前）

### 1.1 数据流

```
POST /api/repos  ──► repo_job(queued) ──► IngestManager(单 worker)
                                            │
  1. cloning     git clone --depth 1 → data/repos/.staging-*   体积上限 150MB
  2. parsing     walk_paths(root, ".java") → chunk_java_file()  文件上限 3000，切片上限 20000
  3. persisting  单事务：删旧 file/chunk → 插新（code_file + chunk + parent_chunk_id）
  4. embedding   Chroma 按 repo_id 删旧 → embed(enriched_text) → add(metadata 含 language)
  5. done        repo.indexed_at 更新，job=succeeded
```

问答链路：

```
POST /api/chat → rewrite_query → retrieve()
     ├─ 向量通道：bge-small 编码问题 → Chroma(where repo_id) → n=30
     ├─ 关键词通道：抽取英文标识符 → PG ILIKE(name/signature/content) → 30
     ├─ RRF(k=60, 0.7/0.3) 融合 → 软阈值 → 父子去重 → top_k=6
     └─ 超长切片处理（>6000 字符：类型切片展开成员 / 其余头尾截断）→ 总字符预算 24000
  → build_messages(来源块 + [n] 编号) → LLM 流式 → citations 快照落 chat_message
```

### 1.2 Java 绑定点全清单

| 文件:行 | 内容 | 是否必须改 |
|---------|------|-----------|
| `app/services/indexing/chunker.py:14,17` | `import tree_sitter_java` / `_PARSER` 单例 | 是 |
| `app/services/indexing/chunker.py:20-28` | `TYPE_NODE_TYPES`、`MEMBER_NODE_TYPES` 为 Java 节点名 | 是（改为按语言分表） |
| `app/services/indexing/chunker.py:63` | `walk_paths(root, suffix=".java")` 单后缀 | 是 |
| `app/services/indexing/chunker.py:118` | `chunk_java_file()` 单一入口 | 是 |
| `app/services/ingest.py:309-315` | 后缀、错误文案、文件数上限 | 是 |
| `app/services/ingest.py:337` | 解析函数 | 是 |
| `app/services/ingest.py:388` | `language="java"` | 是 |
| `app/services/ingest.py:523` | Chroma `language="java"` | 是 |
| `app/services/indexing/persist.py:45` | `save_code_file(language="java")` 默认值 | 是（去默认值，强制显式传） |
| `scripts/migrate_ingest.py:117` | 回填 `language or "java"` | 否（保留，仅影响历史数据） |
| `app/routers/modules.py:34,87` | `MODULE_CHUNK_TYPES` + `pattern="^(class\|interface\|enum)$"` | 是 |
| `app/routers/chunks.py:27,37-40` | `MODULE_CHUNK_TYPES` + 模块数 SQL 口径 | 是 |
| `app/services/rag/retriever.py:31,41` | `MODULE_CHUNK_TYPES` + 标识符正则 | 是（正则需兼容 snake_case/dunder，见 4.6） |
| `app/services/rag/retriever.py:250-262` | `_module_id` 3 跳上溯 | 否（结构不变，module 作为父节点天然可用） |
| `app/services/module_view.py:21-27` | `CHUNK_TYPE_TO_MODULE_TYPE` | 是 |
| `app/services/module_view.py:30,89` | 注解白名单（Java 注解） | 是（按语言分表） |
| `app/services/module_view.py:32` | 分支关键字 `if\|for\|while\|switch\|catch` | 是（Python 无 switch/catch） |
| `app/services/module_view.py:121-174` | `parse_params` 按 Java 语法解析 | 是（Python 签名语法不同） |
| `app/services/rag/context.py:9-13` | SYSTEM_PROMPT 写"类名、方法名" | 是（改为语言中性） |
| `app/schemas/module.py:14` | `ModuleParameterOut` 注明 Java 无默认值 | 是（文档口径） |

### 1.3 现有数据模型

- `code_file.language VARCHAR(50)`：**已存在，只是恒为 `java`**，所以"加语言字段"不是 DDL 变更，而是取值来源变更。
- `chunk.chunk_type VARCHAR(50)`：无 CHECK 约束、无枚举类型，新增 `module` / `function` 取值**无需 DDL**。
- `chunk.strategy VARCHAR(20)`：`ast` / `fixed`，保持不变（消融实验口径）。
- `chunk.metadata JSONB`（ORM 属性名 `metadata_json`，`app/models.py:68`）：**当前完全未使用**，是零 DDL 成本的扩展位。
- `chunk.content_hash`、`chunk.token_count`、`code_file.sha256`：均为预留列，一期未填。
- 索引：`idx_chunk_file`、`idx_chunk_strategy`、`idx_chunk_parent`；**`code_file` 无 `(repo_id, language)` 索引**。
- Chroma `code_chunks`（cosine），metadata 键：`chunk_id / repo_id / file_id / file_path / chunk_type / strategy / start_line / end_line / language / name? / signature?`。

### 1.4 与语言无关、可直接复用的能力

- 入库一致性策略（先内存解析、后单事务写库、再重建向量、失败清空）。
- 队列/取消/超时/资源上限。
- RRF 融合、软阈值、父子去重、总字符预算。
- `chat_message.citations` 的来源快照机制（已含 `language` 字段）。
- `format_source` 用 `source.language` 作为代码围栏的语言标记（`app/services/rag/context.py:31`）——Python 直接可用。

> 顺带说明：`app/services/indexing/cloner.py` 是遗留文件，全仓库无引用，真实克隆逻辑在 `app/services/ingest.py:_clone`。
> 本次改造**不要**复用它，也不建议顺手删除（避免扩大改动面）。

---

## 2. 目标与非目标

### 目标

1. 一个仓库可自动识别 Java + Python，混排时共存于同一套表与同一 Chroma collection。
2. Python 产出与 Java **同构**的切片体系：类型级/成员级 + `fixed` 基线 + `parent_chunk_id` 层级，保证消融实验可比。
3. 检索、模块浏览、语言统计、引用定位对 Python 同样成立，且**不破坏**已有 Java 行为与评测数据。
4. 语言能力可配置（开关、扩展名、排除目录），默认开启 java+python。

### 非目标

- 不做增量索引（仍为整仓全量重建）。
- 不做跨语言符号解析/调用图（不解析 import 目标的真实定义）。
- 不做 Python 类型推断、不做 stub（`.pyi`）合并。
- 不改 embedding 模型（是否更换见决策 D6）。
- 不改前端代码（只列出前端需要跟随的契约变化）。

---

## 3. 总体方案

### 3.1 语言注册表（核心抽象）

新增 `app/services/indexing/languages.py`，把"语言 → 扩展名 / 解析器 / 节点映射 / 切片函数 / 模块类型"集中成一份注册表，
`ingest.py` 与 `chunker.py` 只面向注册表编程。

```python
# 提案：app/services/indexing/languages.py
@dataclass(frozen=True)
class LanguageSpec:
    name: str                      # "java" | "python"，写入 code_file.language / Chroma metadata
    extensions: tuple[str, ...]    # (".java",) | (".py",)
    module_chunk_types: tuple[str, ...]   # ("class","interface","enum") | ("module","class")
    member_chunk_types: tuple[str, ...]   # ("method","constructor") | ("function","method")
    supports_default_param: bool   # Python True，Java False
    branch_keywords: tuple[str, ...]      # 复杂度估算用
    tag_decorators: tuple[str, ...]       # 标签白名单

def detect_language(path: str) -> str | None: ...
def enabled_specs() -> list[LanguageSpec]: ...          # 由 settings.index_languages 决定
def parse_file(spec: LanguageSpec, path: str, rel_path: str, source: str) -> ParseResult: ...
def discover_files(root: Path, specs, exclude_dirs) -> list[SourceFile]: ...
```

`ParseResult` 复用现有三元组语义：`(ast_chunks: list[ChunkData], fixed_chunks: list[ChunkData], parse_ok: bool)`。

### 3.2 目录与文件改动清单

| 文件 | 变更 | 要点 |
|------|------|------|
| `app/services/indexing/languages.py` | **新增** | 注册表 + `detect_language` + `discover_files` + 调度 `parse_file` |
| `app/services/indexing/chunker.py` | 拆分/改造 | 保留 `ChunkData`、`split_fixed`、`enriched_text`；语言相关逻辑下沉到两个子模块 |
| `app/services/indexing/chunker_java.py` | **新增（由 chunker.py 平移）** | 现有 Java 逻辑原样迁移，行为零变化 |
| `app/services/indexing/chunker_python.py` | **新增** | Python 节点映射、装饰器处理、module 切片 |
| `app/services/ingest.py` | 改 5 处 | 扫描、解析、language 字段、Chroma metadata、错误文案与上限 |
| `app/services/indexing/persist.py` | 改签名 | `save_code_file(language)` 去默认值；可选写 `content_hash`/`token_count` |
| `app/services/rag/retriever.py` | 改常量 + 可选过滤 | `MODULE_CHUNK_TYPES` 统一导入；关键词正则兼容 Python；可选 `languages` 参数 |
| `app/services/rag/context.py` | 改 prompt | 语言中性表述；来源块加语言标记 |
| `app/services/module_view.py` | 改派生逻辑 | 类型映射、标签、参数解析、复杂度按语言 |
| `app/routers/modules.py` | 改校验 | `chunk_type` 白名单与 `language` 过滤 |
| `app/routers/chunks.py` | 改统计口径 | 模块数 SQL 增加 `module`；索引 `(repo_id, language)` |
| `app/schemas/*.py` | 小改 | 枚举注释、可选语言字段 |
| `app/config.py` | 新增配置 | 见 5.4 |
| `requirements.txt` | 新增依赖 | `tree-sitter-python` |
| `scripts/migrate_python_support.py` | **新增（可选）** | 建索引 + 只读核对，不重写数据 |

> 关键取舍：**不新建"语言"表、不在 `chunk` 上冗余 `language` 列**。语言是文件的属性，
> `code_file.language` 已是权威来源，`chunk` 侧通过 `file_id` join 即可；避免双写不一致与回填成本。

### 3.3 数据流（改造后）

```
cloning   git clone --depth 1（不变）
              │
parsing   discover_files(root, [java, python], exclude_dirs)
              │  (path, language) 列表，按 path 排序
          for each: parse_file(spec[language], path, source)
              │  Java: class/interface/enum + method/constructor
              │  Python: module + class + function/method
              └─ 统一附带 fixed 基线切片
persisting code_file(repo_id, path, language, parse_ok) + chunk(..., strategy='ast'|'fixed')
embedding  enriched_text → 向量 → Chroma metadata 含 language
```

---

## 4. 分步骤详细设计

### 4.1 第 1 步：仓库克隆与文件扫描

**现状**：`_clone()` 已支持取消/超时（`app/services/ingest.py:133-168`），无需改动。
`_dir_size_mb()`（:118-130）只排除 `.git`，`walk_paths()` 用单后缀 `rglob`。

**要改什么**

1. `walk_paths(root, suffix)` → `discover_files(root, specs, exclude_dirs) -> list[SourceFile]`：

```python
@dataclass(frozen=True)
class SourceFile:
    abs_path: str
    rel_path: str      # 正斜杠归一，与现有 rel_path 口径一致（ingest.py:331）
    language: str      # "java" | "python"
```

- 用一次 `os.walk`（或 `rglob`）遍历，**先按目录名剪枝**再按后缀匹配，避免 `.venv/site-packages` 里几万文件拖慢扫描。
- 目录剪枝名单（默认）：`.git`、`node_modules`、`.venv`、`venv`、`env`、`__pycache__`、`.mypy_cache`、`.pytest_cache`、`.ruff_cache`、`build`、`dist`、`.tox`、`site-packages`、`.idea`、`.gradle`、`target`。
- 后缀匹配用 `Path.suffix.lower()`，大小写不敏感（`.PY` 也算 Python）。
- 返回前按 `rel_path` 排序，保证 `chunk_index`、任务进度、前端展示稳定（沿用现有 `sorted()` 行为）。

2. **体积统计同步剪枝**：`_dir_size_mb()` 增加同一份剪枝名单，否则一个带 `.venv` 的 Python 仓库会瞬间超过 150MB 上限而被误杀。
   注意这会让"仓库体积"口径从"除 .git 外全部"变成"除忽略目录外全部"，需在文档/前端文案里说明（属于可观测行为变化）。

3. **空结果与新错误文案**（`app/services/ingest.py:310-311`）：

```python
if not files:
    raise IngestError(
        f"仓库中未找到可索引的源文件（已启用语言：{', '.join(enabled)})"
    )
```

4. **资源上限按"总文件数"执行**，不按语言拆分（2G2核下总量才是约束）。
   若担心混合仓库超限，可把 `max_repo_files` 从 3000 提到 5000 并同步 `max_repo_chunks`（默认不调，见 D11）。
   建议在 `RepoJob.message` 中带上语言分布，例如 `正在解析 812 个文件（java 300 / python 512）`，
   便于前端观察阶段进度（`RepoJob` 不加列，只改 message 文本）。

5. **进度口径**：`total_files` / `processed_files` 保持"文件数（含两语言）"，不新增字段，避免改表。

**不改的部分**：克隆参数（`--depth 1`）、staging → final 的原子替换、取消/超时检查点、失败清理。

### 4.2 第 2 步：语言与扩展名过滤

**目标**：语言判定只有一处真相（注册表），落库与向量元数据都从该处取值。

| 环节 | 现状 | 改造 |
|------|------|------|
| 文件发现 | `.java` 硬编码 | `LanguageSpec.extensions` 驱动 |
| `code_file.language` | 恒 `"java"`（`ingest.py:388`） | `save_code_file(db, repo_id, rel_path, language=item.language, ...)` |
| Chroma `metadata.language` | 恒 `"java"`（`ingest.py:523`） | 由 `ParsedFile.language` 透传 |
| `save_code_file` 签名 | `language: str = "java"` 默认值（`persist.py:45`） | **去掉默认值**，强制调用方显式传入，防止再退化 |

扩展名映射（默认）：

| 扩展名 | language | 说明 |
|--------|----------|------|
| `.java` | `java` | 不变 |
| `.py` | `python` | 新增 |
| `.pyi` | 默认不索引 | 存根文件会与真实实现重复，见 D11 |

`ParsedFile` 增加 `language` 字段（`ingest.py:63-69`）：

```python
@dataclass
class ParsedFile:
    rel_path: str
    language: str          # 新增
    parse_ok: bool
    chunks: list[ChunkData]
```

**配置**（`app/config.py`）：

```python
index_languages: str = "java,python"          # 逗号分隔；写成 "java" 即整体回退到一语言
index_exclude_dirs: str = ".git,node_modules,.venv,venv,__pycache__,..."
```

`Settings` 增加 `enabled_languages: list[str]` 属性做规范化（小写、去空、去重、过滤未知语言）。
未知语言在设计上**告警并跳过**，不让整个服务起不来。

### 4.3 第 3 步：模块与符号解析（Python）

#### 4.3.1 Python 节点映射

用 `tree_sitter_python`（决策 D1）。节点 → `chunk_type` → 父切片：

| tree-sitter-python 节点 | chunk_type | 父切片 | 说明 |
|------------------------|-----------|--------|------|
| `module` | `module` | 无 | **每文件一个**，作为文件级容器 |
| `class_definition` | `class` | 所在 `module` 或外层 `class` | 与 Java `class` 同名同义 |
| `function_definition`（直接位于 module body） | `function` | `module` | 顶层函数 |
| `function_definition`（位于 class body） | `method` | `class` | 含 `__init__`、`staticmethod`、`property` |
| `function_definition`（位于 function body 内） | 不切 | — | 与 Java "不递归成员内部"一致，避免闭包重复计数 |
| `decorated_definition` | 取内层声明的类型 | 同上 | 切片跨度含装饰器行，signature 不含 |
| `async function_definition` | 同上（`function`/`method`） | 同上 | tree-sitter 中仍是 `function_definition`，靠 `async` 关键字区分 |
| `assignment` / `ann_assign`（模块级常量） | 不切 | — | 二期可加 `constant`/`field` |

`chunk_type` 取值集合从 `{class, interface, enum, method, constructor, fixed}`
扩展为 `{class, interface, enum, module, function, method, constructor, fixed}`。
DB 无约束，**不需要 DDL**。

#### 4.3.2 解析实现要点

新增 `app/services/indexing/chunker_python.py`，结构与 `chunker_java.py` 对齐（共享 `ChunkData` / `split_fixed`）：

```python
_LANGUAGE = Language(tree_sitter_python.language())
_PARSER = Parser(_LANGUAGE)          # 模块级单例，与 Java 一致

TYPE_NODE_TYPES   = {"class_definition": "class"}
MEMBER_NODE_TYPES = {"function_definition": "function"}   # 实际按父作用域再细分 method
```

关键实现点（逐条都能落到代码）：

1. **module 切片**（新增，Java 无对应物）
   - `name` = 模块点分名：`rel_path` 去掉 `.py`、`/`→`.`；`__init__.py` 取所在包名。
     例：`src/requests/sessions.py` → `src.requests.sessions`（不尝试猜测 `sys.path` 根）。
   - `signature` = 文件首个非空注释/docstring 首行截断（≤200 字符），没有则 `None`。
   - `content` = 整个文件原文；`start_line=1`，`end_line` = 文件总行数。
   - `temp_key` 用于把顶层 class/function 挂到它下面（沿用 Java 的 `temp_key` 机制，`chunker.py:48-49`）。
   - **必须登记为 `module_chunk_types`**，这样 `retriever._prepare_content` 的"类型切片展开成员"逻辑自动生效
     （`retriever.py:304-330`），否则一个 800 行的 `__init__.py` 只会被头尾截断，回答质量明显下降。

2. **装饰器**
   - `decorated_definition` 的 `start_byte` 取第一个 `decorator` 子节点，`end_byte` 取内层定义结束 → 切片跨度含装饰器。
   - `signature` 取内层 `function_definition`/`class_definition` 从 `start_byte` 到 `body.start_byte`，
     **不含**装饰器行（与现有 `_signature_of` 的"body 之前"语义一致，`chunker.py:78-82`）。
   - 这样 `module_view.build_summary` 的"剔除 `@` 开头行"规则对 Python 也自然成立（`module_view.py:58`）。

3. **签名与行号**
   - `_signature_of` 复用现有实现（`child_by_field_name("body")` 在 Python 语法里同样存在），
     Python 会自然包含 `def f(a, b=1) -> Dict[str, int]:`，这对关键词通道与参数解析都有价值。
   - 行号沿用 `start_point[0] + 1` / `end_point[0] + 1`，与 Java 完全一致，保证跨语言口径统一。

4. **DFS 顺序**
   - module → 顶层 class/function → 类内 method，保证父切片先于子切片入库
     （`persist.save_chunk` 依赖这个顺序填 `parent_id_map`，`persist.py:54-82`）。

5. **parse_ok 与错误兜底**
   - `root.has_error` → `parse_ok=False`，不产出 ast 切片，只保留 fixed 切片（与 Java 完全一致的降级策略）。
   - 额外记录错误位置到 `chunk.metadata`（可选）：`{"error_line": n, "error_node": "..."}`，
     便于论文里统计"tree-sitter 对 Python 3.12+ 新语法的覆盖情况"。

6. **`__init__` 不单列为 constructor**
   - 保持 `chunk_type="method"`、`name="__init__"`。理由：`constructor` 在 Java 侧是独立类型且前端有专门渲染，
     Python 里构造语义弱（`__new__`/`__init__`/`@classmethod` 工厂并存），单列收益低。若坚持对齐见 D3。

### 4.4 第 4 步：切片策略（AST 层级 + fixed 基线）

**保持不变的部分**（这是消融实验的可比性基础）：

- `fixed` 基线：40 行窗口 / 10 行重叠（`chunker.py:31-32`），与语言无关，直接复用 `split_fixed()`。
- 每文件同时产出 `ast` 与 `fixed` 两套切片；`strategy` 字段区分。
- `chunk_index` 在同一文件内递增（ast 先、fixed 后追加）。

**需要扩展的部分**：`ChunkData.enriched_text` 的语义前缀（`chunker.py:52-60`）。

| chunk_type | 前缀格式（提案） | 示例 |
|-----------|-----------------|------|
| `module` | `[module: {dotted}]` | `[module: src.requests.sessions]` |
| `class` | `[class: {name}] {signature}` | `[class: Gson] class Gson(BaseModel):` |
| `function` | `[function: {module}] {signature}` | `[function: src.requests.sessions] def session() -> Session:` |
| `method` | `[method: {class}] {signature}` | `[method: Gson] def to_json(self) -> str:` |
| `fixed` | `[fixed: {start}-{end}]` | 不变 |

即：把 `owner_name` 的语义从"所属类名"泛化为"所属容器名"（类或模块），**字段名不变**，避免改动 `persist.py`。
`owner_name` 填充规则：

- module 切片：`owner_name = dotted module name`（供其子切片使用）
- class 切片：`owner_name = class name`
- 顶层 function：`owner_name = dotted module name`
- method：`owner_name = class name`

**切片数量预算**：Python 文件平均行数与 Java 接近，但 module 切片会额外产生 1 个/文件；
若仓库含大量 `__init__.py`（几十行以内），module 切片本身很小，可接受。
`max_repo_chunks=20000` 保持：现有 Java 仓库的切片量级为万级，Python 中型项目（如 requests）预计 3k–6k，均在上限内。

**可选的"跳过 fixed"开关**（决策 D5）：`index_fixed_baseline: bool = True`。
非评测场景关闭可把向量写入量减半，2G 机器上入库时间接近腰斩。

### 4.5 第 5 步：向量化入库

**Embedding 输入**：`enriched_text`（不变）。`documents=[chunk.enriched_text ...]`（`ingest.py:430`）。

长度约束：`bge-small-zh-v1.5` 的 `max_seq_length` 为 512 token，超长部分由模型内部截断。
`module` / `class` 切片常超过该长度，现有 `enriched_text` 把"名字 + 签名"放在**最前面**正是为了让高价值标识先进入向量；
PG 里的 `content` 仍保存完整原文。若发现 module 切片召回质量差，可在 embedder 侧单独截断 `documents`（不影响 `content`），
但**不要**为此改变切片边界——切片边界是消融实验的自变量。

**Chroma metadata 扩展**（`_build_metadata`，`ingest.py:511-529`）：

```python
meta = {
    ...现有字段...,
    "language": language,          # 由写死改为入参
    "chunk_type": chunk.chunk_type, # 新增取值 module/function
}
if chunk.chunk_type == "module":
    meta["module_path"] = chunk.name          # 可选：便于前端展示与按模块过滤
if chunk.owner_name:
    meta["owner_name"] = chunk.owner_name     # 可选：方法→所属类，函数→所属模块
```

注意 Chroma metadata 只接受 `str/int/float/bool`，不要放 `None`（现有实现已遵守，保持）。

**是否分 collection**：保持**单 collection `code_chunks` + metadata 过滤**（决策 D6）。
理由：① 只用一份 embedding 模型、一份 HNSW 索引；② 跨语言问答（"Java 和 Python 各自怎么实现 XX"）天然可召回两语言；
③ 现有 `collection.delete(where={"repo_id": ...})` 清理逻辑零改动。

**清理与一致性**：`_delete_vectors(collection, repo_id)` 按 `repo_id` 删除，与语言无关，零改动。

**可选填值**（非必须，但顺手）：`chunk.content_hash = sha256(content)`、`chunk.token_count = len//4`，
为二期增量索引与成本控制预留（`persist.save_chunk` 增两行）。

### 4.6 第 6 步：检索链路

#### 4.6.1 类型常量统一（消除三处重复）

新增 `app/services/chunk_types.py`（或 `app/constants.py`）：

```python
MODULE_CHUNK_TYPES = ("class", "interface", "enum", "module")
MEMBER_CHUNK_TYPES = ("method", "constructor", "function")
```

替换 `retriever.py:31`、`modules.py:34`、`chunks.py:27` 的本地定义。
**这是最容易漏的一处**：漏改会导致 Python 的 module 切片在"父子去重"里被当成普通成员，
`_module_id` 上溯也拿不到 module_id，前端"跳转到模块"按钮失效。

#### 4.6.2 向量通道

`_vector_channel`（`retriever.py:88-121`）逻辑不变，只需把 `where` 组装成可选语言过滤：

```python
conditions = []
if repo_ids:
    conditions.append({"repo_id": {"$in": repo_ids}})
if languages:
    conditions.append({"language": {"$in": languages}})
if len(conditions) == 1:
    kwargs["where"] = conditions[0]
elif conditions:
    kwargs["where"] = {"$and": conditions}
```

`language` 元数据在历史 Java 文档里已存在（`migrate_ingest.py:117` 已回填），所以该过滤对旧数据直接生效，**无需重灌向量**。

#### 4.6.3 关键词通道

现有 `IDENTIFIER_RE = r"[A-Za-z_][A-Za-z0-9_]{2,}"`（`retriever.py:41`）对 Python 的覆盖情况：

| Python 标识符 | 是否命中 | 说明 |
|--------------|---------|------|
| `snake_case_name` | ✅ | 下划线在字符类内 |
| `__init__` / `__repr__` | ✅ | 下划线可作首字符，长度够 |
| `BaseHTTPRequestHandler` | ✅ | |
| `os` / `db` | ❌ | 长度 2 被过滤（有意，避免噪声） |
| `requests.sessions.Session` | 部分 | 点号分隔，只拿到三段，可接受 |
| `TypeVar('T')` 里的 `T` | ❌ | 单字符，有意过滤 |

结论：**正则可不动**。但建议补两条白名单/规则：

- 把 `self`、`cls`、`args`、`kwargs` 加入 `STOPWORDS`（`retriever.py:43-49`），否则问句里出现"self"会命中大量 Python 方法。
- 保留 `__init__` 这类 dunder：不要加入 STOPWORDS。

`_keyword_channel` 的 SQL 完全复用（`name` / `signature` / `content` 三路 ILIKE + 加权），
Python 的 `signature` 里含默认值（`b: int = 1`），命中质量不下降。

#### 4.6.4 融合之后的处理

| 环节 | 是否需改 | 说明 |
|------|---------|------|
| RRF 融合 `_fuse` | 否 | 纯 id/rank 运算 |
| 软阈值 | 否 | 阈值基于向量相似度与关键词分，与语言无关 |
| 父子去重 `_dedupe_parent_child` | 否（依赖 4.6.1 常量） | module→class→method 三层时，method 命中会同时淘汰 class 与 module，符合预期 |
| `_module_id` 上溯 | 否 | 返回**最近的**类型级容器：method → 所属 class（1 跳）；顶层 function → module（1 跳）；嵌套类里的方法最多 2 跳，现有 3 跳上限足够 |
| 超长切片 `_prepare_content` | 否（依赖 4.6.1 常量） | module 切片走"成员展开"分支；`TYPE_HEADER_LINES=20` 对 Python 模块头部（imports）刚好 |
| 总字符预算 | 否 | |

一个细节：`_prepare_content` 的成员排序用 `_member_score`（name/signature 子串命中），
Python 方法名常为 `get_xxx`/`_parse_xxx`，与问句标识符的子串匹配效果良好，无需调整。

#### 4.6.5 可选：语言维度过滤（契约变更，决策 D7）

`retrieve()` 增加 `languages: list[str] | None = None`；`RetrieveRequest` / `ChatRequest` 增加同名字段。
语义：`None` = 不过滤（默认，完全向后兼容）；`["python"]` = 只搜 Python。
会话级别不建议锁定语言（与现有"会话锁定 repo"正交，避免语义膨胀）。

### 4.7 第 7 步：回答与引用定位

#### 4.7.1 Prompt 语言中性化（`app/services/rag/context.py`）

```diff
-SYSTEM_PROMPT = """你是代码库问答助手。请严格依据提供的代码来源回答：
-1. 先给结论，再说明关键实现路径；不要整段复述源码。
-2. 涉及具体实现时给出行号，并用 [n] 标注引用的来源编号；n 必须落在来源范围内。
-3. 来源不足时直接说明"现有代码中没有找到相关实现"，不要编造。
-4. 用中文回答；类名、方法名、代码保持原文。"""
+SYSTEM_PROMPT = """你是多语言代码库问答助手。请严格依据提供的代码来源回答：
+1. 先给结论，再说明关键实现路径；不要整段复述源码。
+2. 涉及具体实现时给出行号，并用 [n] 标注引用的来源编号；n 必须落在来源范围内。
+3. 来源不足时直接说明"现有代码中没有找到相关实现"，不要编造。
+4. 用中文回答；类型名、函数/方法名、代码保持原文，并遵守该语言的大小写与命名习惯。"""
```

#### 4.7.2 来源块与 [n] 映射

`format_source`（`context.py:24-32`）已输出 `file_path` + `lines: a-b` + 以 `source.language` 为标记的代码围栏，
Python 直接可用。建议增加两处**低成本高收益**的字段，来源块期望格式如下（外层用四反引号，内层为真实代码围栏）：

````text
[2] repo: requests | file: src/requests/sessions.py | lang: python
    | type: method Session.get | lines: 512-548 | score: 0.81
```python
    def get(self, url, **kwargs) -> Response:
        ...
```
````

- `lang:` 显式标注，降低模型把 Python 当 Java 解释的概率。
- `type: method Session.get` 已由 `name` 提供；若要 `Class.method` 全限定名，
  可由 4.5 新增的 `owner_name` 元数据拼装（见 D9）。

引用定位链路本身**零改动**：
`SourceOut` 已含 `chunk_id / module_id / file_id / file_path / language / start_line / end_line / content`（`app/schemas/chat.py:11-28`），
`chat_message.citations` 存整份快照，前端点击 [n] 用 `file_id + start_line/end_line` 定位。
Python 的行号语义与 Java 相同（1-based，来自 tree-sitter `start_point[0]+1`），前端无需区分语言。

#### 4.7.3 前端需要跟随的契约变化（仅记录，不在本仓库实现）

| 项 | 变化 | 影响 |
|----|------|------|
| `ModuleOut.type` | 新增取值 `"module"`（另 `"function"` 早已存在） | 前端类型枚举与图标映射需补一个分支 |
| `GET /api/modules?chunk_type=` | 白名单由 3 值扩到 4 值（含 `module`） | 前端筛选器可加"模块" |
| 语言统计 | Python 仓库会在 `languages` 里出现 `{language:"python"}` | 无需改动，自动渲染 |
| 检索/问答请求 | 可选 `languages` 字段（若采纳 D7） | 不传即旧行为 |
| 来源块 | 可选 `lang:` 行 | 纯展示增强 |

### 4.8 第 8 步：模块视图派生字段（`app/services/module_view.py`）

| 函数 | 现状（Java 假设） | 改造方案 |
|------|------------------|---------|
| `map_module_type` (`:21-27,36-38`) | class/interface/enum→同名，method/constructor→`function`，未知→`function` | 增加 `"module"→"module"`；`"function"→"function"`（默认分支已兜底，但显式列出更清晰） |
| `build_summary` (`:41-63`) | 剔除 `@` 行、去行尾 `{`、截断 120 | **无需改**：Python 装饰器同样以 `@` 开头，`class X(Base):` 无花括号也正常 |
| `derive_tags` (`:66-97`) | `extends/implements` 正则 + Java 注解白名单 | 按语言分表：Python 用 `class X(A, B):` 括号内基类 + 装饰器白名单（`dataclass`/`property`/`staticmethod`/`classmethod`/`abstractmethod`/`app.route`） |
| `estimate_complexity` (`:100-111`) | 分支词 `if/for/while/switch/catch` | 用 `LanguageSpec.branch_keywords`：Python 加 `elif`、`except`、`with`、`and`、`or`、`case`；去掉 `switch/catch` |
| `parse_params` (`:121-174`) | 空格分词取"倒数第一为名、其余为类型"，`final`/注解清洗 | **需新实现**（见下） |
| `build_ast_path` (`:177-181`) | 文件名 > 外层类型 > … > 当前 | 无需改；module 切片会得到 `file.py > pkg.mod`，可接受 |

**Python 参数解析**（新增 `parse_params_python`，或按 `language` 分派）：

```python
# 提案：签名 -> 参数列表
# def get(self, url, params=None, *, timeout: float = 5.0, **kwargs) -> Response:
[
    {"name": "self",    "type": "",      "required": True,  "default": None},
    {"name": "url",     "type": "",      "required": True,  "default": None},
    {"name": "params",  "type": "",      "required": False, "default": "None"},
    {"name": "timeout", "type": "float", "required": False, "default": "5.0"},
    {"name": "kwargs",  "type": "",      "required": False, "default": None},  # **kwargs
]
```

解析要点：

1. 取最外层 `(...)` 内文本，按顶层逗号切分（复用现有括号深度计数逻辑，`module_view.py:126-157`）。
2. 每段先按**顶层 `=`** 切出 `name[: type]` 与 `default`（注意 `dict(a=1)` 里的 `=` 在括号深度内，不能被误切）。
3. `*`（keyword-only 分隔符）单独成段，跳过；`*args` / `**kwargs` → `required=False`，`default=None`。
4. `required` = 「签名里没有 `=` 默认值」且「不是 `*args`/`**kwargs`」；`self`/`cls` 保留（与真实签名一致，便于对照）。
5. `ModuleParameterOut.required` 语义从"Java 恒 True"变为"有默认值即 False"，需同步更新 `app/schemas/module.py:14` 的注释。

`get_module` 的"类型切片取构造器参数"逻辑（`app/routers/modules.py:255-260`）对 Python 需改为：
优先 `__init__` 方法的参数（去掉 `self`），其次 module 级无参数。

---

## 5. 数据结构、数据库与索引变更

### 5.1 表结构

**结论：核心表零 DDL 变更。** 逐项核对：

| 需求 | 现状是否满足 | 说明 |
|------|-------------|------|
| 文件语言字段 | ✅ `code_file.language VARCHAR(50)` | 仅改变写入值来源 |
| 节点类型扩展 | ✅ `chunk.chunk_type VARCHAR(50)` 无约束 | 新增 `module`/`function` 无需 DDL |
| 切片元数据扩展 | ✅ `chunk.metadata JSONB` 已存在且未使用 | 可放 `module_path` / `owner_name` / `parse_error` |
| 策略区分 | ✅ `strategy` | `ast`/`fixed` 不变 |
| 层级关系 | ✅ `parent_chunk_id` | module→class→method 三层天然支持 |

**唯一建议的 DDL（索引，纯性能）**：

```sql
-- 语言分布统计与按语言筛选的扫描路径
CREATE INDEX IF NOT EXISTS idx_code_file_repo_language ON code_file (repo_id, language);
-- 模块列表按 chunk_type 过滤（Java 数据量下无感，Python 加入后仍建议）
CREATE INDEX IF NOT EXISTS idx_chunk_type ON chunk (chunk_type);
```

两条都是 `IF NOT EXISTS` + 可在线创建，不影响已有数据。

**明确不做的两件事**（避免双写与回填成本）：

1. **不加 `chunk.language` 冗余列**。语言是文件属性，`chunk JOIN code_file` 已足够；
   冗余列会在"同一文件被重新解析"时产生双写一致性问题，且需回填全部历史行。
2. **不加 `repo.languages` 数组列**。现有 `_LANGUAGE_STATS_SQL`（`chunks.py:31-46`）已用 `GROUP BY` 实时聚合，
   仓库级语言分布属于派生数据。

### 5.2 ChromaDB

| 项 | 变更 |
|----|------|
| collection 名 | 不变（`code_chunks`） |
| 距离 | 不变（cosine） |
| id | 不变（`str(chunk.id)`） |
| document | 不变（`enriched_text`） |
| metadata | `language` 由写死改为入参；`chunk_type` 新增取值；可选新增 `module_path`、`owner_name` |
| 清理 | 不变（按 `repo_id`） |

**无需回填**：历史 Java 文档的 `language` 均为 `java` 且与 `code_file.language` 一致
（`scripts/migrate_ingest.py:55-129` 已做过一次回填）。

### 5.3 API 契约变更汇总

| 端点 | 变更 | 兼容性 |
|------|------|--------|
| `POST /api/repos` | 无（语言自动识别） | 完全兼容 |
| `GET /api/repos` | `languages[]` 会自动出现 `python` | 兼容 |
| `GET /api/repos/{id}/languages` | 同 | 兼容 |
| `GET /api/repos/{id}/tree`、`/files` | 无 | 兼容 |
| `GET /api/modules?chunk_type=` | 白名单加 `module` | 向后兼容（旧值仍合法） |
| `GET /api/modules?language=` | 已存在，可直接传 `python` | 兼容 |
| `POST /api/retrieve`、`POST /api/chat` | 可选 `languages`（决策 D7） | 不传即旧行为 |
| `GET /api/chat/sessions/{id}` | `citations[].language` 出现 `python` | 兼容 |

`RepoJob` 的 `phase` 枚举不变（`queued/cloning/parsing/persisting/embedding/done`），Python 不需要新阶段。

### 5.4 新增配置项（`app/config.py` + `.env.example`）

```ini
# ---- 多语言索引 ----
# 启用的语言（逗号分隔）；改为 java 即整体回退到单语言
INDEX_LANGUAGES=java,python
# 扫描时剪枝的目录名（逗号分隔）
INDEX_EXCLUDE_DIRS=.git,node_modules,.venv,venv,env,__pycache__,.mypy_cache,.pytest_cache,.ruff_cache,build,dist,.tox,site-packages,.idea,.gradle,target
# 是否索引 .pyi 存根文件（与实现重复，默认关闭）
INDEX_PYTHON_STUBS=false
# 是否产出 fixed 基线切片（评测需要 True；纯生产可关闭以省一半向量）
INDEX_FIXED_BASELINE=true
```

（字段名小写，`pydantic-settings` 自动映射大写环境变量，与现有风格一致。）

---

## 6. 依赖变更

| 依赖 | 动作 | 版本建议 | 说明 |
|------|------|---------|------|
| `tree-sitter-python` | **新增** | `0.25.0`（已确认 PyPI 可用的最新版；备选 `0.23.6`） | 提供 `tree_sitter_python.language()` |
| `tree-sitter` | 不变 | `0.26.0` | 已满足 `Language(...)` / `Parser(...)` API |
| `tree-sitter-java` | 不变 | `0.23.5` | Java 行为零变化 |
| 标准库 `ast` / 第三方 `parso`、`jedi` | **不引入** | — | 见决策 D1 |
| `Pygments` | 不引入 | — | 语言判定用扩展名即可，不需要语法高亮级识别 |

**安装与验证**（离线环境下需先确认 wheel 可用）：

```powershell
.venv\Scripts\python.exe -m pip install tree-sitter-python==0.25.0
.venv\Scripts\python.exe -c "from tree_sitter import Language, Parser; import tree_sitter_python; p=Parser(Language(tree_sitter_python.language())); t=p.parse(b'def f(x:int=1)->int:\n    return x\n'); print(t.root_node.sexp() if hasattr(t.root_node,'sexp') else t.root_node.type, t.root_node.has_error)"
```

验收标准：`has_error` 为 `False`，`root_node` 类型为 `module`。
若 `tree-sitter-python 0.25.0` 与 `tree-sitter 0.26.0` 的 ABI 不匹配（导入即报 `Incompatible Language version`），
回退到 `0.23.6` 并重跑同一验证命令 —— 这是**落地第一步必须先验证的前置条件**。

`requirements.txt` 是完整 freeze 清单，新增一行即可：

```text
tree-sitter-python==0.25.0
```

---

## 7. 兼容与已有 Java 数据迁移

### 7.1 是否需要重建已有 Java 索引

**不需要。** 论证：

| 数据 | 现状 | 改造后 | 是否需要动 |
|------|------|--------|-----------|
| `code_file.language` | `java` | `java`（由注册表推导，值相同） | 否 |
| `chunk.chunk_type` | class/interface/enum/method/constructor/fixed | 同（Python 才产生 module/function） | 否 |
| `chunk.strategy` | ast/fixed | 同 | 否 |
| `chunk.metadata` | NULL | Java 仍为 NULL（除非选择回填 enrich 信息） | 否 |
| Chroma `metadata.language` | `java` | `java` | 否 |
| 统计口径 `module_count` | 3 类 | 4 类（多 `module`） | Java 不产生 module，数值不变 |

即：**改造对 Java 是纯增量**，现有评测基线（切片数、模块数、RRF 指标）可直接复用。

### 7.2 必须重新入库的唯一场景

**升级前已入库、且仓库内同时含 `.py` 文件的仓库**：当时扫描只认 `.java`，Python 文件既不在 `code_file` 也不在 Chroma。

处理方式（沿用现有幂等重建语义，`ingest.py:369-406`）：

```powershell
# 对同一 URL 再次提交，即触发"重新克隆 + 全量重建 + 按 repo_id 清向量"
curl.exe -X POST http://localhost:8000/api/repos -H "Content-Type: application/json" -d '{"url":"https://github.com/xxx/yyy.git"}'
```

无需写数据修复脚本：旧数据会被单事务删除后再插入，向量按 `repo_id` 先删后写。

### 7.3 迁移脚本（可选，`scripts/migrate_python_support.py`）

只做"建索引 + 只读核对"，**绝不改数据**：

```python
# 伪代码，四步
Base.metadata.create_all(bind=engine)                     # 1) 新表/列（本设计无新列，幂等）
CREATE INDEX IF NOT EXISTS idx_code_file_repo_language ... # 2) 索引
CREATE INDEX IF NOT EXISTS idx_chunk_type ...              # 3)
# 4) 核对报告（只读）
SELECT language, count(*) FROM code_file GROUP BY language;
SELECT strategy, chunk_type, count(*) FROM chunk GROUP BY strategy, chunk_type;
SELECT repo_id, count(*) FROM code_file WHERE language IS NULL GROUP BY repo_id;  -- 应为 0
# 并与 Chroma count() 比对：PG 切片数 == 向量数
```

输出示例（迁移后核对基线）：

```text
# 以下为输出格式示意（数值为占位，需以实际库为准）
language   files
java       <n>
python     0

strategy  chunk_type     count
ast       class          <n>
ast       interface      <n>
ast       enum           <n>
ast       method         <n>
ast       constructor    <n>
fixed     fixed          <n>
```

### 7.4 回滚方案

| 层级 | 回滚动作 | 影响 |
|------|---------|------|
| 配置 | `INDEX_LANGUAGES=java` | 立即停止索引 Python，已入库 Python 数据仍可被检索（无害） |
| 检索 | 请求带 `languages=["java"]` 或前端筛选 | 只读过滤 |
| 数据 | 删除 Python 仓库（`DELETE /api/repos/{id}`）走现有级联清理 | 不影响 Java 仓库 |
| 代码 | 回退 `ingest.py` 的 5 处改动 + 移除 `tree_sitter_python` | Java 路径无回归风险（chunker_java 逻辑原样平移） |

---

## 8. 需要拍板的决策点

> 每项给出选项、影响与推荐。**未拍板的项不要进入编码**，因为其中 D1/D2/D5 会改变数据结构与实验口径。

### D1. Python 解析器：tree-sitter-python vs 标准库 `ast`

| 选项 | 优点 | 缺点 |
|------|------|------|
| **A. tree-sitter-python（推荐）** | 与 Java 完全同构（byte offset、行号语义、错误容忍、`has_error`）；一处 `Language/Parser` 抽象即可多语言；不依赖运行时解释器版本 | 需新增一个二进制 wheel；对 Python 3.12+ 新语法（PEP 695 泛型）可能滞后，但可降级到 fixed |
| B. 标准库 `ast` | 语义最准、零新依赖、支持 `ast.get_source_segment` 取原文 | 只能解析**当前运行解释器版本**的语法（3.11 解释器读不了 3.12 的 `type X = ...`）；行号只有 `lineno/end_lineno`，无字节偏移；错误即抛异常，需自己兜底；与 Java 路径形成两套实现 |
| C. `ast` + `asttokens` | 能拿到精确 token 偏移 | 仍受解释器版本限制，且引入第三方依赖 |

**推荐 A。** 一致性 > 语义精度：本项目要对比"AST 层级切分 vs fixed"，两语言必须共用同一套解析抽象与失败降级策略。

### D2. Python 的"模块"粒度如何映射到现有 class/interface/enum 体系

| 选项 | 说明 | 影响 |
|------|------|------|
| **A. 新增 `chunk_type="module"` + `ModuleType="module"`（推荐）** | 每文件一个 module 切片作容器；`MODULE_CHUNK_TYPES` 扩为 4 值 | DB 无 DDL；前端需加一个类型枚举/图标；`_prepare_content` 的成员展开天然生效 |
| B. 复用 `chunk_type="class"` | 零前端改动 | 语义撒谎（Python 模块不是类），论文与演示里会被质疑；且 `class` 的标签/复杂度规则不适用 |
| C. 不建 module 切片，只切顶层函数/类 | 切片数最少 | 顶层 import/常量永不入库；小模块（只有几个函数）上下文不足；与 Java"每类一个类型切片"不对称，消融不可比 |

**推荐 A。** 关键论据：没有 module 切片，Python 的文件级 `import`、常量、`__all__` 会完全缺失，顶层函数也会失去父容器
（`ast_path` 只剩文件名、`module_id` 为 None）；而 Java 侧每个类天然有类型级容器切片，两语言结构将不对称，消融不可比。

### D3. `__init__` 是否单列为 `constructor`，以及 `property`/`staticmethod`/`classmethod`

- 选项 A（推荐）：全部 `chunk_type="method"`，由 `signature` 与装饰器区分。
- 选项 B：`__init__` → `constructor`，与 Java 对齐；`@property` → `property` 新类型。
- 影响：B 会让 `MEMBER_CHUNK_TYPES` 与前端渲染更复杂，且 `get_module` 取构造器参数的逻辑要按语言分叉（本来就得分叉）。
- **推荐 A**，除非论文明确要求"跨语言同名节点类型完全对齐"。

### D4. 是否保留 Java 特有的校验逻辑

逐项结论：

| Java 特有项 | Python 处理 | 理由 |
|------------|------------|------|
| `parse_ok`（`root.has_error`） | **保留** | 跨语言可比的解析质量指标，论文需要 |
| `fixed` 基线切片 | **保留**（可配置关闭） | 消融实验的核心对照组 |
| 注解白名单（`@Deprecated` 等） | **按语言分表** | Java 注解在 Python 不存在；Python 的 `@dataclass` 等是结构性信息 |
| `extends/implements` 正则提取继承 | **按语言分表** | Python 用 `class X(A, B):` 的括号基类 |
| `parse_params` 的 `final`/注解清洗 | **按语言分表** | Python 无 `final`，但默认值与 `*args` 是新维度 |
| `get_module` 取"构造器参数"兜底 | **改为取 `__init__`** | Python 的构造语义在 `__init__` |
| 类切片是否参与检索 | **保留参与** | 与 Java 口径一致；靠 `_prepare_content` 控制上下文长度 |

### D5. `fixed` 基线是否对 Python 默认开启

- 开启（推荐用于评测/论文）：切片数与向量量约 ×1.8，入库时间与 Chroma 体积上升。
- 关闭（推荐用于生产演示）：`INDEX_FIXED_BASELINE=false`，只留 ast。
- 影响：开启时中型 Python 仓库（如 requests，约 1.1 万行）预计 2k–3k ast + 2k fixed 切片，2G 机器可承受；
  大型仓库（10 万行以上）需配合 `max_repo_chunks` 上限。
- **建议**：默认 `true`（与现有 Java 行为一致），在 `.env.example` 注明关闭方式。

### D6. 单 collection vs 按语言分 collection；是否更换 embedding 模型

- 存储：**单 collection + `metadata.language` 过滤（推荐）**。分 collection 会导致模型/索引双份内存、跨语言检索无法统一排序。
- 模型：`BAAI/bge-small-zh-v1.5`（512 维）是中文语义模型，对 Python 代码的英文标识符仍可用（现有 Java 已如此），
  **一期不更换**。若换代码专用模型（如 `jina-embeddings-v2-base-code`），维度变化 → 全量重灌 Chroma，PG 不受影响；
  这会同时影响 Java 基线，属于独立课题。

### D7. 检索是否引入语言维度过滤

- 选项 A（推荐）：`retrieve(..., languages=None)` 可选参数，API 暴露同名字段，默认不过滤。
- 选项 B：不加，靠 `repo_ids` 天然隔离（单语言仓库居多时够用）。
- 影响：A 会让 `_vector_channel` 的 `where` 从单键变成 `$and` 双键（Chroma 支持），`_keyword_channel` 加一个 `CodeFile.language.in_()`；
  前端要加语言筛选 UI 才能用上。
- **推荐 A**，因为混合语言仓库 + "只问 Python 部分"是很自然的诉求，且实现成本低（约 20 行）。

### D8. module 切片是否参与向量检索

- 选项 A（推荐）：参与。长 module 走"头部 20 行 + 命中成员展开"（`_prepare_content`），避免整文件噪声。
- 选项 B：不参与检索（`where strategy='ast' AND chunk_type != 'module'`），只作父子去重的上下文与其子切片的 `module_id`。
- 选项 C：参与但降低权重（需要改 RRF 权重结构，成本高）。
- **推荐 A**，与 Java 的 class 切片口径一致；若实测发现 module 切片挤占 top_k，再切到 B。

### D9. 是否需要在 `chunk` 上新增列（`language` / `module_path` / `qualified_name`）

- 选项 A（推荐）：**不加列**。语言走 `code_file`，`module_path`/`owner_name` 放 `chunk.metadata` JSONB（已存在、未使用）。
- 选项 B：加 `chunk.language` 冗余列 + 回填。收益是少一次 join；代价是全表回填 + 双写一致性。
- 选项 C：加 `chunk.qualified_name` 便于引用显示 `Class.method`。可作为 A 的替代（单列、可空、无需回填）。
- **推荐 A**；若前端强需求"全限定名"，再升级为 C。

### D10. 是否支持"每仓库语言白名单/黑名单"

- 选项 A（推荐）：仓库级自动识别全部启用语言；只在**全局配置**提供开关。
- 选项 B：`POST /api/repos` 增加 `languages: ["python"]` 字段，落库到 `repo_job` 或 `repo`（需要新列/新 JSON 字段）。
- 影响：B 会引入"同一 URL 用不同语言集合入库"的语义歧义（现有 `repo.url` 唯一），需要明确"以最近一次任务为准"。
- **推荐 A**：一个仓库里出现 .py 就索引 .py，符合直觉；需要排除时用 `INDEX_EXCLUDE_DIRS` 或删仓库。

### D11. 资源上限是否需要调整

| 配置 | 现值 | 建议 |
|------|------|------|
| `max_repo_size_mb` | 150 | 保持；但**体积统计需剪枝**（否则带 `.venv` 的仓库被误杀） |
| `max_repo_files` | 3000 | 保持；Python 中型项目 300–800 文件，够用。超限时报错文案要说明"可通过 INDEX_EXCLUDE_DIRS 排除目录" |
| `max_repo_chunks` | 20000 | 保持（ast+fixed 双份，Python 中型项目远低于此） |
| `.pyi` 是否索引 | — | 默认关闭（D 项合并到 D11），需在文档标注 |

---

## 9. 验收与测试

### 9.1 单元测试（建议新增 `tests/test_chunker_python.py`）

| 用例 | 断言 |
|------|------|
| 普通模块 | 产出 1 个 module + N 个 function/class；`parent_chunk_id` 链正确 |
| 嵌套类 | 内层 class 的 parent 是外层 class；method 的 parent 是所属 class |
| 装饰器 | 切片跨度含装饰器行，`signature` 不含 `@` |
| async def | 正常切片，`signature` 含 `async def` |
| 嵌套函数 | 不产出切片（与 Java 一致） |
| 空文件 / 只有注释 | 只有 module（或为空）+ fixed 切片，`parse_ok=True` |
| 语法错误文件 | `parse_ok=False`，ast 空，fixed 非空 |
| 行号 | `start_line` 与 `sed -n` 对照一致；`end_line` 与 Java 口径一致（`end_point[0]+1`） |
| `enriched_text` | 前缀格式符合 4.4 表格 |
| 参数解析 | 覆盖默认值、类型注解、`*args`、`**kwargs`、keyword-only `*` |

### 9.2 集成/端到端

1. 用一个小 Python 仓库（如 `psf/requests`）走 `POST /api/repos`，轮询 `/api/jobs/{id}` 到 `succeeded`。
2. 校验：`GET /api/repos/{id}` 的 `languages` 含 `python`；`total_modules > 0`；`strategies` 含 `ast`/`fixed`。
3. `GET /api/modules?language=python&chunk_type=module` 能列出 module 切片；详情页能拿到 `code`、`parameters`、`chunk_boundaries`。
4. `POST /api/retrieve` 问"session 如何复用连接"，检查来源 `language` 为 `python`、行号可读。
5. `POST /api/chat` 流式，检查 `sources[].language`、回答中的 `[n]` 均在范围内、`citations` 落库。
6. **混合语言仓库**：同一仓库含 `.java` + `.py`，确认两语言数据共存、按 `language` 过滤各自命中。

### 9.3 回归（Java 不得变差）

- 用现有 gson 仓库重新入库（或使用已有数据），比对改造前后：`code_file` 数、`chunk` 数（ast/fixed 分别）、module 数、
  `POST /api/retrieve` 对固定 10 个问题的 top_k 与分数。
- 期望：**完全一致**（Java 解析路径为原样平移，仅常量与语言传参变化）。
- 若无差异，则论文中既有 Java 实验数据可直接沿用。

### 9.4 性能预算（2G2核）

| 指标 | 目标 |
|------|------|
| Python 文件解析 | tree-sitter ≈ 0.5–2ms/百行，1000 文件 < 5s |
| 入库总时长 | 与同规模 Java 仓库同量级（瓶颈仍是 embedding，非解析） |
| Chroma 体积 | 与切片数线性；`INDEX_FIXED_BASELINE=false` 可减半 |
| 检索延迟 | 混合检索新增一次 `$and` 过滤，p95 增幅 < 10ms |

---

## 10. 风险与对策

| 风险 | 影响 | 对策 |
|------|------|------|
| `tree-sitter-python` 与 `tree-sitter 0.26.0` ABI 不兼容 | 导入即失败 | 落地第一步就跑 6 节的验证命令；不兼容则降到 0.23.6 |
| Python 3.12+ 新语法（`type X = ...`、PEP 695 泛型）解析失败 | 文件降级为 fixed，AST 覆盖下降 | `parse_ok=false` 统计入论文；升级 grammar 版本即可修复，无需改代码 |
| 仓库内含 `.venv`/`site-packages` 导致文件数与体积爆表 | 任务被上限误杀 | 4.1 的目录剪枝 + 体积统计同步剪枝，两者必须一起改 |
| module 切片文本过长挤占 top_k | 回答上下文变差 | D8 的"成员展开"；必要时把 module 切片排除在检索之外（B 方案） |
| `MODULE_CHUNK_TYPES` 三处重复定义漏改 | module 不参与父子去重 / `module_id` 为空 | 4.6.1 统一常量，用 grep 确认无残留字面量 |
| 关键词通道把 `self/cls/args/kwargs` 当标识符 | 命中大量无关 Python 方法 | 扩充 `STOPWORDS`（`retriever.py:43-49`） |
| 前端未知 `type="module"` 渲染异常 | 模块列表某类型空白 | 后端先上线（旧前端只展示已识别类型），前端随后补枚举 |
| 混合语言仓库升级前只索引了 Java | Python 数据缺失且用户无感知 | 7.2 明确"需重新入库"，并在发布说明中提示 |

---

## 附录 A：改造后的关键接口签名（草案）

```python
# app/services/indexing/languages.py
def detect_language(path: str) -> str | None: ...
def enabled_specs() -> list[LanguageSpec]: ...
def discover_files(root: Path, specs: list[LanguageSpec], exclude_dirs: set[str]) -> list[SourceFile]: ...
def parse_file(spec: LanguageSpec, path: str, rel_path: str, source: str) -> tuple[list[ChunkData], list[ChunkData], bool]: ...

# app/services/indexing/chunker_java.py / chunker_python.py
def chunk_java_file(path: str, source: str) -> tuple[list[ChunkData], list[ChunkData], bool]: ...   # 原样保留
def chunk_python_file(path: str, source: str, rel_path: str) -> tuple[list[ChunkData], list[ChunkData], bool]: ...

# app/services/indexing/chunker.py（共享）
def split_fixed(source: str) -> list[ChunkData]: ...            # 不变
@dataclass
class ChunkData: ...                                            # 不变，owner_name 语义泛化

# app/services/ingest.py
def _build_metadata(chunk, rel_path, language, repo_id, file_id, chunk_id) -> dict: ...   # 增加 language 入参

# app/services/rag/retriever.py
def retrieve(db, query, repo_ids=None, top_k=None, candidate_k=None,
             languages: list[str] | None = None) -> tuple[list[SourceOut], RetrieveDebug]: ...

# app/services/module_view.py
def map_module_type(chunk_type: str) -> str: ...                # 增加 "module"
def parse_params(signature: str | None, language: str = "java") -> list[dict]: ...
def estimate_complexity(content: str, line_count: int, language: str = "java") -> str: ...
def derive_tags(file_path: str, signature: str | None, chunk_type: str,
                language: str = "java", max_tags: int = 4) -> list[str]: ...
```

## 附录 B：Python 切片样例（期望输出）

文件 `src/requests/sessions.py`（节选）：

```python
class Session:
    def __init__(self, timeout: float = 5.0):
        self.timeout = timeout

    def get(self, url, **kwargs) -> Response:
        return self.request("GET", url, **kwargs)
```

期望切片（行号为示意，对应节选在真实文件中的位置）：

| chunk_type | name | parent | 行号 | strategy |
|-----------|------|--------|------|----------|
| module | `src.requests.sessions` | — | 1–N | ast |
| class | `Session` | module | 12–48 | ast |
| method | `__init__` | class Session | 13–15 | ast |
| method | `get` | class Session | 17–20 | ast |
| fixed | — | — | 1–40 | fixed |
| fixed | — | — | 31–70 | fixed |

`enriched_text` 示例（第 1 行是语义前缀，第 2 行起是原文，`def` 前的缩进来自源码）：

```text
[method: Session] def get(self, url, **kwargs) -> Response:
    def get(self, url, **kwargs) -> Response:
        return self.request("GET", url, **kwargs)
```
