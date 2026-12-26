"""应用配置：读取 .env，支持本地 / 服务器数据库连接一键切换。

切换规则（优先级从高到低）：
1. DATABASE_URL 显式给出 → 直接使用；
2. DB_HOST 显式给出 → 使用该主机；
3. 否则按 APP_ENV 解析：local → localhost，prod → pg（docker-compose 服务名）。
"""

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    """全局配置。本地与服务器仅数据库主机不同，账号/库名/端口保持一致。"""

    # 部署环境：local | prod
    app_env: str = "local"

    # 数据库连接参数（本地与服务器一致）
    db_user: str = "rag"
    db_password: str = "rag123"
    db_name: str = "code_rag"
    db_port: int = 5432
    # 显式覆盖主机（留空则按 APP_ENV 自动解析）
    db_host: str | None = None

    # 显式完整连接串（最高优先级，便于临时切换 SQLite 调试）
    database_url: str | None = None

    # 向量库与模型
    chroma_dir: str = "./data/chroma"
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    repo_url: str = "https://github.com/google/gson.git"
    # 本地缓存完整时优先离线加载，彻底跳过 huggingface.co 的联网校验；
    # 缓存缺失且为 True 时直接报错，而不是在受限网络下反复重试。
    embedding_local_only: bool = True
    # 模型加载（含可能的下载）上限：超时立刻让任务失败，避免长时间无进度
    embedding_load_timeout_seconds: int = 120

    # 前端跨域白名单（逗号分隔）。本地前端默认跑在 3000 端口。
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    # ---- 入库任务（2G2核 约束）----
    # 进程内单并发：同一时刻只跑 1 个任务，等待队列最多 2 个
    job_queue_limit: int = 2
    # 单仓库资源上限
    max_repo_size_mb: int = 150
    max_repo_files: int = 3000
    max_repo_chunks: int = 20000
    # 超时（秒）：克隆 300s，单任务总计 30min
    clone_timeout_seconds: int = 300
    job_timeout_seconds: int = 1800
    # embedding 批大小，控制单次内存占用
    embed_batch_size: int = 16

    # ---- 多语言索引 ----
    # 启用的语言（逗号分隔）；改成 java 即整体回退到单语言
    index_languages: str = "java,python"
    # 扫描时剪枝的目录名（逗号分隔，大小写不敏感）
    index_exclude_dirs: str = (
        ".git,node_modules,.venv,venv,env,__pycache__,.mypy_cache,"
        ".pytest_cache,.ruff_cache,build,dist,.tox,site-packages,.idea,.gradle,target"
    )
    # 是否索引 .pyi 存根文件（与实现重复，默认关闭）
    index_python_stubs: bool = False
    # 是否产出 fixed 基线切片（评测需要 True；纯生产可关闭以省一半向量）
    index_fixed_baseline: bool = True

    # ---- 对话检索（向量 + 标识符关键词 RRF 融合，不重排）----
    retrieval_candidate_k: int = 30
    retrieval_top_k: int = 6
    retrieval_vector_weight: float = 0.7
    retrieval_keyword_weight: float = 0.3
    retrieval_min_score: float = 0.30
    # 单条来源与全部来源的字符上限（超出按分数丢弃/截断）
    retrieval_max_source_chars: int = 8000
    retrieval_max_total_chars: int = 24000
    # 多轮改写：none（不改写）| rule（规则）| llm（模型改写）
    chat_rewrite_mode: str = "rule"
    # 聊天并发上限：入库 worker 与 LLM 流共用 2G 内存，避免同时开太多
    chat_max_concurrency: int = 2

    # ---- LLM（OpenAI 兼容协议，改地址/Key/模型名即可切换厂商）----
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: int = 60
    llm_max_tokens: int = 1024
    llm_temperature: float = 0.2

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def cors_origin_list(self) -> list[str]:
        """把逗号分隔的跨域白名单拆成列表。"""
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def enabled_languages(self) -> list[str]:
        """把逗号分隔的语言配置规范化（小写、去空、去重）。"""
        names = [n.strip().lower() for n in self.index_languages.split(",") if n.strip()]
        return list(dict.fromkeys(names))

    @property
    def exclude_dir_names(self) -> set[str]:
        """扫描剪枝的目录名集合（小写）。"""
        return {
            name.strip().lower()
            for name in self.index_exclude_dirs.split(",")
            if name.strip()
        }

    @property
    def llm_configured(self) -> bool:
        """LLM 三个必填项齐全且不是占位值才认为可用，避免半配置/模板值静默发请求。"""
        if not (self.llm_base_url.strip() and self.llm_api_key.strip() and self.llm_model.strip()):
            return False
        key = self.llm_api_key.strip().lower()
        # .env.example 里的示例值（如 sk-xxxxxxxxxxxxxxxx）不算已配置
        placeholders = ("xxxx", "your-", "your_", "replace", "changeme", "api-key")
        return not any(marker in key for marker in placeholders)


    @property
    def resolved_db_host(self) -> str:
        """按部署环境解析实际数据库主机。"""
        if self.db_host:
            return self.db_host
        return "localhost" if self.app_env.lower() == "local" else "pg"

    @property
    def sqlalchemy_url(self) -> str:
        """生成 SQLAlchemy 连接串。

        使用 URL.create 而非字符串拼接，避免密码含特殊字符时的转义问题。
        """
        if self.database_url:
            return self.database_url
        return URL.create(
            drivername="postgresql+psycopg2",
            username=self.db_user,
            password=self.db_password,
            host=self.resolved_db_host,
            port=self.db_port,
            database=self.db_name,
        ).render_as_string(hide_password=False)


settings = Settings()
