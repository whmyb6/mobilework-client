"""OpenAI 兼容 API 客户端。

对接本机 `mobilework-openai-api` 服务（OpenAI 协议），提供：
- chat()        非流式对话
- chat_stream() 流式对话（逐块回调）
- list_models() 模型清单
- health()/ready() 健康与就绪探测

同时提供 token 估算工具（无 tiktoken 依赖的近似算法），
用于上下文管理与裁剪决策。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

# ---------------------------------------------------------------------------
# token 估算
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """近似估算 token 数。

    规则（无第三方依赖的工程近似）：
    - ASCII 字符：约 4 字符/token
    - CJK 及其他非 ASCII 字符：约 1 字符/token（中文通常 1 字 1~2 token）
    该估算偏保守（宁多不少），便于裁剪时留有余量。
    """
    if not text:
        return 0
    ascii_count = sum(1 for ch in text if ord(ch) < 128)
    other_count = len(text) - ascii_count
    return max(1, ascii_count // 4 + other_count)


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """估算消息列表的总 token（含每条消息的固定开销）。"""
    total = 0
    for msg in messages:
        total += 4  # 每条消息的角色与分隔开销
        content = msg.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    total += estimate_tokens(str(part.get("text", "")))
                else:
                    total += 85  # 图片等部件的固定估算
        if msg.get("tool_calls"):
            total += estimate_tokens(json.dumps(msg["tool_calls"], ensure_ascii=False))
    return total + 2


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class ChatResult:
    """一次对话的结果。"""

    content: str = ""
    reasoning: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish: str = "stop"
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    elapsed: float = 0.0
    error: str = ""
    #: 流式解析到的 SSE 数据帧数（反映服务端真实分块，不受 TCP 聚合影响）
    delta_count: int = 0
    #: 触发 on_content 回调的次数（受网络分包影响，仅供参考）
    callback_count: int = 0

    @property
    def ok(self) -> bool:
        return not self.error


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class ApiClient:
    """OpenAI 兼容 API 客户端。"""

    def __init__(self, api_base: str, *, timeout: float = 300.0,
                 api_key: str = "") -> None:
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self.api_key = (api_key or "").strip()

    # -- 工具 --------------------------------------------------------------

    def _url(self, path: str) -> str:
        """拼接完整 URL，自动去重重复路径段。

        兼容两种 api_base 写法：
        - http://host:port           → http://host:port/v1/models
        - http://host:port/v1        → http://host:port/v1/models （不重复 /v1）
        """
        base = self.api_base.rstrip("/")
        rel = path.lstrip("/")
        # 若请求路径以 /v1 开头且 base 已以 /v1 结尾，去掉重复前缀
        if rel.startswith("v1/") and base.endswith("/v1"):
            rel = rel[len("v1/"):]
        elif rel == "v1" and base.endswith("/v1"):
            rel = ""
        if not rel:
            return base
        return f"{base}/{rel}"

    def _request(self, method: str, path: str, body: Any = None,
                 timeout: float | None = None) -> tuple[int, bytes, str]:
        data = None
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self._url(path), data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return resp.status, resp.read(), ""
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), ""
        except Exception as exc:  # noqa: BLE001
            return 0, b"", f"{type(exc).__name__}: {exc}"

    # -- 探测 --------------------------------------------------------------

    def ready(self, timeout: float = 3.0) -> bool:
        status, _, _ = self._request("GET", "/ready", timeout=timeout)
        return status == 200

    def health(self, timeout: float = 30.0) -> tuple[bool, dict[str, Any]]:
        status, body, err = self._request("GET", "/health", timeout=timeout)
        if err:
            return False, {"error": err}
        try:
            obj = json.loads(body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return False, {"error": "响应非 JSON"}
        return status == 200, obj

    def list_models(self, timeout: float = 30.0) -> list[dict[str, Any]]:
        status, body, err = self._request("GET", "/v1/models", timeout=timeout)
        if err or status != 200:
            return []
        try:
            return json.loads(body.decode("utf-8", errors="replace")).get("data", [])
        except json.JSONDecodeError:
            return []

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str = "auto",
        max_tokens: int = 4000,
        temperature: float | None = 0.7,
        tools: list[dict[str, Any]] | None = None,
        timeout: float | None = None,
    ) -> ChatResult:
        """非流式对话。"""
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if temperature is not None:
            body["temperature"] = temperature
        if tools:
            body["tools"] = tools

        t0 = time.time()
        status, raw, err = self._request("POST", "/v1/chat/completions", body, timeout)
        elapsed = time.time() - t0

        if err:
            return ChatResult(error=f"请求失败：{err}", elapsed=elapsed)
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return ChatResult(error=f"响应非 JSON：{raw[:200]!r}", elapsed=elapsed)
        if status != 200:
            message = (obj.get("error") or {}).get("message") or str(obj)[:200]
            return ChatResult(error=f"HTTP {status}：{message}", elapsed=elapsed, usage={})

        choices = obj.get("choices") or []
        if not choices:
            return ChatResult(error=f"响应缺少 choices：{str(obj)[:200]}", elapsed=elapsed)
        msg = choices[0].get("message") or {}
        return ChatResult(
            content=msg.get("content") or "",
            reasoning=msg.get("reasoning_content") or msg.get("reasoning") or "",
            tool_calls=msg.get("tool_calls") or [],
            finish=choices[0].get("finish_reason") or "stop",
            model=obj.get("model", ""),
            usage=obj.get("usage") or {},
            elapsed=elapsed,
        )

    def chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str = "auto",
        max_tokens: int = 4000,
        temperature: float | None = 0.7,
        timeout: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        on_content: Callable[[str], None] | None = None,
        on_reasoning: Callable[[str], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> ChatResult:
        """流式对话，逐块回调。

        cancel() 返回 True 时提前终止（断开连接）。
        支持 tools 与流式 tool_calls 增量累积（OpenAI SSE 约定）。
        """
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if temperature is not None:
            body["temperature"] = temperature
        if tools:
            body["tools"] = tools

        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self._url("/v1/chat/completions"), data=data, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8",
                     "Accept": "text/event-stream"},
        )
        t0 = time.time()
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        finish = "stop"
        model_name = ""
        usage: dict[str, Any] = {}
        delta_count = 0
        callback_count = 0
        # 流式 tool_calls 增量累积：OpenAI 以 index 标识同一工具调用，
        # delta.function.arguments 是分片 JSON 字符串，需要拼接。
        tool_calls_acc: dict[int, dict[str, Any]] = {}

        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                buf = b""
                while True:
                    if cancel and cancel():
                        break
                    chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line.startswith(b"data:"):
                            continue
                        payload = line[5:].strip().decode("utf-8", errors="replace")
                        if payload == "[DONE]":
                            buf = b""
                            raise StopIteration
                        try:
                            obj = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        if obj.get("model"):
                            model_name = obj["model"]
                        if isinstance(obj.get("usage"), dict):
                            usage = obj["usage"]
                        for choice in obj.get("choices") or []:
                            delta = choice.get("delta") or {}
                            if delta.get("content"):
                                delta_count += 1
                                content_parts.append(delta["content"])
                                if on_content:
                                    callback_count += 1
                                    on_content(delta["content"])
                            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                            if reasoning:
                                delta_count += 1
                                reasoning_parts.append(reasoning)
                                if on_reasoning:
                                    on_reasoning(reasoning)
                            # 流式工具调用增量：同一 index 的 id/name/arguments 分多次到达
                            for tc in delta.get("tool_calls") or []:
                                idx = tc.get("index", 0)
                                slot = tool_calls_acc.setdefault(idx, {
                                    "id": "", "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                })
                                if tc.get("id"):
                                    slot["id"] = tc["id"]
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    slot["function"]["name"] = fn["name"]
                                if fn.get("arguments"):
                                    slot["function"]["arguments"] += fn["arguments"]
                                delta_count += 1
                            if choice.get("finish_reason"):
                                finish = choice["finish_reason"]
        except StopIteration:
            pass
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:  # noqa: BLE001
                detail = ""
            return ChatResult(error=f"HTTP {exc.code}：{detail}",
                              elapsed=time.time() - t0)
        except Exception as exc:  # noqa: BLE001
            return ChatResult(error=f"流式请求失败：{type(exc).__name__}: {exc}",
                              elapsed=time.time() - t0)

        tool_calls = [tool_calls_acc[k] for k in sorted(tool_calls_acc)] \
            if tool_calls_acc else []
        return ChatResult(
            content="".join(content_parts),
            reasoning="".join(reasoning_parts),
            tool_calls=tool_calls,
            finish=finish,
            model=model_name,
            usage=usage,
            elapsed=time.time() - t0,
            delta_count=delta_count,
            callback_count=callback_count,
        )
