"""MCP（Model Context Protocol）工具管理器。

让客户端具备「按需求动态接入外部工具」的能力：

- 管理一组 MCP 服务器的配置（存储于 SQLite settings.mcp_configs）
- 通过 stdio 协议连接 MCP server，拉取其提供的工具清单
- 把 MCP 工具动态合并进模型可用的工具列表（与内置工具同等待遇）
- 模型发起 tool_call 时，路由到对应 MCP server 执行并回填结果

设计原则：
- 每个 MCP server 按需惰性连接（调用时才建会话），避免常驻连接浪费
- 单次调用串行执行，超时保护，失败不影响其他工具
- 依赖 mcp SDK（pip install mcp）

配置格式（settings 表 mcp_configs，JSON 数组）：
    [
        {
            "name": "filesystem",
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:/"],
            "env": {},
            "enabled": true,
            "description": "文件系统访问"
        }
    ]
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from typing import Any

# mcp SDK 为可选依赖：未安装时本模块降级为「无 MCP 能力」
try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    MCP_AVAILABLE = True
except Exception:  # noqa: BLE001
    ClientSession = None
    StdioServerParameters = None
    stdio_client = None
    MCP_AVAILABLE = False

from .store import Store


#: 单次工具调用超时（秒）
CALL_TIMEOUT = 45.0
#: 建立连接超时（秒）
CONNECT_TIMEOUT = 60.0


def _parse_json_text(text: str) -> str:
    """MCP 工具结果可能是结构化 content 数组，转成文本。"""
    if not text:
        return "（无返回内容）"
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return str(text)[:2000]
    if isinstance(obj, list):
        parts = []
        for item in obj:
            if isinstance(item, dict):
                if item.get("type") in ("text", "output_text"):
                    parts.append(str(item.get("text", "")))
                elif item.get("type") == "image":
                    parts.append(f"[base64 图片 {len(item.get('data',''))} 字符]")
                else:
                    parts.append(json.dumps(item, ensure_ascii=False)[:500])
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)[:2000]
    if isinstance(obj, dict):
        return json.dumps(obj, ensure_ascii=False)[:2000]
    return str(obj)[:2000]


#: OpenAI 工具 schema 不支持的 JSON-Schema 关键词（递归移除）
_OPENAI_FORBIDDEN_KEYS = (
    "$schema", "$id", "$comment", "additionalProperties", "definitions",
    "$defs", "examples", "const", "patternProperties", "dependencies",
)


def _sanitize_schema(node):
    """递归清洗 JSON-Schema：剔除 OpenAI tools 不支持的字段。

    OpenAI 函数工具仅支持 type/properties/required/description/items/
    enum/minimum/maximum 等子集；MCP 原样透传的 $schema、additionalProperties
    等会让上游 API 报错或行为异常。
    """
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k in _OPENAI_FORBIDDEN_KEYS:
                continue
            out[k] = _sanitize_schema(v)
        return out
    if isinstance(node, list):
        return [_sanitize_schema(x) for x in node]
    return node


class McpManager:
    """MCP 工具管理器。

    设计：
    - 单条后台线程承载 asyncio 事件循环（daemon 线程）
    - 每个 MCP server 的连接（stdio_ctx + ClientSession）**常驻缓存**，
      同一 server 的多次工具调用复用同一会话 —— 保证 Chrome 这类有状态
      服务器（页面、标签、登录态）在任务的多个工具步骤之间不丢失
    - 所有 public 方法线程安全（通过 run_coroutine_threadsafe 投递到事件循环）
    """

    def __init__(self, store: Store) -> None:
        self.store = store
        self._servers: dict[str, dict[str, Any]] = {}  # name → config
        self._tools_cache: dict[str, list[dict[str, Any]]] = {}  # name → tools
        self._conns: dict[str, dict[str, Any]] = {}  # name → {"ctx":..., "session":...}
        self._last_error: str = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_ready = threading.Event()
        self._start_loop_thread()
        self._load()

    # ------------------------------------------------------------------
    # 事件循环线程
    # ------------------------------------------------------------------

    def _start_loop_thread(self) -> None:
        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._loop_ready.set()
            loop.run_forever()
        t = threading.Thread(target=_runner, daemon=True,
                             name="mcp-event-loop")
        t.start()
        # 等待事件循环就绪
        self._loop_ready.wait(timeout=10)

    def _run_on_loop(self, coro_factory: Any) -> Any:
        """把协程投递到常驻事件循环，同步等待结果（线程安全）。"""
        if self._loop and self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(coro_factory(), self._loop)
            return fut.result(timeout=CONNECT_TIMEOUT + CALL_TIMEOUT + 15)
        # 兜底：事件循环不可用时临时起一个
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro_factory())
        finally:
            loop.close()

    # ------------------------------------------------------------------
    # 配置持久化
    # ------------------------------------------------------------------

    def _load(self) -> None:
        raw = self.store.get_setting("mcp_configs")
        if not raw:
            self._servers = {}
            return
        try:
            servers = json.loads(raw)
            self._servers = {s["name"]: s for s in servers if s.get("name")}
        except (json.JSONDecodeError, TypeError, KeyError):
            self._servers = {}

    def reload(self) -> None:
        """从数据库重新加载配置（供 GUI 刷新等场景，保持内存同步）。"""
        old_servers = set(self._servers)
        self._load()
        new_servers = set(self._servers)
        # 配置变动过 / 新出现的 server，其工具缓存作废
        for name in (old_servers ^ new_servers):
            self._tools_cache.pop(name, None)
            self.close_server(name)

    def _save(self) -> None:
        self.store.set_setting(
            "mcp_configs",
            json.dumps(list(self._servers.values()), ensure_ascii=False))

    def list_servers(self) -> list[dict[str, Any]]:
        """返回 MCP 服务器配置列表（含状态）。"""
        out = []
        for cfg in self._servers.values():
            item = dict(cfg)
            item["tools_count"] = len(self._tools_cache.get(cfg["name"], []))
            item["mcp_available"] = MCP_AVAILABLE
            out.append(item)
        return out

    def add_server(self, name: str, command: str, args: list[str],
                   *, env: dict[str, str] | None = None,
                   description: str = "", enabled: bool = True) -> None:
        """添加 / 更新一个 MCP 服务器配置。"""
        self._servers[name] = {
            "name": name, "command": command, "args": args or [],
            "env": env or {}, "description": description,
            "enabled": enabled, "added_at": time.time(),
        }
        self._tools_cache.pop(name, None)
        # 配置变更 → 关闭旧连接，下次调用按新配置重连
        self.close_server(name)
        self._save()

    def remove_server(self, name: str) -> None:
        self._servers.pop(name, None)
        self._tools_cache.pop(name, None)
        self.close_server(name)
        self._save()

    def set_enabled(self, name: str, enabled: bool) -> None:
        if name in self._servers:
            self._servers[name]["enabled"] = enabled
            if not enabled:
                self.close_server(name)
            self._save()

    def clear_cache(self, name: str) -> None:
        """清除某 server 的工具缓存（下次调用重新发现）。"""
        self._tools_cache.pop(name, None)

    # ------------------------------------------------------------------
    # MCP 连接与工具发现
    # ------------------------------------------------------------------

    async def _ensure_conn_async(self, name: str) -> ClientSession | None:
        """返回（必要时建立）name 的常驻会话。"""
        cfg = self._servers.get(name)
        if not cfg or not cfg.get("enabled") or not MCP_AVAILABLE:
            self._last_error = f"服务器 {name} 不存在/未启用/SDK 不可用"
            return None
        # 已有可用连接则复用
        existing = self._conns.get(name)
        if existing and existing.get("session") is not None:
            return existing["session"]
        # 建立新连接
        params = StdioServerParameters(
            command=cfg["command"],
            args=cfg.get("args") or [],
            env=cfg.get("env") or {},
        )
        try:
            stdio_ctx = stdio_client(params)
            read, write = await asyncio.wait_for(
                stdio_ctx.__aenter__(), timeout=CONNECT_TIMEOUT)
            session = await asyncio.wait_for(
                ClientSession(read, write).__aenter__(), timeout=CONNECT_TIMEOUT)
            await asyncio.wait_for(session.initialize(), timeout=CONNECT_TIMEOUT)
            self._conns[name] = {"ctx": stdio_ctx, "session": session}
            return session
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            return None

    def close_server(self, name: str) -> None:
        """主动关闭某 MCP server 的常驻连接（浏览器会一并关闭）。"""
        if name not in self._conns and self._loop:
            return
        conn = self._conns.pop(name, None)
        if not conn:
            return

        async def _close() -> None:
            session, ctx = conn["session"], conn["ctx"]
            try:
                if session:
                    await session.__aexit__(None, None, None)
            except Exception:
                pass
            try:
                if ctx:
                    await ctx.__aexit__(None, None, None)
            except Exception:
                pass
        try:
            if self._loop and self._loop.is_running():
                asyncio.run_coroutine_threadsafe(_close(), self._loop).result(timeout=15)
            else:
                loop = asyncio.new_event_loop()
                try:
                    loop.run_until_complete(_close())
                finally:
                    loop.close()
        except Exception:  # noqa: BLE001
            pass

    def close_all(self) -> None:
        """关闭全部常驻连接（进程退出时调用）。"""
        for name in list(self._conns):
            self.close_server(name)

    async def _list_tools_async(self, name: str) -> list[dict[str, Any]]:
        if not MCP_AVAILABLE:
            return []
        session = await self._ensure_conn_async(name)
        if not session:
            return []
        try:
            result = await asyncio.wait_for(session.list_tools(), timeout=CONNECT_TIMEOUT)
            tools = []
            for t in result.tools:
                # 兼容 mcp SDK 1.x(inputSchema) / 2.x(input_schema)
                schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
                if schema is None:
                    schema = {"type": "object", "properties": {}}
                # 清洗掉 OpenAI tools 不支持的 JSON-Schema 字段
                schema = _sanitize_schema(schema)
                mcp_tool = {
                    "type": "function",
                    "function": {
                        "name": f"{name}__{t.name}",
                        "description": f"[MCP:{name}] {t.description or t.name}",
                        "parameters": schema,
                    },
                    "_mcp_server": name,
                    "_mcp_tool_name": t.name,
                }
                tools.append(mcp_tool)
            return tools
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"list_tools 失败：{type(exc).__name__}: {exc}"
            return []

    def discover_tools(self, name: str) -> list[dict[str, Any]]:
        """拉取某 MCP server 的工具清单（阻塞，供 GUI/启动时调用）。

        连接会常驻缓存，因此后续工具调用直接复用。
        """
        try:
            tools = self._run_on_loop(lambda: self._list_tools_async(name))
            self._tools_cache[name] = tools
            return tools
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"discover_tools: {type(exc).__name__}: {exc}"
            return []

    def all_tools(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        """汇总所有启用 MCP server 的工具（带缓存）。"""
        merged: list[dict[str, Any]] = []
        for name, cfg in self._servers.items():
            if not cfg.get("enabled"):
                continue
            tools = self._tools_cache.get(name)
            if tools is None or refresh:
                tools = self.discover_tools(name)
            merged.extend(tools)
        return merged

    # ------------------------------------------------------------------
    # 工具调用路由
    # ------------------------------------------------------------------

    async def _call_tool_async(self, mcp_tool_name: str, server_name: str,
                               arguments: dict[str, Any]) -> str:
        session = await self._ensure_conn_async(server_name)
        if not session:
            return (f"MCP 服务器 {server_name} 连接失败"
                    f"（{self._last_error}）。")
        try:
            result = await asyncio.wait_for(
                session.call_tool(mcp_tool_name, arguments or {}),
                timeout=CALL_TIMEOUT)
            # result.content 为 TextContent/ImageContent 等对象列表
            parts: list[str] = []
            for item in (result.content or []):
                if hasattr(item, "text"):
                    parts.append(str(item.text))
                elif hasattr(item, "data"):
                    parts.append(f"[图片 {len(item.data)} 字符 base64]")
                else:
                    parts.append(str(item))
            text = "\n".join(p for p in parts if p)
            return text[:2000] or "（无返回内容）"
        except asyncio.TimeoutError:
            return f"MCP 工具 {mcp_tool_name} 调用超时（{CALL_TIMEOUT}s）。"
        except Exception as exc:  # noqa: BLE001
            # 连接可能已失效：尝试关闭旧连接，下次调用重连
            if isinstance(exc, (ConnectionError, BrokenPipeError, EOFError)):
                self.close_server(server_name)
            return f"MCP 工具 {mcp_tool_name} 调用失败：{type(exc).__name__}: {exc}"

    def call_tool(self, full_name: str, arguments: dict[str, Any]) -> str:
        """调度一个 MCP 工具调用（full_name = 'server__toolname'）。"""
        if "__" not in full_name:
            return f"错误：非法 MCP 工具名 {full_name}（应为 server__tool）。"
        server_name, mcp_tool_name = full_name.split("__", 1)
        if server_name not in self._servers:
            return f"错误：未配置 MCP 服务器 {server_name}。"
        try:
            out = self._run_on_loop(
                lambda: self._call_tool_async(mcp_tool_name, server_name, arguments))
            return out
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"call_tool: {type(exc).__name__}: {exc}"
            return f"MCP 调用异常：{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------------
    # 统计
    # ------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        return {
            "available": MCP_AVAILABLE,
            "servers": len([s for s in self._servers.values() if s.get("enabled")]),
            "tools": len(self.all_tools()),
            "server_list": [
                {"name": n, "tools": len(self._tools_cache.get(n, []))}
                for n in self._servers
            ],
        }
