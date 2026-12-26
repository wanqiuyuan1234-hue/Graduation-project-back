"""OpenAI 兼容 LLM 客户端（httpx 直连，不依赖 openai SDK）。

只依赖 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` 三项配置，
换成 DashScope、DeepSeek、智谱等任何兼容 `/chat/completions` 的厂商时无需改代码。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.config import settings

# 建连阶段（含 DNS 解析）的预算。实测本机冷缓存时解析 api.deepseek.com 要 ~12s，
# 原来 10s 的 connect 超时正好卡在这条线上，于是首个请求必报 ConnectTimeout。
CONNECT_TIMEOUT_SECONDS = 20.0
# 连接池 keep-alive：同一进程内复用已建立的 TCP/TLS 连接，省掉每次请求的握手
KEEPALIVE_EXPIRY_SECONDS = 60.0
# 仅在“还没拿到响应”的建连阶段失败时允许重试一次（请求未被处理，幂等、不重复计费）
CONNECT_RETRIES = 1
# 重试前短暂等待，避开首次建连的瞬时阻塞
CONNECT_RETRY_DELAY_SECONDS = 0.5

_CONNECT_STAGE_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.RemoteProtocolError,
)

_limits = httpx.Limits(
    max_connections=8,
    max_keepalive_connections=4,
    keepalive_expiry=KEEPALIVE_EXPIRY_SECONDS,
)

_client: httpx.AsyncClient | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


class LLMNotConfigured(RuntimeError):
    """三项必填配置不齐全。"""


class LLMError(RuntimeError):
    """请求失败、HTTP 错误或响应不可解析。"""


def _ensure_configured() -> None:
    if not settings.llm_configured:
        raise LLMNotConfigured(
            "LLM 未配置：请在 .env 中设置 LLM_BASE_URL、LLM_API_KEY、LLM_MODEL"
        )


def _endpoint() -> str:
    return settings.llm_base_url.rstrip("/") + "/chat/completions"


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.llm_api_key}",
        "Content-Type": "application/json",
    }


def _payload(
    messages: list[dict[str, str]],
    stream: bool,
    temperature: float | None,
    max_tokens: int | None,
) -> dict[str, Any]:
    return {
        "model": settings.llm_model,
        "messages": messages,
        "stream": stream,
        "temperature": (
            settings.llm_temperature if temperature is None else temperature
        ),
        "max_tokens": settings.llm_max_tokens if max_tokens is None else max_tokens,
    }


def _timeout() -> httpx.Timeout:
    """connect 单独给足 20s，read/write/pool 沿用 LLM_TIMEOUT_SECONDS（默认 60s）。

    之前只用一个笼统的短超时会同时卡住建连：冷 DNS 解析约 12s 时直接 ConnectTimeout。
    """
    return httpx.Timeout(
        settings.llm_timeout_seconds, connect=CONNECT_TIMEOUT_SECONDS
    )


def get_client() -> httpx.AsyncClient:
    """进程内复用同一个 AsyncClient，保留 keep-alive 连接池。

    - 不再每次请求新建 client：省掉重复的 DNS 解析 + TCP + TLS 握手（首包超时的主要来源）；
    - trust_env=False：不读取环境变量与 Windows 注册表里的系统代理设置。
      本服务直连 LLM，跳过代理探测可避免首包走不可用代理而长时间等待；
    - AsyncClient 绑定创建它的事件循环，循环变化时（例如脚本里的 asyncio.run）重建。
    """
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is not None and _client_loop is loop and not _client.is_closed:
        return _client
    _client = httpx.AsyncClient(
        timeout=_timeout(),
        limits=_limits,
        trust_env=False,
    )
    _client_loop = loop
    return _client


async def aclose_client() -> None:
    """关闭连接池（应用 lifespan 退出时调用）。"""
    global _client, _client_loop
    client, _client = _client, None
    _client_loop = None
    if client is not None:
        await client.aclose()


async def probe_models(read_timeout_seconds: float = 10.0) -> int:
    """轻量连通性探测：GET {base}/models，顺带预热 DNS/TCP/TLS 与连接池。

    connect 用与正式请求相同的预算（冷 DNS 约 12s，不能压短，否则探测本身也会超时）；
    read 保持短超时，厂商不提供 /models 时也只多花几秒。
    返回 HTTP 状态码；网络异常原样抛出，由调用方决定是否只告警。
    """
    _ensure_configured()
    client = get_client()
    url = settings.llm_base_url.rstrip("/") + "/models"
    response = await client.get(
        url,
        headers=_headers(),
        timeout=httpx.Timeout(read_timeout_seconds, connect=CONNECT_TIMEOUT_SECONDS),
    )
    return response.status_code


def _network_error(exc: httpx.HTTPError) -> str:
    """网络层错误常常 str(exc) 为空，补上异常类型与目标地址，便于定位。"""
    detail = str(exc).strip() or type(exc).__name__
    return f"LLM 网络请求失败：{detail}（目标 {_endpoint()}）"


def _http_error(status: int, body: str) -> LLMError:
    """把厂商错误转成可操作提示：401/403 明确指向 Key，其余保留响应片段。"""
    if status in (401, 403):
        return LLMError(
            f"LLM 认证失败（{status}）：请检查 .env 的 LLM_API_KEY 是否为有效密钥"
            f"（当前配置地址 {settings.llm_base_url}，模型 {settings.llm_model}）"
        )
    if status == 404:
        return LLMError(
            f"LLM 接口不存在（404）：请检查 LLM_BASE_URL 是否包含正确的 /v1 等路径前缀"
            f"（当前 {_endpoint()}）"
        )
    return LLMError(f"LLM 返回 {status}：{body[:300]}")


async def stream_chat(
    messages: list[dict[str, str]],
    usage_out: dict[str, Any] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> AsyncIterator[str]:
    """流式调用，逐段产出增量文本；若厂商在末尾返回 usage，会写入 usage_out。"""
    _ensure_configured()
    client = get_client()
    payload = _payload(messages, True, temperature, max_tokens)
    headers = _headers()
    for attempt in range(CONNECT_RETRIES + 1):
        opened = False
        try:
            async with client.stream(
                "POST",
                _endpoint(),
                json=payload,
                headers=headers,
            ) as response:
                opened = True
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "ignore")
                    raise _http_error(response.status_code, body)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if usage_out is not None and chunk.get("usage"):
                        usage_out.update(chunk["usage"])
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    text = (choices[0].get("delta") or {}).get("content")
                    if text:
                        yield text
            return
        except _CONNECT_STAGE_ERRORS as exc:
            # 只有尚未拿到响应的建连失败才重试：此时服务端没有处理请求，不会重复计费
            if opened or attempt >= CONNECT_RETRIES:
                raise LLMError(_network_error(exc)) from exc
            await asyncio.sleep(CONNECT_RETRY_DELAY_SECONDS)
        except httpx.HTTPError as exc:
            raise LLMError(_network_error(exc)) from exc


async def complete_chat(
    messages: list[dict[str, str]],
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """非流式调用，返回 (content, usage)。"""
    _ensure_configured()
    client = get_client()
    payload = _payload(messages, False, temperature, max_tokens)
    headers = _headers()
    for attempt in range(CONNECT_RETRIES + 1):
        try:
            response = await client.post(_endpoint(), json=payload, headers=headers)
            break
        except _CONNECT_STAGE_ERRORS as exc:
            # 同上：仅建连阶段失败重试一次，已发出/已响应的错误不重试
            if attempt >= CONNECT_RETRIES:
                raise LLMError(_network_error(exc)) from exc
            await asyncio.sleep(CONNECT_RETRY_DELAY_SECONDS)
        except httpx.HTTPError as exc:
            raise LLMError(_network_error(exc)) from exc

    if response.status_code >= 400:
        raise _http_error(response.status_code, response.text)

    try:
        data = response.json()
    except ValueError as exc:
        raise LLMError("LLM 响应不是合法 JSON") from exc

    choices = data.get("choices") or []
    content = ""
    if choices:
        content = (choices[0].get("message") or {}).get("content") or ""
    return content, data.get("usage") or {}
