# syntax=docker/dockerfile:1
# 代码 RAG 后端镜像（目标平台 linux/amd64）
#
# 设计要点：
# - 使用 CPU 版 torch，避免 PyPI 默认 wheel 带上 CUDA 依赖把镜像撑到数 GB；
# - embedding 模型在构建期下载并固化到 /opt/hf-cache，运行时 EMBEDDING_LOCAL_ONLY=true 直接离线加载；
# - 非 root 用户运行（uid 10001）；
# - 单 worker：入库任务队列与 Chroma 都是进程内单实例。

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/opt/hf-cache \
    HF_HUB_DISABLE_TELEMETRY=1 \
    ANONYMIZED_TELEMETRY=False

WORKDIR /app

# git：入库流程需要克隆仓库；tzdata：日志时间正确
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git tzdata \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./

# 先装 CPU 版 torch；requirements.txt 里同版本会被视为已满足
# 若 CPU 索引没有该版本，回退到默认源（镜像会变大，但保证构建可完成）
RUN pip install --index-url https://download.pytorch.org/whl/cpu "torch==2.14.1" \
 || pip install "torch==2.14.1"

RUN pip install -r requirements.txt

# 构建期下载 embedding 模型（bge-small 约 100MB），镜像内固化
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('BAAI/bge-small-zh-v1.5')"

COPY app ./app
COPY scripts ./scripts

# 构建期导入检查：路由/配置/依赖问题在 CI 阶段就暴露
RUN python -c "import app.main"

# 非 root 运行；数据目录预创建（compose 会以 bind mount 覆盖，权限见部署手册）
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin appuser \
 && mkdir -p /app/data/chroma /app/data/repos \
 && chown -R appuser:appuser /app /opt/hf-cache

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=3)"

# 单 worker；--proxy-headers 让 X-Forwarded-* 生效
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
