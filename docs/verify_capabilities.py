"""客户端能力端到端验证脚本（不依赖 GUI，直接驱动核心层）。

验证四大能力在实际使用中的表现，并把每一步写入日志文件作为证据。

用法:
    python verify_capabilities.py
"""

import io
import json
import sys
import time

sys.path.insert(0, r"D:\MobileWork\2026-11-26-17-19-41\mobilework-client")

from mwclient.assistant import Assistant
from mwclient.store import Store

DB = r"D:\MobileWork\2026-11-26-17-19-41\mobilework-client\verify.db"
LOG = r"D:\MobileWork\2026-11-26-17-19-41\mobilework-client\_verify_capabilities.log"

lines = []


def log(text):
    print(text)
    lines.append(text)


def main():
    st = Store(DB)
    logs = []
    asst = Assistant(store=st, on_log=lambda lv, tx: logs.append(f"[{lv}] {tx}"))

    log("=" * 66)
    log("MobileWork 客户端能力端到端验证")
    log("=" * 66)

    # --- 1. 服务 ---
    log("\n【1】服务连接")
    ok = asst.ensure_service()
    log(f"  服务就绪: {ok}")
    if not ok:
        return 1
    status = asst.service_status()
    ep = (status.get("upstream") or {}).get("endpoint") or {}
    log(f"  服务地址: {status['api_base']}")
    log(f"  上游端口: {ep.get('port')}  路由模型: "
        f"{(status.get('upstream') or {}).get('probeRoutedModel')}")

    # --- 2. 多会话对话 ---
    log("\n【2】多会话对话（隔离性）")
    c_a = asst.conversations.new_conversation("验证-会话A", system="你只回答字母 A。")
    c_b = asst.conversations.new_conversation("验证-会话B", system="你只回答字母 B。")
    ra, _ = asst.send(c_a, "回答一个字母。")
    rb, _ = asst.send(c_b, "回答一个字母。")
    log(f"  会话A 回复: {ra.content.strip()[:30]!r}")
    log(f"  会话B 回复: {rb.content.strip()[:30]!r}")
    log(f"  消息隔离: A={st.count_messages(c_a)} 条, B={st.count_messages(c_b)} 条")

    # --- 3. 上下文管理 ---
    log("\n【3】上下文管理（预算/裁剪/摘要）")
    big = asst.conversations.new_conversation("验证-长上下文")
    for i in range(24):
        asst.conversations.add_user(big, f"第{i}轮：" + "内容填充" * 40)
        asst.conversations.add_assistant(big, "回答：" + "回复填充" * 40)
    rep = asst.conversations.context_report(big)
    log(f"  存储消息={rep['message_count']}  已存 token={rep['total_tokens_stored']}")
    log(f"  输入预算={rep['input_budget']}  本次用={rep['used_tokens']}  "
        f"占用率={rep['usage_ratio'] * 100:.1f}%")
    log(f"  将裁剪={rep['trimmed_count']} 条")
    trimmed = asst.conversations.trim(big)
    log(f"  执行裁剪: {len(trimmed)} 条")
    summary = asst.conversations.make_summary(big, api_client=asst.client, cfg=asst.cfg)
    log(f"  生成摘要: {len(summary)} 字 -> {summary[:80]!r}")
    rep2 = asst.conversations.context_report(big)
    log(f"  裁剪后 消息={rep2['message_count']}  摘要={'有' if rep2['has_summary'] else '无'}")

    # --- 4. 长期记忆 ---
    log("\n【4】长期记忆（写入/检索/注入影响回答）")
    for m in asst.memory.list():
        asst.memory.delete(m["id"])
    mid = asst.memory.add("用户的专属代号是【猎鹰】", kind="preference", importance=5)
    log(f"  写入记忆 #{mid}")
    log(f"  去重验证（重复写入）: {asst.memory.add('用户的专属代号是【猎鹰】')}")
    hits = asst.memory.search("我的代号是什么")
    log(f"  检索召回: {[m['content'][:24] for m in hits]}")
    conv_m = asst.conversations.new_conversation("验证-记忆注入")
    rm, plan = asst.send(conv_m, "我的专属代号是什么？只回答代号两个字。")
    log(f"  注入记忆数={plan.memory_count}  模型回答: {rm.content.strip()[:30]!r}")
    log(f"  记忆影响了回答: {'猎鹰' in rm.content}")

    # --- 5. 定时任务 ---
    log("\n【5】定时任务（创建/立即执行/记录/自动调度）")
    sid = asst.scheduler.create("验证-定时任务", "请输出一句话：定时任务执行成功。",
                                "interval", {"every": 2, "unit": "minute"},
                                conv_mode="new")
    s = st.get_schedule(sid)
    log(f"  创建任务 #{sid}，下次运行: "
        f"{time.strftime('%H:%M:%S', time.localtime(s['next_run']))}")
    ok2, out = asst.run_schedule_once(sid)
    log(f"  立即执行: ok={ok2} 输出={out[:60]!r}")
    runs = asst.scheduler.runs(sid, limit=3)
    if runs:
        r = runs[0]
        log(f"  运行记录 #{r['id']} 状态={r['status']} 产出会话=#{r['conv_id']} "
            f"耗时={(r['ended_at'] or 0) - r['started_at']:.1f}s")
        log(f"  产出已写入会话: {st.count_messages(r['conv_id'])} 条消息")

    # 自动调度验证：把下次运行设为已到期，等调度器触发
    asst.scheduler.start()
    asst.scheduler.update(sid, next_run=time.time() - 1)
    log("  已触发调度器（等待自动执行）…")
    t0 = time.time()
    auto_ok = False
    while time.time() - t0 < 90:
        rs = asst.scheduler.runs(sid, limit=5)
        if len([r for r in rs if r["status"] == "success"]) >= 2:
            auto_ok = True
            break
        time.sleep(2)
    log(f"  自动调度触发: {auto_ok}（成功记录数 "
        f"{len([r for r in asst.scheduler.runs(sid) if r['status'] == 'success'])}）")

    # --- 6. 综合统计 ---
    log("\n【6】综合统计")
    stats = asst.stats()
    log(f"  {json.dumps(stats, ensure_ascii=False)}")

    log("\n【客户端日志摘录】")
    for line in logs[-10:]:
        log("  " + line)

    log("\n" + "=" * 66)
    log("验证完成")
    log("=" * 66)

    asst.scheduler.stop()
    with open(LOG, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
