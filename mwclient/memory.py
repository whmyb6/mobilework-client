"""长期记忆管理。

能力：
1. 手动添加 / 编辑 / 删除记忆；
2. 自动提取：从对话中抽取值得长期保留的事实与偏好；
3. 关键词检索：为当前问题召回相关记忆；
4. 注入上下文：把召回的记忆格式化为可注入的系统提示块。

自动提取策略：
    - 规则优先：识别「我叫/我是/我偏好/记住/以后都…」等记忆触发句式；
    - 模型增强：可用时调用模型抽取结构化记忆（JSON 数组）；
    - 去重：内容归一化后比对，避免重复入库。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from .config import ClientConfig
from .store import Store

#: 触发长期记忆提取的句式（规则回退用）
MEMORY_PATTERNS = [
    re.compile(r"我(?:叫|是|的名字是)\s*([^\s，。；,;！!？?]{1,20})"),
    re.compile(r"我(?:喜欢|偏好|习惯|常用|擅长)\s*([^。；\n]{1,40})"),
    re.compile(r"我(?:在|就职于|工作于)\s*([^。；\n]{1,40})"),
    re.compile(r"(?:请|帮我)?记住[：:，,]?\s*([^。\n]{1,80})"),
    re.compile(r"以后(?:都)?\s*([^。\n]{1,60})"),
    re.compile(r"我的\s*([^。；\n]{1,60})"),
]

#: 记忆类型
KINDS = ("fact", "preference", "profile", "task", "term")

KIND_LABELS = {
    "fact": "事实",
    "preference": "偏好",
    "profile": "档案",
    "task": "任务",
    "term": "约定",
}


def normalize(text: str) -> str:
    """归一化文本用于去重比较。"""
    return re.sub(r"[\s，。；、,;.!！？?：:]+", "", (text or "").lower())


def extract_keywords(text: str, limit: int = 12) -> str:
    """抽取关键词（中文按 2-4 字滑窗 + 英文单词）。

    轻量实现，不引入分词库。
    """
    text = text or ""
    words: list[str] = []
    words.extend(re.findall(r"[A-Za-z][A-Za-z0-9_\-]{1,20}", text))
    # 中文：取连续 CJK 串，再做 2~4 字滑窗
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        for n in (2, 3, 4):
            for i in range(0, max(0, len(seg) - n + 1)):
                words.append(seg[i:i + n])
    seen: list[str] = []
    for w in words:
        if w not in seen:
            seen.append(w)
        if len(seen) >= limit:
            break
    return ",".join(seen)


class MemoryManager:
    """长期记忆管理。"""

    def __init__(self, store: Store, cfg: ClientConfig) -> None:
        self.store = store
        self.cfg = cfg
        #: 会话轮次计数（用于控制自动提取频率）
        self._turn_counter: dict[int, int] = {}

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def add(self, content: str, *, scope: str = "global", kind: str = "fact",
            importance: int = 3, source_conv: int | None = None) -> int | None:
        """添加记忆（自动去重）。返回 id；重复则返回 None。"""
        content = (content or "").strip()
        if not content:
            return None
        if self._is_duplicate(content, scope):
            return None
        return self.store.add_memory(
            content, scope=scope, kind=kind,
            keywords=extract_keywords(content),
            importance=max(1, min(5, importance)),
            source_conv=source_conv,
        )

    def _is_duplicate(self, content: str, scope: str) -> bool:
        target = normalize(content)
        for mem in self.store.list_memories(scope=scope):
            existing = normalize(mem["content"])
            if existing == target:
                return True
            # 高度重叠也视为重复
            if len(target) > 6 and (target in existing or existing in target):
                return True
        return False

    def list(self, scope: str | None = None, *, include_inactive: bool = False,
             limit: int | None = None) -> list[dict[str, Any]]:
        return self.store.list_memories(scope=scope, include_inactive=include_inactive,
                                        limit=limit)

    def update(self, mem_id: int, **fields: Any) -> None:
        if "content" in fields and isinstance(fields["content"], str):
            fields["keywords"] = extract_keywords(fields["content"])
        self.store.update_memory(mem_id, **fields)

    def delete(self, mem_id: int) -> None:
        self.store.delete_memory(mem_id)

    def set_active(self, mem_id: int, active: bool) -> None:
        self.store.update_memory(mem_id, active=1 if active else 0)

    # ------------------------------------------------------------------
    # 检索
    # ------------------------------------------------------------------

    def search(self, query: str, *, scope: str | None = None,
               limit: int = 8) -> list[dict[str, Any]]:
        """按关键词相关度召回记忆（含遗忘曲线时效加权）。"""
        query_norm = normalize(query)
        if not query_norm:
            return self.store.list_memories(scope=scope, limit=limit)

        q_kws = set(k for k in extract_keywords(query, limit=30).split(",") if k)
        scored: list[tuple[float, dict[str, Any]]] = []
        now = time.time()
        #: 记忆时效半衰期（秒），可配置
        half_life = max(1.0, float(self.cfg.memory_half_life_days)) * 86400

        for mem in self.store.list_memories(scope=scope):
            content_norm = normalize(mem["content"])
            score = 0.0
            # 直接包含
            if query_norm and query_norm in content_norm:
                score += 5.0
            if content_norm and content_norm in query_norm:
                score += 3.0
            # 关键词重合
            mem_kws = set(k for k in (mem.get("keywords") or "").split(",") if k)
            overlap = q_kws & mem_kws
            score += len(overlap) * 0.6
            # 重要度加权
            score += (mem.get("importance") or 3) * 0.2
            # 命中次数轻微加权（常用记忆更可能相关）
            score += min(mem.get("hits") or 0, 10) * 0.05

            # -- 遗忘曲线（recency 衰减）--
            # 最近被命中的记忆权重高；越久未命中权重越低。
            # 使用 updated_at（最近强化时间）而非 created_at：
            # 触摸即强化，符合"常用知识更活跃"的心理模型。
            age_days = (now - (mem.get("updated_at") or mem.get("created_at") or now)) / 86400
            recency = 2.0 ** (-age_days / half_life)  # 半衰期可配置
            score *= (0.6 + 0.4 * recency)  # 时效系数：0.6~1.0

            # 重要性≥4 的记忆即使冷门也保底可召回
            if (mem.get("importance") or 3) >= 4 and score < 1.0:
                score = 1.0

            if score > 0:
                scored.append((score, mem))

        scored.sort(key=lambda x: x[0], reverse=True)
        result = [m for _s, m in scored[:limit]]
        if result:
            try:
                # 批量强化：一次事务完成命中计数，避免逐条写库
                self.store.touch_memories([m["id"] for m in result])
            except Exception:
                # 命中计数是优化项，失败不影响搜索主体
                pass
        return result

    def build_injection(self, query: str, limit: int = 8,
                        scope: str | None = None) -> str:
        """构造可注入系统提示的记忆块。

        增强：按 kind 分组显示（事实/偏好/档案/任务/约定），
        同组内按重要度降序，配合遗忘曲线已由 search() 完成时效加权。
        """
        mems = self.search(query, scope=scope, limit=limit)
        if not mems:
            return ""
        # kind 排序：重要类别在前
        kind_order = {"profile": 0, "preference": 1, "task": 2, "fact": 3, "term": 4}
        mems.sort(key=lambda m: (kind_order.get(m.get("kind"), 9),
                                 -(m.get("importance") or 3)))
        lines = ["【长期记忆】（按重要度与时效召回，供参考）"]
        for mem in mems:
            label = KIND_LABELS.get(mem.get("kind", "fact"), "事实")
            star = "★" * max(1, min(5, mem.get("importance") or 3))
            lines.append(f"- [{label}{star}] {mem['content']}")
        return "\n".join(lines)

    def provider(self, conv_id: int, limit: int) -> str:
        """供 ConversationManager 注入的回调：按会话最近消息检索记忆。"""
        recent = self.store.get_messages(conv_id, limit=20)
        query_parts = [m["content"] for m in recent[-4:] if m["role"] == "user"]
        query = "\n".join(query_parts) or ""
        return self.build_injection(query, limit=limit)

    # ------------------------------------------------------------------
    # 自动提取
    # ------------------------------------------------------------------

    def should_extract(self, conv_id: int) -> bool:
        """按轮次控制自动提取频率。"""
        if not self.cfg.auto_extract_memory:
            return False
        n = self._turn_counter.get(conv_id, 0) + 1
        self._turn_counter[conv_id] = n
        every = max(1, self.cfg.extract_every_turns)
        return n % every == 0

    def extract_from_conversation(self, conv_id: int, *, api_client=None) -> list[int]:
        """从会话最近消息中提取长期记忆，返回新增记忆 id 列表。"""
        messages = self.store.get_messages(conv_id)
        if not messages:
            return []
        recent = messages[-12:]
        added: list[int] = []

        # 1) 规则提取（可靠、零成本，优先）
        for msg in recent:
            if msg["role"] != "user":
                continue
            for pattern in MEMORY_PATTERNS:
                for match in pattern.finditer(msg["content"] or ""):
                    fragment = match.group(0).strip()
                    if len(fragment) < 4:
                        continue
                    kind = "preference" if any(
                        k in fragment for k in ("喜欢", "偏好", "习惯", "常用")
                    ) else "fact"
                    mid = self.add(fragment, kind=kind, importance=4,
                                   source_conv=conv_id)
                    if mid:
                        added.append(mid)

        # 2) 模型增强提取（可用时）
        if api_client is not None:
            added.extend(self._extract_with_model(conv_id, recent, api_client))

        # 3) 记忆库健康维护：顺带遗忘过时记忆（不阻塞主流程）
        if added:
            try:
                self.forget_stale(max_forget=5)
            except Exception:
                pass

        return added

    def _extract_with_model(self, conv_id: int, messages: list[dict[str, Any]],
                            api_client) -> list[int]:
        """调用模型抽取结构化记忆。"""
        transcript = "\n".join(
            f"{m['role']}：{(m['content'] or '')[:300]}" for m in messages
            if m["content"]
        )[:4000]
        prompt = (
            "从下面这段对话中提取值得长期记住的信息（用户身份、偏好、约定、"
            "重要事实或任务）。只输出 JSON 数组，每项形如 "
            '{"kind":"fact|preference|profile|task|term","content":"...","importance":1-5}。'
            "没有可提取内容时输出 []。不要输出任何解释。\n\n"
            f"对话：\n{transcript}"
        )
        result = api_client.chat(
            [{"role": "user", "content": prompt}],
            model=self.cfg.model,
            max_tokens=min(1200, self.cfg.max_tokens),
            temperature=None,
            timeout=min(120, self.cfg.request_timeout),
        )
        if not result.ok:
            return []

        text = result.content.strip()
        match = re.search(r"\[[\s\S]*\]", text)
        if not match:
            return []
        try:
            items = json.loads(match.group(0))
        except json.JSONDecodeError:
            return []
        if not isinstance(items, list):
            return []

        added: list[int] = []
        for item in items[:10]:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            kind = item.get("kind") if item.get("kind") in KINDS else "fact"
            try:
                importance = int(item.get("importance") or 3)
            except (TypeError, ValueError):
                importance = 3
            mid = self.add(content, kind=kind, importance=importance,
                           source_conv=conv_id)
            if mid:
                added.append(mid)
        return added

    # ------------------------------------------------------------------
    # 遗忘与整理（长期有效性保障）
    # ------------------------------------------------------------------

    def forget_stale(self, *, max_forget: int = 20) -> int:
        """遗忘清理：把「低重要度 + 长期未命中 + 32 天未强化」的记忆降权。

        模拟真实遗忘（艾宾浩斯曲线）：从不使用的旧记忆会逐步淡出，
        防止记忆库无限膨胀稀释重要记忆。被降权（active=0）的记录
        不再注入上下文，但保留在库中可人工恢复。
        """
        now = time.time()
        stale = self.store.list_memories(include_inactive=True)
        imp_th = max(1, int(getattr(self.cfg, "forget_importance_threshold", 2)))
        after_days = max(1.0, float(getattr(self.cfg, "forget_after_days", 32.0)))
        candidates = []
        for mem in stale:
            if not mem.get("active"):
                continue
            importance = mem.get("importance") or 3
            hits = mem.get("hits") or 0
            updated = mem.get("updated_at") or mem.get("created_at") or 0
            age_days = (now - updated) / 86400
            # 低重要度 + 从未/极少命中 + 超过阈值天数未强化 → 遗忘候选
            if importance <= imp_th and hits <= 3 and age_days > after_days:
                candidates.append(mem)
        candidates.sort(key=lambda m: (m.get("updated_at") or 0))
        forgot = 0
        for mem in candidates[:max_forget]:
            self.set_active(mem["id"], False)
            forgot += 1
        return forgot

    # ------------------------------------------------------------------
    # 统计
    # ------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        all_mems = self.store.list_memories(include_inactive=True)
        by_kind: dict[str, int] = {}
        for mem in all_mems:
            if not mem.get("active"):
                continue
            by_kind[mem.get("kind", "fact")] = by_kind.get(mem.get("kind", "fact"), 0) + 1
        return {
            "total": len([m for m in all_mems if m.get("active")]),
            "inactive": len([m for m in all_mems if not m.get("active")]),
            "by_kind": by_kind,
            "total_hits": sum((m.get("hits") or 0) for m in all_mems),
        }
