"""助手核心：把会话、上下文、记忆、定时任务整合为一体。

对外提供统一门面 Assistant，GUI 与测试脚本都通过它工作。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from .api_client import ApiClient, ChatResult, estimate_tokens
from .config import ClientConfig
from .conversation import ConversationManager, ContextPlan
from .memory import MemoryManager
from .scheduler import Scheduler, describe_trigger
from .service import ServiceManager
from .store import Store


class Assistant:
    """客户端核心门面。"""

    def __init__(self, store: Store | None = None,
                 on_log: Callable[[str, str], None] | None = None,
                 on_event: Callable[[str, Any], None] | None = None) -> None:
        self.on_log = on_log or (lambda level, text: None)
        self.on_event = on_event or (lambda name, payload: None)

        self.store = store or Store()
        self.cfg: ClientConfig = self.store.load_config()

        self.client = self._build_client(self.cfg)
        self.service = ServiceManager(self.cfg, on_log=self._svc_log)
        self.conversations = ConversationManager(self.store, self.cfg)
        self.memory = MemoryManager(self.store, self.cfg)
        self.conversations.memory_provider = self.memory.provider
        # MCP 动态工具（按需接入外部工具）
        try:
            from .mcp_manager import McpManager
            self.mcp = McpManager(self.store)
        except Exception:  # noqa: BLE001
            self.mcp = None

        self.scheduler = Scheduler(self.store, self.cfg,
                                   runner=self._run_scheduled,
                                   logger=self._sched_log)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # 日志适配
    # ------------------------------------------------------------------

    def _svc_log(self, level: str, text: str) -> None:
        self.on_log(level, text)

    def _sched_log(self, level: str, text: str) -> None:
        self.on_log(level, text)

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------

    def apply_config(self, cfg: ClientConfig) -> None:
        """应用新配置并持久化。"""
        self.cfg = cfg
        self.store.save_config(cfg)
        self.client = self._build_client(cfg)
        self.service.cfg = cfg
        self.conversations.cfg = cfg
        self.memory.cfg = cfg
        self.scheduler.cfg = cfg
        self.on_log("OK", "配置已保存。")

    @staticmethod
    def _build_client(cfg: ClientConfig) -> ApiClient:
        """构造 API 客户端：配置了上游 llm_api_base 时直连上游，否则走本地服务端。"""
        base = (cfg.llm_api_base or "").strip() or cfg.api_base
        return ApiClient(base, timeout=cfg.request_timeout, api_key=cfg.api_key)

    # ------------------------------------------------------------------
    # 服务
    # ------------------------------------------------------------------

    def ensure_service(self) -> bool:
        """确保服务端可用。

        客户端**不负责启动服务端**——服务端是独立的应用程序
        （`python server.py --gui`）。此处只做连接探测：
        探测成功即认为可用；失败则给出明确提示，不尝试拉起。
        """
        if self.service.probe():
            return True
        self.on_log(
            "ERR",
            f"未连接到服务端 {self.cfg.api_base}。"
            "请先启动独立服务端：python server.py --gui --port "
            f"{self.cfg.service_port}",
        )
        return False

    def service_status(self) -> dict[str, Any]:
        ok = self.service.probe()
        info: dict[str, Any] = {
            "api_base": self.cfg.api_base,
            "ready": ok,
            "managed": False,  # 服务端由独立应用管理，客户端不托管
            "pid": None,
        }
        if ok:
            # health 探测始终走本地服务端（api_base），不受上游直连影响
            healthy, detail = self._local_client().health(timeout=30)
            info["health_ok"] = healthy
            info["upstream"] = detail.get("upstream", {})
            if self.cfg.llm_api_base:
                info["llm_api_base"] = self.cfg.llm_api_base
        return info

    def _local_client(self) -> ApiClient:
        """返回指向本地服务端（api_base）的客户端，用于探测等 local 语义操作。"""
        if self.client.api_base.rstrip("/") != self.cfg.api_base.rstrip("/"):
            return ApiClient(self.cfg.api_base, timeout=self.cfg.request_timeout,
                             api_key="")
        return self.client

    # ------------------------------------------------------------------
    # 对话
    # ------------------------------------------------------------------

    def send(
        self,
        conv_id: int,
        text: str,
        *,
        stream: bool = False,
        on_delta: Callable[[str], None] | None = None,
        on_reasoning: Callable[[str], None] | None = None,
        cancel: Callable[[], bool] | None = None,
        enable_tools: bool = True,
        max_rounds: int = 4,
        finalize_hint: str | None = None,
    ) -> tuple[ChatResult, ContextPlan]:
        """发送一条用户消息并取得回复（支持工具调用循环）。

        完整流程：存储用户消息 → 组装上下文 → 工具调用循环
        （模型请求 → 执行工具 → 回填结果，最多 3 轮）→ 存储回复 →
        自动记忆提取 → 返回结果与上下文方案。

        enable_tools=False 时跳过工具循环，单轮直出（适合定时任务等
        纯生成类场景，避免模型冲动调用工具导致输出中断）。
        """
        with self._lock:
            self.conversations.add_user(conv_id, text)
            plan = self.conversations.build_context(conv_id)
            self.on_event("context_plan", plan)

            # 工具调用循环：模型可能需要多轮工具结果才能回答
            from .tools import TOOL_SCHEMAS, execute_tool

            if not enable_tools:
                result = self.client.chat(
                    messages=list(plan.messages),
                    model=self.cfg.model,
                    max_tokens=self.cfg.max_tokens,
                    temperature=self.cfg.temperature,
                    tools=None,
                )
                if result.ok:
                    self.conversations.add_assistant(
                        conv_id, result.content,
                        reasoning=result.reasoning,
                        tool_calls=result.tool_calls,
                        usage=result.usage,
                        elapsed=result.elapsed,
                    )
                    self.on_log(
                        "OK",
                        f"对话完成:{result.elapsed:.1f}s，{len(result.content)} 字，"
                        f"finish={result.finish}（无工具）",
                    )
                else:
                    self.on_log("ERR", f"对话失败：{result.error}")
                self.on_event("conversation_updated", conv_id)
                return result, plan
            tools_used: list[str] = []
            result: ChatResult | None = None
            messages = list(plan.messages)  # 工作副本，随循环增长
            max_rounds = max(1, int(max_rounds))

            # 工具集 = 内置工具 + MCP 动态工具（若有配置）
            def _merged_tools() -> list[dict[str, Any]] | None:
                base = list(TOOL_SCHEMAS)
                mcp_tools = self.mcp.all_tools() if self.mcp else []
                merged = base + mcp_tools
                return merged if merged else None

            for _round in range(max_rounds):
                if cancel and cancel():
                    result = ChatResult(error="已取消（工具循环）")
                    break
                # 最后一轮不带 tools：强制模型基于已收集信息给出最终回答，
                # 避免搜索类任务陷入"不断请求工具"的死循环。
                use_tools = _merged_tools() if _round < max_rounds - 1 else None
                self.on_log("STEP", f"模型调用（第 {_round + 1} 轮"
                                    f"{'——收尾' if use_tools is None else ''}）……")
                # 最后一轮带 finalize_hint：告知模型浏览已到上限、立即输出最终内容
                if finalize_hint and _round == max_rounds - 1:
                    messages = list(messages) + [{
                        "role": "system",
                        "content": finalize_hint,
                    }]
                if stream:
                    result = self.client.chat_stream(
                        messages,
                        model=self.cfg.model,
                        max_tokens=self.cfg.max_tokens,
                        temperature=self.cfg.temperature,
                        tools=use_tools,
                        on_content=on_delta,
                        on_reasoning=on_reasoning,
                        cancel=cancel,
                    )
                else:
                    result = self.client.chat(
                        messages,
                        model=self.cfg.model,
                        max_tokens=self.cfg.max_tokens,
                        temperature=self.cfg.temperature,
                        tools=use_tools,
                    )
                if not result.ok:
                    self.on_log("WARN", f"工具循环第 {_round + 1} 轮失败："
                                        f"{result.error}（finish={result.finish}）")
                    break
                tool_calls = result.tool_calls or []
                if not tool_calls:
                    # 无工具请求时结束循环；若内容为空则需要记录（诊断用）
                    if not (result.content or "").strip():
                        self.on_log("WARN", f"第 {_round + 1} 轮模型无正文且无工具调用"
                                            f"（finish={result.finish}），视为异常结束")
                    break  # 模型不再请求工具，结束循环

                # 执行工具：把模型消息与工具结果依次回填
                messages.append({
                    "role": "assistant",
                    "content": result.content,
                    "tool_calls": [
                        {"id": tc.get("id", f"t{_round}"),
                         "type": "function",
                         "function": {
                             "name": (tc.get("function") or {}).get("name", ""),
                             "arguments": (tc.get("function") or {}).get(
                                 "arguments", "{}"),
                         }}
                        for tc in tool_calls
                    ],
                })
                for tc in tool_calls:
                    fn = (tc.get("function") or {})
                    name = fn.get("name", "")
                    args = fn.get("arguments", "{}")
                    # 路由：MCP 工具名带 "server__" 前缀 → 走 mcp 管理器
                    is_mcp = bool(self.mcp) and "__" in name and \
                        name.split("__", 1)[0] in self.mcp._servers
                    if is_mcp:
                        try:
                            arg_dict: dict[str, Any] = json.loads(args or "{}")
                        except json.JSONDecodeError:
                            arg_dict = {}
                        tool_out = self.mcp.call_tool(name, arg_dict)
                        self.on_log("INFO", f"[MCP工具] {name} → {tool_out[:100]}")
                    else:
                        tool_out = execute_tool(name, args)
                        self.on_log("INFO", f"[工具] {name} → {tool_out[:100]}")
                    tools_used.append(name)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", f"t{_round}"),
                        "content": tool_out,
                    })
                # 继续循环让模型基于工具结果给出最终回答
                if _round == max_rounds - 1:
                    self.on_log("WARN", f"工具调用达到上限（{max_rounds} 轮），"
                                        f"已使用：{tools_used}")

            if result is None:
                result = ChatResult(error="模型无响应")

            # 保存助手回复（含工具调用标记）
            if result.ok:
                self.conversations.add_assistant(
                    conv_id, result.content,
                    reasoning=result.reasoning,
                    tool_calls=result.tool_calls,
                    usage=result.usage,
                    elapsed=result.elapsed,
                )
                extra = f"，工具调用 {len(tools_used)} 次" if tools_used else ""
                self.on_log(
                    "OK",
                    f"对话完成：{result.elapsed:.1f}s，"
                    f"{len(result.content)} 字，finish={result.finish}{extra}",
                )
            else:
                self.on_log("ERR", f"对话失败：{result.error}")

            # 超额则裁剪
            if self.conversations.needs_trim(conv_id):
                ids = self.conversations.trim(conv_id)
                if ids:
                    self.on_log("WARN", f"上下文超限，已裁剪 {len(ids)} 条早期消息。")
                    if self.cfg.summarize_on_trim:
                        summary = self.conversations.make_summary(
                            conv_id, api_client=self.client, cfg=self.cfg)
                        self.on_log("INFO", f"已更新历史摘要（{len(summary)} 字）。")

            # 自动记忆提取
            if self.memory.should_extract(conv_id):
                added = self.memory.extract_from_conversation(
                    conv_id, api_client=self.client)
                if added:
                    self.on_log("OK", f"自动提取长期记忆 {len(added)} 条。")
                    self.on_event("memory_added", added)

            self.on_event("conversation_updated", conv_id)
            return result, plan

    def retry_last(self, conv_id: int, **kwargs) -> tuple[ChatResult, ContextPlan]:
        """重试最后一条用户消息（删除最后的助手回复后重发）。"""
        msgs = self.store.get_messages(conv_id)
        last_user = None
        for msg in reversed(msgs):
            if msg["role"] == "user":
                last_user = msg
                break
        if not last_user:
            return ChatResult(error="没有可重试的用户消息"), ContextPlan()
        # 删除该用户消息之后的内容
        for msg in msgs:
            if msg["id"] > last_user["id"]:
                self.store.delete_message(msg["id"])
        self.store.delete_message(last_user["id"])
        return self.send(conv_id, last_user["content"], **kwargs)

    def regenerate(self, conv_id: int, **kwargs) -> tuple[ChatResult, ContextPlan]:
        """重新生成最后一次回复（保留用户消息，删除其后的助手回复）。"""
        msgs = self.store.get_messages(conv_id)
        last_user = None
        for msg in reversed(msgs):
            if msg["role"] == "user":
                last_user = msg
                break
        if not last_user:
            return ChatResult(error="没有可重新生成的用户消息"), ContextPlan()
        for msg in msgs:
            if msg["id"] > last_user["id"]:
                self.store.delete_message(msg["id"])
        return self._send_existing(conv_id, **kwargs)

    def _send_existing(self, conv_id: int, **kwargs) -> tuple[ChatResult, ContextPlan]:
        """内部：基于现有消息直接生成回复（不追加用户消息）。"""
        with self._lock:
            plan = self.conversations.build_context(conv_id)
            self.on_event("context_plan", plan)
            if kwargs.get("stream"):
                result = self.client.chat_stream(
                    plan.messages, model=self.cfg.model,
                    max_tokens=self.cfg.max_tokens, temperature=self.cfg.temperature,
                    on_content=kwargs.get("on_delta"),
                    on_reasoning=kwargs.get("on_reasoning"),
                    cancel=kwargs.get("cancel"),
                )
            else:
                result = self.client.chat(
                    plan.messages, model=self.cfg.model,
                    max_tokens=self.cfg.max_tokens, temperature=self.cfg.temperature,
                )
            if result.ok:
                self.conversations.add_assistant(
                    conv_id, result.content, reasoning=result.reasoning,
                    usage=result.usage, elapsed=result.elapsed)
                self.on_log("OK", f"重新生成完成：{result.elapsed:.1f}s")
            else:
                self.on_log("ERR", f"重新生成失败：{result.error}")
            self.on_event("conversation_updated", conv_id)
            return result, plan

    # ------------------------------------------------------------------
    # 定时任务执行回调
    # ------------------------------------------------------------------

    def _run_scheduled(self, sched: dict[str, Any]) -> tuple[bool, str, int | None]:
        """执行一条定时任务：向目标会话发送其 prompt。

        返回 (是否成功, 输出文本, 产出会话 id)。
        """
        prompt = sched.get("prompt") or ""
        if not prompt.strip():
            return False, "任务提示词为空", None

        mode = sched.get("conv_mode") or "reuse"
        conv_id = sched.get("conv_id")
        title = f"[定时] {sched.get('name') or '任务'} {time.strftime('%m-%d %H:%M')}"

        if mode == "new" or not conv_id or not self.store.get_conversation(conv_id):
            conv_id = self.conversations.new_conversation(title)
            self.store.update_schedule(sched["id"], conv_id=conv_id)
            self.on_log("INFO", f"定时任务新建会话 #{conv_id}")

        # 定时任务：默认纯生成模式（禁用工具循环，避免冲动调用导致输出中断），
        # 个别任务（schedules.use_tools=1，如 #11 前沿追踪接 Chrome 抓资讯）允许工具。
        # 带工具的收集类任务给更多轮次（浏览页面 → 提炼 → 输出简报）
        enable_tools = bool(sched.get("use_tools") or 0)
        # 带工具的收集类任务给更多轮次（浏览多个页面 → 提炼 → 输出简报）
        max_rounds = 12 if enable_tools else 1
        result, _plan = self.send(conv_id, prompt, stream=False,
                                  enable_tools=enable_tools,
                                  max_rounds=max_rounds,
                                  finalize_hint=(
                                      "已到达浏览轮次上限，请基于已经收集到的资讯"
                                      "立即输出最终完整简报，不要再访问新页面。"
                                      if enable_tools else None))
        if not result.ok:
            return False, result.error, conv_id
        summary = (result.content or "").strip()
        return True, summary[:1500], conv_id

    def run_schedule_once(self, schedule_id: int) -> tuple[bool, str]:
        """同步执行一次指定任务（供测试或脚本调用）。"""
        sched = self.store.get_schedule(schedule_id)
        if not sched:
            return False, "任务不存在"
        conv_id = sched.get("conv_id")
        run_id = self.store.add_run(schedule_id, "running", conv_id=conv_id)
        try:
            ok, output, prod_conv = self._run_scheduled(sched)
        except Exception as exc:  # noqa: BLE001
            ok, output, prod_conv = False, f"{type(exc).__name__}: {exc}", conv_id
        self.store.finish_run(run_id, "success" if ok else "failed",
                              output=output if ok else "", error="" if ok else output,
                              conv_id=prod_conv)
        self.store.update_schedule(
            schedule_id, last_run=time.time(),
            run_count=(sched.get("run_count") or 0) + 1,
            fail_count=(sched.get("fail_count") or 0) + (0 if ok else 1))
        return ok, output

    # ------------------------------------------------------------------
    # 统计
    # ------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        base = self.store.stats()
        base["memory"] = self.memory.stats()
        base["scheduler_running"] = self.scheduler.running
        base["scheduled_running"] = len([s for s in self.store.list_schedules()
                                          if s.get("enabled")])
        return base

    def shutdown(self) -> None:
        """退出前清理：停止调度器。

        服务端是独立进程，客户端**不会**停止它——关闭客户端后服务端继续运行。
        """
        try:
            self.scheduler.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.mcp:
                self.mcp.close_all()
        except Exception:  # noqa: BLE001
            pass
