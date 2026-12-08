"""客户端工具集：让大模型获得实时信息能力（新闻、天气等）。

通过标准 Tool Calling 协议暴露给模型：
    模型发起 tool_calls → 本模块执行 → 结果回填 → 模型基于结果回答

工具：
    web_search        联网搜索新闻/信息（Bing 新闻 RSS，免费无 Key）
    get_weather       实时天气（wttr.in，免费无 Key）
    get_current_time  当前日期时间（模型常混淆，必须提供）

所有工具实现为「尽力而为」：网络失败时返回明确错误说明，
让模型如实告知用户，而不是编造数据。
"""

from __future__ import annotations

import html
import json
import re
import socket
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable

#: 请求超时与 UA
_TIMEOUT = 10
_UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
}

# ---------------------------------------------------------------------------
# 工具定义（schema 注册表，供模型调用）
# ---------------------------------------------------------------------------

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "联网搜索最新新闻、热点、资讯。当用户询问实时信息（新闻、"
                           "热点事件、最新动态）时必须调用。返回相关新闻标题与来源。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "搜索关键词，如：今日头条新闻、AI 行业动态"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查询指定城市（默认北京）的实时天气：温度、湿度、风速、天气现象。"
                           "当用户询问天气 / 温度 / 下雨时必须调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string",
                             "description": "城市中文名或拼音，如：北京、Shanghai"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_current_time",
            "description": "获取当前日期与时间（精确到毫秒，如 2026-12-03 08:59:14.857 毫秒 星期四）。"
                           "任何涉及今天/现在/几点/精确时间毫秒等问题都必须调用，避免模型依赖过时知识。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

#: 工具 name → 执行函数
TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {}


def _register(name: str) -> Callable:
    """装饰器：注册工具执行函数。"""
    def deco(fn: Callable[[dict[str, Any]], str]) -> Callable:
        TOOL_HANDLERS[name] = fn
        return fn
    return deco


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------

def _http_get(url: str, *, timeout: float = _TIMEOUT,
              headers: dict | None = None) -> str:
    """GET 请求，返回 UTF-8 文本；失败抛异常。"""
    req = urllib.request.Request(url, headers=headers or _UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


@_register("web_search")
def web_search(args: dict[str, Any]) -> str:
    """Bing 网页搜索（免费无 Key，解析搜索结果页）。"""
    query = str(args.get("query") or "").strip() or "今日新闻"
    url = ("https://www.bing.com/search?q="
           + urllib.parse.quote(query) + "&setlang=zh-hans&count=8")
    try:
        data = _http_get(url, timeout=12)
    except Exception as exc:  # noqa: BLE001
        return f"搜索失败：{type(exc).__name__}: {exc}"

    # 解析 <h2><a href="...">标题</a></h2>
    items: list[tuple[str, str]] = []
    for match in re.finditer(r'<h2><a[^>]*href="([^"]+)"[^>]*>(.*?)</a></h2>',
                             data, re.S):
        link, raw_title = match.group(1), match.group(2)
        title = html.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        if title and len(title) > 4:
            items.append((title, link))
        if len(items) >= 8:
            break

    if not items:
        # 兜底：尝试提取任意的 <h2> 文本
        for m in re.finditer(r"<h2[^>]*>(.*?)</h2>", data, re.S):
            title = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
            if title and len(title) > 4:
                items.append((title, ""))
            if len(items) >= 8:
                break
    if not items:
        return f"关于「{query}」未搜索到结果。"
    lines = [f"「{query}」搜索结果："]
    for title, link in items:
        line = f"- {title}"
        lines.append(line)
    return "\n".join(lines)


@_register("get_weather")
def get_weather(args: dict[str, Any]) -> str:
    """wttr.in 实时天气（免费无 Key）。"""
    city = str(args.get("city") or "").strip() or "北京"
    # wttr.in 支持中文城市名（拼音/中文均可，中文直接可用）
    enc = urllib.parse.quote(city)
    url = f"https://wttr.in/{enc}?format=%l:+%t+%h+%w+%C&m"
    try:
        text = _http_get(url, headers={"User-Agent": "curl/8.0"}).strip()
    except Exception as exc:  # noqa: BLE001
        return f"天气查询失败：{type(exc).__name__}: {exc}"
    if not text:
        return f"未获取到 {city} 的天气数据。"
    # 示例输出：Beijing: +6°C 23% ↘15km/h Smoky haze
    return f"{city} 实时天气：{text}"


@_register("get_current_time")
def get_current_time(args: dict[str, Any]) -> str:
    """精确当前时间（毫秒级）。"""
    now = datetime.now()
    weekday = "一二三四五六日"[now.isoweekday() - 1]
    return (f"{now.strftime('%Y-%m-%d %H:%M:%S')}."
            f"{now.microsecond // 1000:03d} 毫秒 星期{weekday}")


def execute_tool(name: str, arguments: str | dict) -> str:
    """执行工具，返回给模型的文本结果。"""
    if not arguments:
        arg_dict: dict[str, Any] = {}
    elif isinstance(arguments, str):
        try:
            arg_dict = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            arg_dict = {"raw": arguments}
    else:
        arg_dict = arguments
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return f"错误：未知工具 {name}。可用工具：{', '.join(TOOL_HANDLERS)}"
    try:
        if name == "web_search" and not arg_dict.get("query"):
            arg_dict["query"] = "今日新闻"
        if name == "get_weather" and not arg_dict.get("city"):
            arg_dict["city"] = "北京"
        return handler(arg_dict)
    except Exception as exc:  # noqa: BLE001
        return f"工具 {name} 执行异常：{type(exc).__name__}: {exc}"


def tool_log_line(tool_name: str, result: str) -> str:
    """把工具执行摘要写入日志（不限人类可读）。"""
    return f"[工具] {tool_name} → {result[:120]}"
