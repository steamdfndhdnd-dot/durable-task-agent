"""极简 OpenAI 兼容 chat client。

只用 httpx，不引官方 SDK：评测里模型端点可能是任何兼容层（DashScope / vLLM / Ollama），
少一层抽象少一个坑。只实现我们真正用到的能力：system+user 消息、工具调用、usage 回传。
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

# 评测跑批、Temporal activity、命令行探针都从这里拿配置；
# 统一在模块导入时读 .env，免得每个入口各写一遍（load_dotenv 不覆盖已有环境变量）。
load_dotenv(Path(__file__).resolve().parents[1] / ".env")


class LLMError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""
    parse_error: str = ""


@dataclass
class LLMReply:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    finish_reason: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class LLMClient:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float = 120.0,
        extra_headers: dict[str, str] | None = None,
        session_id: str | None = None,
        retries: int = 5,
        backoff: float = 1.0,
    ) -> None:
        self.base_url = (base_url or os.getenv("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")).rstrip("/")
        self.api_key = api_key or os.getenv("LLM_API_KEY", "")
        self.model = model or os.getenv("LLM_MODEL", "qwen-plus")
        self.timeout = timeout
        self.retries = max(1, int(os.getenv("LLM_RETRIES", retries)))
        self.backoff = float(os.getenv("LLM_BACKOFF_SEC", backoff))
        self.retry_status = {408, 409, 425, 429, 500, 502, 503, 504}
        # 网关（Cloudflare 前面）会掐空闲连接，也会在连续请求下偶发 reset。
        # 连接池留短一点、复用少一点，反而比长 keepalive 稳；transport 层再兜一层重试。
        self._client = httpx.Client(
            timeout=timeout,
            transport=httpx.HTTPTransport(retries=3),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2, keepalive_expiry=15.0),
        )

        # 某些网关要求自定义头（如 opencode zen 的 x-opencode-session）才肯路由。
        # 用 LLM_EXTRA_HEADERS 传 JSON，避免为每个网关改代码。
        self.extra_headers: dict[str, str] = {}
        raw_headers = os.getenv("LLM_EXTRA_HEADERS", "").strip()
        if raw_headers:
            try:
                parsed = json.loads(raw_headers)
                if isinstance(parsed, dict):
                    self.extra_headers = {str(k): str(v) for k, v in parsed.items()}
            except json.JSONDecodeError:
                pass
        if extra_headers:
            self.extra_headers.update({str(k): str(v) for k, v in extra_headers.items()})

        self.session_id = session_id or os.getenv("LLM_SESSION_ID", "") or ""
        if "opencode.ai" in self.base_url and "x-opencode-session" not in self.extra_headers:
            # 同一 client 内固定一个 session id：网关按它做路由与复用，换来换去会丢缓存。
            self.session_id = self.session_id or f"dutypilot-{uuid.uuid4().hex[:16]}"
            self.extra_headers["x-opencode-session"] = self.session_id

    # ------------------------------------------------------------------

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> LLMReply:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers.update(self.extra_headers)

        url = f"{self.base_url}/chat/completions"

        # 网关抖动（断连、DNS 解析失败、5xx、限流）不该算成 agent 的失败。
        # pass^k 是连跑 k 次全过，一次网络抽风就会把整条任务打成失败，
        # 所以这里必须重试 —— 否则 90 次跑批的数字测的是网络质量，不是模型能力。
        last_error = ""
        for attempt in range(1, self.retries + 1):
            try:
                resp = self._client.post(url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                last_error = f"网络层失败：{exc}"
            else:
                if resp.status_code < 400:
                    try:
                        return self._parse(resp.json())
                    except json.JSONDecodeError as exc:
                        last_error = f"响应不是合法 JSON：{exc}｜{(resp.text or '')[:200]}"
                elif resp.status_code in self.retry_status:
                    last_error = f"HTTP {resp.status_code}：{resp.text[:200]}"
                    retry_after = resp.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        time.sleep(min(int(retry_after), 20))
                else:
                    # 4xx 里除了限流都是确定性错误（鉴权、参数），重试只会浪费时间
                    raise LLMError(f"LLM 返回 {resp.status_code}：{resp.text[:400]}")

            if attempt < self.retries:
                delay = self.backoff * (2 ** (attempt - 1))
                print(
                    f"  [llm {time.strftime('%H:%M:%S')}] 第 {attempt}/{self.retries} 次失败"
                    f"（{last_error[:100]}），{delay:.1f}s 后重试",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(delay)

        raise LLMError(f"LLM 请求失败（已重试 {self.retries} 次）：{last_error}")

    # ------------------------------------------------------------------

    def _parse(self, data: dict) -> LLMReply:
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"LLM 响应无 choices：{json.dumps(data)[:300]}")

        choice = choices[0]
        message = choice.get("message") or {}
        usage = data.get("usage") or {}

        reply = LLMReply(
            content=(message.get("content") or "").strip(),
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            finish_reason=choice.get("finish_reason") or "",
            raw=data,
        )

        for idx, call in enumerate(message.get("tool_calls") or []):
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            raw_args = fn.get("arguments") or "{}"
            arguments: dict = {}
            parse_error = ""
            if isinstance(raw_args, dict):
                arguments = raw_args
            else:
                try:
                    arguments = json.loads(raw_args or "{}")
                except json.JSONDecodeError as exc:
                    parse_error = str(exc)
            reply.tool_calls.append(
                ToolCall(
                    id=call.get("id") or f"call_{idx}",
                    name=name,
                    arguments=arguments,
                    raw_arguments=raw_args if isinstance(raw_args, str) else json.dumps(raw_args),
                    parse_error=parse_error,
                )
            )
        return reply

    def close(self) -> None:
        self._client.close()