"""验证客户端定时任务的「修改」功能。

覆盖：改名、改提示词、切换触发方式、改触发参数、切换会话模式、下次运行时间重算。
"""

import sys
import time

sys.path.insert(0, r"D:\MobileWork\2026-11-26-17-19-41\mobilework-client")
from mwclient.assistant import Assistant
from mwclient.scheduler import describe_trigger
from mwclient.store import Store

DB = r"D:\MobileWork\2026-11-26-17-19-41\mobilework-client\data\client.db"
st = Store(DB)
a = Assistant(store=st)

print("=" * 62)
print("验证：定时任务修改功能")
print("=" * 62)

# 1. 建一个初始任务
sid = a.scheduler.create("原任务名", "原始提示词", "interval",
                         {"every": 30, "unit": "minute"}, conv_mode="new")
s = st.get_schedule(sid)
print(f"\n[创建] #{sid} 名称={s['name']!r} 提示词={s['prompt']!r}")
print(f"       触发={describe_trigger(s['trigger_kind'], s['trigger_expr'])} "
      f"会话模式={s['conv_mode']} 下次={time.strftime('%H:%M:%S', time.localtime(s['next_run']))}")

# 2. 修改名称与提示词
a.scheduler.update(sid, name="已改名任务", prompt="修改后的提示词")
s = st.get_schedule(sid)
print(f"\n[改名称+提示词] 名称={s['name']!r} 提示词={s['prompt']!r}")
assert s["name"] == "已改名任务" and s["prompt"] == "修改后的提示词"
print("       ✓ 通过")

# 3. 切换触发方式 interval -> daily，下次运行时间应重算
old_next = s["next_run"]
a.scheduler.update(sid, trigger_kind="daily", trigger_expr={"time": "07:30"})
s = st.get_schedule(sid)
print(f"\n[改触发方式] {describe_trigger(s['trigger_kind'], s['trigger_expr'])}")
print(f"       下次运行 {time.strftime('%m-%d %H:%M:%S', time.localtime(s['next_run']))}"
      f"（原 {time.strftime('%m-%d %H:%M:%S', time.localtime(old_next))}）")
assert s["trigger_kind"] == "daily"
assert s["next_run"] != old_next, "下次运行时间应被重算"
print("       ✓ 下次运行时间已重算")

# 4. 改 daily 参数
a.scheduler.update(sid, trigger_expr={"time": "06:00"})
s = st.get_schedule(sid)
print(f"\n[改触发参数] {describe_trigger(s['trigger_kind'], s['trigger_expr'])}")
assert s["trigger_expr"]["time"] == "06:00"
print("       ✓ 通过")

# 5. 切换为 weekly 并改星期
a.scheduler.update(sid, trigger_kind="weekly",
                   trigger_expr={"time": "08:15", "weekdays": [0, 2, 4]})
s = st.get_schedule(sid)
print(f"\n[改weekly] {describe_trigger(s['trigger_kind'], s['trigger_expr'])}")
assert s["trigger_expr"]["weekdays"] == [0, 2, 4]
print("       ✓ 通过")

# 6. 切换会话模式 new -> reuse
conv = a.conversations.new_conversation("任务专用会话")
a.scheduler.update(sid, conv_mode="reuse", conv_id=conv)
s = st.get_schedule(sid)
print(f"\n[改会话模式] conv_mode={s['conv_mode']} conv_id={s['conv_id']}")
assert s["conv_mode"] == "reuse" and s["conv_id"] == conv
print("       ✓ 通过")

# 7. 修改后立即执行，确认新配置生效
ok, out = a.run_schedule_once(sid)
print(f"\n[修改后立即执行] ok={ok} 输出={out[:50]!r}")
assert ok, f"执行失败：{out}"
print("       ✓ 新配置生效")

# 8. 验证每日触发时间点计算正确
from mwclient.scheduler import next_run_time
n = next_run_time("daily", {"time": "06:00"})
import datetime
dt = datetime.datetime.fromtimestamp(n)
print(f"\n[时间计算] daily 06:00 -> {dt.strftime('%Y-%m-%d %H:%M')}")
assert dt.hour == 6 and dt.minute == 0
print("       ✓ 通过")

# 清理
a.scheduler.delete(sid)
a.conversations.delete(conv)
print(f"\n[清理] 已删除测试任务 #{sid} 与会话 #{conv}")

print("\n" + "=" * 62)
print("定时任务修改功能：全部通过")
print("=" * 62)
a.shutdown()
