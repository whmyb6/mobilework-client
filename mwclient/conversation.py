"""会话管理与上下文管理。

会话管理（多对话任务）：
- 新建 / 切换 / 重命名 / 归档 / 删除会话
- 每会话独立的消息历史、系统提示、摘要

上下文管理：
- token 估算与预算控制
- 超出窗口时自动裁剪（保留最近 N 条 + 系统提示 + 记忆）
- 裁剪时生成滚动摘要，避免丢失早期信息
- 组装最终请求（system + 摘要 + 记忆 + 近期消息）

裁剪策略（优先级从高到低保留）：
    1. 系统提示
    2. 长期记忆注入块
    3. 历史摘要
    4. 最近 keep_recent 条消息
    5. 更早的消息（按 token 预算尽量保留，超出才裁剪）
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .api_client import estimate_messages_tokens, estimate_tokens
from .config import ClientConfig
from .store import Store


@dataclass
class ContextPlan:
    """一次请求的上下文组装方案（便于在 GUI 中可视化）。"""

    messages: list[dict[str, Any]] = field(default_factory=list)
    used_tokens: int = 0
    budget: int = 0
    trimmed_count: int = 0
    trimmed_message_ids: list[int] = field(default_factory=list)
    has_summary: bool = False
    memory_count: int = 0
    now_text: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def usage_ratio(self) -> float:
        return (self.used_tokens / self.budget) if self.budget else 0.0


class ConversationManager:
    """会话 + 上下文管理。"""

    def __init__(self, store: Store, cfg: ClientConfig) -> None:
        self.store = store
        self.cfg = cfg
        #: 记忆检索回调：由 MemoryManager 注入，返回可注入的记忆文本列表
        self.memory_provider = None
        #: build_context 轻量缓存：{conv_id: (key, ContextPlan)}
        #: key = (会话 updated_at, 消息最大 id, 记忆库活跃条数, 注入开关)
        #: 数据未变化时直接复用，避免切换会话反复做记忆检索与 token 估算
        self._ctx_cache: dict[int, tuple[tuple, ContextPlan]] = {}

    def _ctx_cache_key(self, conv_id: int) -> tuple:
        conv = self.store.get_conversation(conv_id) or {}
        max_msg_id = self.store.max_message_id(conv_id)
        mem_count = self.store.active_memory_count()
        # 时间戳纳入缓存键：当前时间注入随调用变化，必须失效旧缓存
        now_ts = int(time.time())  # 秒级变更即失效
        return (conv.get("updated_at") or 0, max_msg_id, mem_count,
                bool(self.cfg.inject_memory), now_ts)

    # ------------------------------------------------------------------
    # 会话 CRUD
    # ------------------------------------------------------------------

    def new_conversation(self, title: str = "", system: str = "") -> int:
        if not title:
            title = f"对话 {time.strftime('%m-%d %H:%M:%S')}"
        if not system:
            system = self.default_system_prompt()
        return self.store.create_conversation(title, system)

    def default_system_prompt(self) -> str:
        return (
            "你是 MobileWork 智能助手，运行在本机客户端中。"
            "回答准确、简洁、有条理；不确定时明确说明。"
        )

    def list_conversations(self) -> list[dict[str, Any]]:
        return self.store.list_conversations()

    def get(self, conv_id: int) -> dict[str, Any] | None:
        return self.store.get_conversation(conv_id)

    def ensure_conversation(self, conv_id: int | None = None) -> int:
        """确保存在一个可用的会话，返回其 id。"""
        if conv_id is not None and self.store.get_conversation(conv_id):
            return conv_id
        existing = self.store.list_conversations()
        if existing:
            return existing[0]["id"]
        return self.new_conversation()

    def rename(self, conv_id: int, title: str) -> None:
        self.store.rename_conversation(conv_id, title)

    def archive(self, conv_id: int, archived: bool = True) -> None:
        self.store.update_conversation(conv_id, archived=1 if archived else 0)

    def delete(self, conv_id: int) -> None:
        self.store.delete_conversation(conv_id)

    def clear(self, conv_id: int) -> None:
        self.store.clear_messages(conv_id)
        self.store.update_conversation(conv_id, summary="")

    def auto_title(self, conv_id: int, first_user_text: str) -> None:
        """用首条用户消息生成标题（若仍是默认标题）。"""
        conv = self.store.get_conversation(conv_id)
        if not conv:
            return
        title = (conv.get("title") or "")
        if not title.startswith("对话 "):
            return
        clean = " ".join(first_user_text.split())
        if clean:
            self.store.rename_conversation(conv_id, clean[:24] + ("…" if len(clean) > 24 else ""))

    # ------------------------------------------------------------------
    # 消息
    # ------------------------------------------------------------------

    def add_user(self, conv_id: int, text: str) -> int:
        self.auto_title(conv_id, text)
        return self.store.add_message(conv_id, "user", text,
                                      tokens=estimate_tokens(text) + 4)

    def add_assistant(self, conv_id: int, text: str, *, reasoning: str = "",
                      tool_calls: Any = None, usage: dict | None = None,
                      elapsed: float = 0.0) -> int:
        tokens = estimate_tokens(text) + 4
        if usage:
            tokens = int(usage.get("completion_tokens") or tokens)
        return self.store.add_message(
            conv_id, "assistant", text, reasoning=reasoning or "",
            tool_calls=tool_calls, tokens=tokens,
            meta={"usage": usage or {}, "elapsed": round(elapsed, 2)},
        )

    def add_system(self, conv_id: int, text: str) -> int:
        return self.store.add_message(conv_id, "system", text,
                                      tokens=estimate_tokens(text) + 4)

    def history(self, conv_id: int) -> list[dict[str, Any]]:
        return self.store.get_messages(conv_id)

    def history_with_trimmed(self, conv_id: int) -> list[dict[str, Any]]:
        return self.store.get_messages(conv_id, include_trimmed=True)

    def set_system_prompt(self, conv_id: int, system: str) -> None:
        self.store.update_conversation(conv_id, system=system)

    # ------------------------------------------------------------------
    # 上下文组装
    # ------------------------------------------------------------------

    def build_context(self, conv_id: int, *, budget_override: int | None = None) -> ContextPlan:
        """按预算组装一次请求的上下文。"""
        cfg = self.cfg
        budget = budget_override or cfg.context_window
        # 为模型输出预留空间
        reserve = min(cfg.max_tokens, budget // 2)
        input_budget = max(512, budget - reserve)

        # 轻量缓存：会话/消息/记忆未变化时复用上次方案（切换会话提速）
        cache_key = self._ctx_cache_key(conv_id)
        cached = self._ctx_cache.get(conv_id)
        if cached is not None and cached[0] == cache_key and \
                budget_override is None:
            return cached[1]

        conv = self.store.get_conversation(conv_id) or {}
        plan = ContextPlan(budget=input_budget)
        system_prompt = conv.get("system") or self.default_system_prompt()

        prepend: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]

        # 注入当前精确时间（毫秒级）：模型无法读取本机时钟，
        # 必须在上下文里提供真实时间，否则只能凭过时知识回答。
        now = datetime.now()
        weekday = "一二三四五六日"[now.isoweekday() - 1]
        now_text = (f"【当前时间 {now.strftime('%Y-%m-%d %H:%M:%S')}."
                    f"{now.microsecond // 1000:03d} 毫秒 星期{weekday}】")
        prepend.append({"role": "system", "content": now_text})
        plan.now_text = now_text

        # 记忆注入
        if cfg.inject_memory and self.memory_provider:
            mem_text = self.memory_provider(conv_id, cfg.memory_inject_limit)
            if mem_text:
                prepend.append({"role": "system", "content": mem_text})
                plan.memory_count = mem_text.count("\n- ") or 1
                plan.notes.append(f"注入长期记忆 {plan.memory_count} 条")

        # 历史摘要
        summary = (conv.get("summary") or "").strip()
        if summary:
            prepend.append({"role": "system", "content": f"【历史摘要】\n{summary}"})
            plan.has_summary = True
            plan.notes.append("注入历史摘要")

        # 历史消息（只取未裁剪的）
        history = self.store.get_messages(conv_id)
        base_tokens = estimate_messages_tokens(prepend)
        plan.used_tokens = base_tokens

        keep_recent = max(1, cfg.keep_recent)
        fixed_recent = history[-keep_recent:]
        earlier = history[:-keep_recent]

        recent_tokens = estimate_messages_tokens(
            [{"role": m["role"], "content": m["content"],
              "tool_calls": m.get("tool_calls") or None} for m in fixed_recent]
        )

        # 先在预算内尽量保留更早的消息（从近到远）
        kept_earlier: list[dict[str, Any]] = []
        remaining = input_budget - base_tokens - recent_tokens
        for msg in reversed(earlier):
            cost = estimate_messages_tokens(
                [{"role": msg["role"], "content": msg["content"],
                  "tool_calls": msg.get("tool_calls") or None}]
            )
            if cost <= remaining:
                kept_earlier.append(msg)
                remaining -= cost
            else:
                plan.trimmed_message_ids.append(msg["id"])

        kept_earlier.reverse()
        plan.trimmed_count = len(plan.trimmed_message_ids)

        assembled = list(prepend)
        for msg in kept_earlier + fixed_recent:
            item: dict[str, Any] = {"role": msg["role"], "content": msg["content"]}
            if msg.get("tool_calls"):
                item["tool_calls"] = msg["tool_calls"]
                if msg["role"] == "assistant" and not msg["content"]:
                    item["content"] = None
            assembled.append(item)

        plan.messages = assembled
        plan.used_tokens = estimate_messages_tokens(assembled)
        if plan.trimmed_count:
            plan.notes.append(f"裁剪早期消息 {plan.trimmed_count} 条（可生成摘要）")
        # 写缓存（仅在不超过条目数上限时缓存，防止缓存膨胀）
        if len(self._ctx_cache) < 64:
            self._ctx_cache[conv_id] = (cache_key, plan)
        return plan

    # ------------------------------------------------------------------
    # 裁剪与摘要
    # ------------------------------------------------------------------

    def needs_trim(self, conv_id: int, *, budget_override: int | None = None) -> bool:
        """判断当前会话是否超出上下文预算。"""
        plan = self.build_context(conv_id, budget_override=budget_override)
        return plan.trimmed_count > 0 or plan.used_tokens > plan.budget

    def trim(self, conv_id: int, *, dry_run: bool = False,
             budget_override: int | None = None) -> list[int]:
        """执行裁剪，返回被标记为已裁剪的消息 id 列表。

        注意：必须使用与判断相同的预算，否则会出现
        「判断需要裁剪、执行却按大预算不裁」的不一致。
        """
        plan = self.build_context(conv_id, budget_override=budget_override)
        ids = plan.trimmed_message_ids
        if ids and not dry_run:
            self.store.mark_trimmed(ids)
        return ids

    def make_summary(
        self,
        conv_id: int,
        *,
        api_client=None,
        cfg: ClientConfig | None = None,
    ) -> str:
        """对已被裁剪的消息生成结构化记忆卡片（分层记忆 L2/L3）。

        产出为固定格式的记忆卡片，而非自由文本：
            【事实】…  【偏好】…  【任务】…  【决定】…  【数据】…
        卡片采用**增量合并**（L3）：把已有摘要 + 新增裁剪内容一起交给模型
        重新提炼，新摘要 = 旧卡片 + 新发现，避免摘要逐渐失焦或重复堆叠。
        """
        cfg = cfg or self.cfg
        trimmed_msgs = [m for m in self.store.get_messages(conv_id, include_trimmed=True)
                        if m["trimmed"]]
        prev = (self.store.get_conversation(conv_id) or {}).get("summary", "")

        # 没有新裁剪内容时保持原摘要
        if not trimmed_msgs:
            return prev or ""

        transcript = "\n".join(
            f"{m['role']}：{m['content'][:300]}" for m in trimmed_msgs
            if m["content"]
        )[:7000]
        prompt = (
            "请把下面的对话历史提炼成**结构化记忆卡片**，用于跨会话长期记忆。\n\n"
            "卡片分类（每类一行，无内容则省略）：\n"
            "【事实】确定的事实性信息\n"
            "【偏好】用户的偏好、习惯、风格约定\n"
            "【任务】进行中/已完成的任务、待办事项\n"
            "【决定】已经拍板的决定与理由\n"
            "【数据】数字、版本、参数等硬数据\n\n"
            "规则：1) 只保留长期价值的信息（删除寒暄、即时问答）；"
            "2) 一条一行，语义独立；3) 如果已有卡片，把新信息**合并**进去，"
            "重复条目只保留最新表述；4) 全文不超过 300 字。\n\n"
            + (f"【已有记忆卡片】\n{prev}\n\n" if prev else "")
            + f"【新增内容】\n{transcript}"
        )

        summary = ""
        if api_client is not None:
            result = api_client.chat(
                [{"role": "user", "content": prompt}],
                model=cfg.model, max_tokens=min(900, cfg.max_tokens),
                temperature=None, timeout=min(150, cfg.request_timeout),
            )
            if result.ok and result.content.strip():
                summary = result.content.strip()
        if not summary:
            # 退化：抽取式摘要（保留原有 + 新消息要点）
            lines = []
            for m in trimmed_msgs:
                if m["role"] == "user" and m["content"]:
                    lines.append("· " + " ".join(m["content"].split())[:60])
            summary = (prev + " " if prev else "") + ("；".join(lines[:12])[:400])

        self.store.update_conversation(conv_id, summary=summary[:2000])
        return summary

    def context_report(self, conv_id: int) -> dict[str, Any]:
        """生成上下文使用情况报告（供 GUI 展示）。"""
        plan = self.build_context(conv_id)
        conv = self.store.get_conversation(conv_id) or {}
        return {
            "conversation_id": conv_id,
            "message_count": self.store.count_messages(conv_id),
            "total_tokens_stored": self.store.conversation_tokens(conv_id),
            "input_budget": plan.budget,
            "used_tokens": plan.used_tokens,
            "usage_ratio": round(plan.usage_ratio, 4),
            "trimmed_count": plan.trimmed_count,
            "has_summary": plan.has_summary,
            "memory_count": plan.memory_count,
            "keep_recent": self.cfg.keep_recent,
            "context_window": self.cfg.context_window,
            "notes": plan.notes,
        }
