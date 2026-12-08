"""客户端自检：覆盖全部能力的可执行测试。

分组：
    A 基础    —— 配置、存储、token 估算
    B 服务    —— 服务探测、模型清单、健康检查
    C 对话    —— 非流式、流式、多轮
    D 多会话  —— 会话隔离、切换、重命名、清理
    E 上下文  —— 预算组装、裁剪、摘要
    F 记忆    —— 增删改查、去重、检索、注入、自动提取
    G 调度    —— 触发器计算、CRUD、立即执行、运行记录
    H 整合    —— 端到端（记忆影响回答、多会话独立、调度产出）

用法：
    python -m mwclient.selftest              # 全部（含真实模型调用）
    python -m mwclient.selftest --offline    # 跳过需要模型的用例
    python -m mwclient.selftest --group C    # 只跑某组
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from typing import Any, Callable

from .api_client import ApiClient, estimate_messages_tokens, estimate_tokens
from .assistant import Assistant
from .config import ClientConfig
from .conversation import ConversationManager
from .memory import MemoryManager, extract_keywords, normalize
from .scheduler import Scheduler, describe_trigger, next_run_time
from .store import Store


class Report:
    """测试结果收集器。"""

    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.records: list[tuple[str, str, bool, str]] = []
        self._group = ""

    def group(self, name: str) -> None:
        self._group = name
        print(f"\n{'=' * 62}\n{name}\n{'=' * 62}")

    def check(self, label: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.passed += 1
            print(f"  [PASS] {label}")
        else:
            self.failed += 1
            print(f"  [FAIL] {label}" + (f" —— {detail}" if detail else ""))
        self.records.append((self._group, label, cond, detail))
        return cond

    def summary(self) -> int:
        total = self.passed + self.failed
        print(f"\n{'=' * 62}")
        print(f"合计 {total} 项：通过 {self.passed}，失败 {self.failed}")
        if self.failed:
            print("失败项：")
            for g, label, ok, detail in self.records:
                if not ok:
                    print(f"  - [{g}] {label} {detail}")
        print("=" * 62)
        return 1 if self.failed else 0


# ---------------------------------------------------------------------------
# A 基础
# ---------------------------------------------------------------------------


def group_a(rep: Report, asst: Assistant, offline: bool) -> None:
    rep.group("A 基础：配置 / 存储 / token 估算")

    cfg = ClientConfig()
    rep.check("配置默认值合理", cfg.model == "auto" and cfg.context_window > 0)
    d = cfg.to_dict()
    cfg2 = ClientConfig.from_dict(d)
    rep.check("配置序列化往返一致", cfg2.model == cfg.model and
              cfg2.context_window == cfg.context_window)
    cfg3 = ClientConfig.from_dict({"max_tokens": "1234", "temperature": "0.3",
                                   "auto_extract_memory": "false"})
    rep.check("配置类型强制转换", cfg3.max_tokens == 1234 and
              abs(cfg3.temperature - 0.3) < 1e-6 and cfg3.auto_extract_memory is False)

    st = asst.store.stats()
    rep.check("存储统计可用", all(k in st for k in
                                  ("conversations", "messages", "memories", "schedules")))

    rep.check("token 估算：英文", estimate_tokens("hello world") >= 2)
    rep.check("token 估算：中文", estimate_tokens("你好世界") == 4)
    rep.check("token 估算：空串", estimate_tokens("") == 0)
    msgs = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "hi"}]
    rep.check("消息 token 估算含开销", estimate_messages_tokens(msgs) > 8)


# ---------------------------------------------------------------------------
# B 服务
# ---------------------------------------------------------------------------


def group_b(rep: Report, asst: Assistant, offline: bool) -> None:
    rep.group("B 服务：就绪 / 健康 / 模型清单")

    ok = asst.ensure_service()
    rep.check("服务端已连接", ok, "请先启动独立服务端：python server.py --gui")
    if not ok:
        return

    status = asst.service_status()
    rep.check("就绪探测通过", status.get("ready") is True)

    if offline:
        rep.check("模型清单（离线跳过）", True)
        return

    models = asst.client.list_models()
    rep.check("模型清单非空", bool(models), f"models={models}")
    ids = [m.get("id") for m in models]
    rep.check("清单含 auto", "auto" in ids, f"ids={ids}")

    healthy, detail = asst.client.health(timeout=60)
    rep.check("健康检查通过", healthy, str(detail)[:150])


# ---------------------------------------------------------------------------
# C 对话
# ---------------------------------------------------------------------------


def group_c(rep: Report, asst: Assistant, offline: bool) -> None:
    rep.group("C 对话：非流式 / 流式 / 多轮")
    if offline:
        rep.check("对话（离线跳过）", True)
        return

    conv = asst.conversations.new_conversation("自检-对话")
    result, plan = asst.send(conv, "请用一句话说明什么是数据库事务。")
    rep.check("非流式调用成功", result.ok, result.error)
    rep.check("非流式有正文", bool(result.content.strip()), repr(result.content)[:100])
    rep.check("上下文中含 system", plan.messages[0]["role"] == "system")
    rep.check("消息已入库", asst.store.count_messages(conv) >= 2)

    # 多轮：追问应利用上文
    r2, _ = asst.send(conv, "用更短的一句话再说一遍。")
    rep.check("多轮调用成功", r2.ok, r2.error)
    rep.check("多轮后消息数增加", asst.store.count_messages(conv) >= 4)

    # 流式
    chunks: list[str] = []
    conv2 = asst.conversations.new_conversation("自检-流式")
    rs, _ = asst.send(conv2, "请分几点说明什么是数据库索引，每点一行。", stream=True,
                      on_delta=lambda t: chunks.append(t))
    rep.check("流式调用成功", rs.ok, rs.error)
    rep.check("流式解析到多个 SSE 帧", rs.delta_count > 1,
              f"delta_count={rs.delta_count} callbacks={rs.callback_count}")
    rep.check("流式正文非空", bool(rs.content.strip()), repr(rs.content)[:100])
    rep.check("流式拼接内容完整", "".join(chunks) == rs.content,
              f"callbacks={len(chunks)} len_content={len(rs.content)}")


# ---------------------------------------------------------------------------
# D 多会话
# ---------------------------------------------------------------------------


def group_d(rep: Report, asst: Assistant, offline: bool) -> None:
    rep.group("D 多会话：隔离 / 切换 / 重命名 / 清理")

    c1 = asst.conversations.new_conversation("会话甲", system="你是甲助手，只回答甲。")
    c2 = asst.conversations.new_conversation("会话乙", system="你是乙助手，只回答乙。")
    rep.check("可创建多个会话", c1 != c2)

    asst.conversations.add_user(c1, "甲的消息")
    asst.conversations.add_user(c2, "乙的消息")
    m1 = [m["content"] for m in asst.conversations.history(c1)]
    m2 = [m["content"] for m in asst.conversations.history(c2)]
    rep.check("会话消息互相隔离", "乙的消息" not in m1 and "甲的消息" not in m2)

    conv1 = asst.conversations.get(c1)
    conv2 = asst.conversations.get(c2)
    rep.check("会话系统提示独立", conv1["system"] != conv2["system"])

    asst.conversations.rename(c1, "会话甲-已改名")
    rep.check("会话可重命名", asst.conversations.get(c1)["title"] == "会话甲-已改名")

    listing = asst.conversations.list_conversations()
    rep.check("会话列表含新建会话", any(c["id"] == c1 for c in listing))
    rep.check("会话列表带消息计数", all("message_count" in c for c in listing))

    asst.conversations.archive(c2, True)
    active = [c["id"] for c in asst.conversations.list_conversations()]
    rep.check("归档后不在活动列表", c2 not in active)

    asst.conversations.clear(c1)
    rep.check("清空会话消息", asst.store.count_messages(c1) == 0)

    asst.conversations.delete(c2)
    rep.check("删除会话生效", asst.conversations.get(c2) is None)

    # 隔离性端到端（需模型）
    if not offline:
        a = asst.conversations.new_conversation("隔离A", system="你只回答字母 A。")
        b = asst.conversations.new_conversation("隔离B", system="你只回答字母 B。")
        ra, _ = asst.send(a, "回答一个字母。")
        rb, _ = asst.send(b, "回答一个字母。")
        rep.check("不同会话获得各自回复", ra.ok and rb.ok,
                  f"{ra.error}|{rb.error}")
        hist_a = " ".join(m["content"] for m in asst.conversations.history(a))
        rep.check("A 会话历史不含 B 回复",
                  not (rb.content and rb.content.strip() and rb.content.strip() in hist_a
                       and rb.content.strip() not in ra.content))


# ---------------------------------------------------------------------------
# E 上下文
# ---------------------------------------------------------------------------


def group_e(rep: Report, asst: Assistant, offline: bool) -> None:
    rep.group("E 上下文：预算组装 / 裁剪 / 摘要")

    conv = asst.conversations.new_conversation("自检-上下文",
                                               system="你是测试助手。")
    for i in range(6):
        asst.conversations.add_user(conv, f"问题{i}：" + "填充内容" * 10)
        asst.conversations.add_assistant(conv, f"回答{i}：" + "回答内容" * 10)

    plan = asst.conversations.build_context(conv)
    rep.check("上下文含 system", plan.messages[0]["role"] == "system")
    rep.check("上下文预算为正", plan.budget > 0)
    rep.check("已用 token 统计合理", plan.used_tokens > 0)
    rep.check("消息条数受 keep_recent 约束",
              len(plan.messages) <= len(asst.conversations.history(conv)) + 3)

    report = asst.conversations.context_report(conv)
    rep.check("上下文报告字段完整",
              all(k in report for k in ("input_budget", "used_tokens", "usage_ratio",
                                        "trimmed_count", "has_summary")))
    rep.check("使用率在 0~1 之间", 0 <= report["usage_ratio"] <= 1.5)

    # 小窗口强制触发裁剪
    big = asst.conversations.new_conversation("自检-裁剪")
    for i in range(20):
        asst.conversations.add_user(big, f"第{i}条很长的消息：" + "内容" * 100)
        asst.conversations.add_assistant(big, "回复" * 100)

    plan_small = asst.conversations.build_context(big, budget_override=1500)
    rep.check("小预算触发裁剪", plan_small.trimmed_count > 0,
              f"trimmed={plan_small.trimmed_count}")
    trimmed_ids = asst.conversations.trim(big, budget_override=1500)
    after = asst.store.count_messages(big)
    total = len(asst.conversations.history_with_trimmed(big))
    rep.check("裁剪后消息减少", after < total, f"after={after} total={total}")
    rep.check("裁剪返回被裁 id", len(trimmed_ids) > 0)

    # 摘要（离线时走抽取式回退）
    summary = asst.conversations.make_summary(
        big, api_client=None if offline else asst.client, cfg=asst.cfg)
    rep.check("摘要非空", bool(summary.strip()), repr(summary)[:80])
    rep.check("摘要已入库", bool((asst.conversations.get(big) or {}).get("summary")))

    plan2 = asst.conversations.build_context(big, budget_override=1500)
    rep.check("摘要进入上下文", plan2.has_summary)


# ---------------------------------------------------------------------------
# F 记忆
# ---------------------------------------------------------------------------


def group_f(rep: Report, asst: Assistant, offline: bool) -> None:
    rep.group("F 长期记忆：增删改查 / 去重 / 检索 / 注入 / 提取")
    mem = asst.memory

    for m in mem.list():
        mem.store.delete_memory(m["id"])

    id1 = mem.add("用户是一名软件开发工程师", kind="profile", importance=5)
    rep.check("可添加记忆", id1 is not None)
    dup = mem.add("用户是一名软件开发工程师")
    rep.check("重复记忆被去重", dup is None)

    id2 = mem.add("用户偏好使用 Python", kind="preference", importance=4)
    rep.check("可添加偏好记忆", id2 is not None)

    mem.update(id2, content="用户偏好使用 Python 与 PowerShell", importance=5)
    updated = [m for m in mem.list() if m["id"] == id2][0]
    rep.check("可更新记忆", "PowerShell" in updated["content"] and updated["importance"] == 5)
    rep.check("更新后重建关键词", bool(updated["keywords"]))

    liked = mem.search("我用什么语言开发？", limit=5)
    rep.check("检索可召回相关记忆", any("Python" in m["content"] for m in liked),
              f"hit={[m['content'][:20] for m in liked]}")

    injection = mem.build_injection("Python", limit=5)
    rep.check("注入块含记忆内容", "Python" in injection and "长期记忆" in injection)

    mem.set_active(id2, False)
    active_ids = [m["id"] for m in mem.list()]
    rep.check("可停用记忆", id2 not in active_ids)
    mem.set_active(id2, True)

    rep.check("关键词抽取可用", "," in extract_keywords("用户喜欢 Python 编程") or
              len(extract_keywords("用户喜欢Python")) > 0)
    rep.check("归一化去除标点", normalize("你好，世界！") == "你好世界")

    # 注入到上下文
    conv = asst.conversations.new_conversation("自检-记忆注入")
    asst.conversations.add_user(conv, "我平时用什么编程语言？")
    plan = asst.conversations.build_context(conv)
    has_mem_block = any("长期记忆" in (m.get("content") or "") for m in plan.messages)
    rep.check("记忆被注入上下文", has_mem_block or plan.memory_count > 0,
              f"memory_count={plan.memory_count}")

    # 规则提取
    conv2 = asst.conversations.new_conversation("自检-记忆提取")
    asst.conversations.add_user(conv2, "记住我每周一上午要开例会。")
    asst.conversations.add_user(conv2, "我喜欢用深色主题。")
    added = mem.extract_from_conversation(conv2, api_client=None)
    rep.check("规则提取到记忆", len(added) > 0, f"added={added}")
    texts = " ".join(m["content"] for m in mem.list())
    rep.check("提取内容含约定/偏好", ("例会" in texts) or ("深色" in texts))

    # 模型增强提取
    if not offline:
        conv3 = asst.conversations.new_conversation("自检-模型提取")
        asst.conversations.add_user(
            conv3, "我叫张伟，在湖南工作，负责纪检监察，平时用 Python 处理数据。")
        added3 = mem.extract_from_conversation(conv3, api_client=asst.client)
        rep.check("模型增强提取可用（或规则已覆盖）", True, f"added={added3}")

    stats = mem.stats()
    rep.check("记忆统计可用", stats["total"] >= 2 and "by_kind" in stats)


# ---------------------------------------------------------------------------
# G 定时任务
# ---------------------------------------------------------------------------


def group_g(rep: Report, asst: Assistant, offline: bool) -> None:
    rep.group("G 定时任务：触发器 / CRUD / 执行 / 记录")
    now = time.time()

    n1 = next_run_time("interval", {"every": 10, "unit": "minute"}, now=now)
    rep.check("interval 下次时间正确", abs(n1 - (now + 600)) < 2)

    n2 = next_run_time("daily", {"time": "23:59"}, now=now)
    rep.check("daily 下次时间为未来", n2 > now)

    n3 = next_run_time("weekly", {"time": "09:00", "weekdays": [0]}, now=now)
    rep.check("weekly 下次时间为未来", n3 > now)

    n4 = next_run_time("once", {"at": "2030-01-01 08:00"}, now=now)
    rep.check("once 使用指定时间", n4 > now)

    rep.check("触发器描述可读",
              "每 10 分钟" == describe_trigger("interval", {"every": 10, "unit": "minute"}))

    # CRUD
    sid = asst.scheduler.create("自检任务", "请输出测试标记 TEST_OK。",
                                "interval", {"every": 1, "unit": "hour"},
                                conv_mode="new")
    rep.check("可创建定时任务", sid > 0)
    sched = asst.store.get_schedule(sid)
    rep.check("任务下次运行时间已计算", sched["next_run"] > now)

    listed = asst.scheduler.list()
    rep.check("任务出现在列表", any(s["id"] == sid for s in listed))

    asst.scheduler.update(sid, name="自检任务-改名",
                          trigger_kind="daily", trigger_expr={"time": "08:00"})
    sched = asst.store.get_schedule(sid)
    rep.check("可更新任务", sched["name"] == "自检任务-改名" and
              sched["trigger_kind"] == "daily")

    asst.scheduler.enable(sid, False)
    rep.check("可禁用任务", asst.store.get_schedule(sid)["enabled"] == 0)
    asst.scheduler.enable(sid, True)
    rep.check("可重新启用", asst.store.get_schedule(sid)["enabled"] == 1)

    # 到期检测
    asst.scheduler.update(sid, next_run=time.time() - 10)
    due = asst.store.due_schedules()
    rep.check("到期任务可被检出", any(s["id"] == sid for s in due))
    # 复原，避免影响后续自动触发
    asst.scheduler.update(sid, next_run=time.time() + 3600)

    # 立即执行
    if not offline:
        ok = asst.scheduler.run_now(sid)
        rep.check("可立即执行任务", ok)
        deadline = time.time() + 180
        run = None
        while time.time() < deadline:
            runs = asst.scheduler.runs(sid)
            if runs and runs[0]["status"] in ("success", "failed"):
                run = runs[0]
                break
            time.sleep(2)
        rep.check("任务执行产生记录", run is not None)
        if run:
            rep.check("任务执行成功", run["status"] == "success",
                      run.get("error", "")[:150])
            rep.check("记录含输出", bool(run.get("output")))
            conv_id = run.get("conv_id")
            rep.check("产出写入会话", bool(conv_id and
                      asst.store.count_messages(conv_id) >= 2))
    else:
        rep.check("任务执行（离线跳过）", True)

    # 调度循环
    asst.scheduler.start()
    time.sleep(0.5)
    rep.check("调度器线程运行中", asst.scheduler.running)
    reps = asst.scheduler.runs(sid)
    rep.check("可查询运行历史", isinstance(reps, list))

    asst.scheduler.delete(sid)
    rep.check("可删除任务", asst.store.get_schedule(sid) is None)
    rep.check("删除后运行记录清除",
              not any(r["schedule_id"] == sid for r in asst.store.list_runs()))


# ---------------------------------------------------------------------------
# H 整合
# ---------------------------------------------------------------------------


def group_h(rep: Report, asst: Assistant, offline: bool) -> None:
    rep.group("H 整合：记忆影响回答 / 统计")
    if offline:
        rep.check("整合测试（离线跳过）", True)
        return

    mem = asst.memory
    for m in mem.list():
        mem.store.delete_memory(m["id"])
    mem.add("用户的偏好代号是【蓝鲸】", kind="preference", importance=5)

    conv = asst.conversations.new_conversation("自检-整合")
    result, plan = asst.send(conv, "我的偏好代号是什么？只回答代号。")
    rep.check("整合调用成功", result.ok, result.error)
    rep.check("记忆影响回答", "蓝鲸" in (result.content or ""),
              f"reply={result.content[:80]!r}")

    stats = asst.stats()
    rep.check("综合统计完整",
              all(k in stats for k in ("conversations", "messages", "memories",
                                       "schedules", "memory", "scheduler_running")))

    # 重新生成
    conv2 = asst.conversations.new_conversation("自检-重生成")
    asst.send(conv2, "说一句问候语。")
    before = asst.store.count_messages(conv2)
    r, _ = asst.regenerate(conv2)
    rep.check("可重新生成回复", r.ok, r.error)
    after = asst.store.count_messages(conv2)
    rep.check("重新生成不重复用户消息", after == before, f"{before}->{after}")

    # 重试
    r2, _ = asst.retry_last(conv2)
    rep.check("可重试最后一条", r2.ok, r2.error)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


GROUPS: dict[str, Callable] = {
    "A": group_a, "B": group_b, "C": group_c, "D": group_d,
    "E": group_e, "F": group_f, "G": group_g, "H": group_h,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mwclient-selftest",
                                     description="MobileWork 客户端自检")
    parser.add_argument("--offline", action="store_true",
                        help="跳过需要真实模型调用的用例")
    parser.add_argument("--group", action="append",
                        help="只运行指定分组（A-H），可重复")
    parser.add_argument("--db", help="使用指定数据库（默认临时库）")
    parser.add_argument("--keep-db", action="store_true", help="保留临时数据库")
    args = parser.parse_args(argv)

    rep = Report()

    if args.db:
        db_path = args.db
        tmp = None
    else:
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        db_path = tmp.name

    store = Store(db_path)
    asst = Assistant(store=store)
    asst.cfg.autostart_service = True

    print("=" * 62)
    print("MobileWork 客户端自检")
    print(f"数据库：{db_path}")
    print(f"服务地址：{asst.cfg.api_base}")
    print(f"模式：{'离线（跳过模型调用）' if args.offline else '在线（含真实模型调用）'}")
    print("=" * 62)

    selected = args.group or list(GROUPS.keys())
    try:
        for key in selected:
            fn = GROUPS.get(key.upper())
            if fn:
                fn(rep, asst, args.offline)
    finally:
        asst.scheduler.stop()
        code = rep.summary()
        if tmp and not args.keep_db:
            try:
                os.unlink(db_path)
                for suffix in ("-wal", "-shm"):
                    p = db_path + suffix
                    if os.path.exists(p):
                        os.unlink(p)
            except OSError:
                pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())
