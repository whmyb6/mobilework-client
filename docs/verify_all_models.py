"""验证：客户端可正常选用全部模型。

只读测试，使用临时数据库，不影响运行中的客户端。
"""

import sys

sys.path.insert(0, r"D:\MobileWork\2026-11-26-17-19-41\mobilework-client")
from mwclient.assistant import Assistant
from mwclient.store import Store

TMP_DB = r"D:\MobileWork\2026-11-26-17-19-41\mobilework-client\data\_verify_models.db"

st = Store(TMP_DB)
a = Assistant(store=st)

print("=" * 68)
print("验证：客户端选用全部模型")
print("=" * 68)

if not a.ensure_service():
    print("服务端未连接，退出")
    raise SystemExit(1)

models = a.client.list_models()
full_ids = [m["id"] for m in models if "/" in m["id"]]
bare_ids = [m["id"] for m in models if "/" not in m["id"]]
print(f"\n服务端返回 {len(models)} 个 ID（完整 {len(full_ids)}，裸名 {len(bare_ids)}）")

print("\n[1] 客户端指定各模型进行对话")
ok_count = 0
for mid in full_ids + bare_ids:
    conv = a.conversations.new_conversation(f"模型测试-{mid}")
    a.cfg.model = mid
    try:
        r, _ = a.send(conv, "回复：模型可用")
        if r.ok:
            ok_count += 1
            print(f"     [OK]  {mid:48s} {r.content.strip()[:22]!r}")
        else:
            print(f"     [ERR] {mid:48s} {r.error[:70]}")
    except Exception as exc:  # noqa: BLE001
        print(f"     [EXC] {mid:48s} {type(exc).__name__}: {exc}")
    a.conversations.delete(conv)

print(f"\n     成功 {ok_count}/{len(full_ids) + len(bare_ids)}")

print("\n[2] 各模型 + 流式")
for mid in full_ids[:3]:
    conv = a.conversations.new_conversation(f"流式-{mid}")
    a.cfg.model = mid
    chunks = []
    r, _ = a.send(conv, "数到3", stream=True, on_delta=lambda t: chunks.append(t))
    status = "OK" if r.ok else "ERR"
    print(f"     [{status}] {mid:44s} {r.delta_count} 帧 {r.content.strip()[:16]!r}")
    a.conversations.delete(conv)

print("\n[3] 各模型 + 多轮上下文")
mid = full_ids[0]
conv = a.conversations.new_conversation("多轮")
a.cfg.model = mid
r1, _ = a.send(conv, "记住数字 7788。")
r2, _ = a.send(conv, "我刚才让你记的数字是多少？只回答数字。")
print(f"     模型={mid}")
print(f"     第一轮: {'OK' if r1.ok else 'ERR'}")
print(f"     第二轮: {'OK' if r2.ok else 'ERR'}  回答={r2.content.strip()[:30]!r}")
print(f"     上下文生效: {'7788' in r2.content}")

print("\n[4] 各模型 + 长期记忆注入")
a.memory.add("用户的专属暗号是【紫罗兰】", kind="preference", importance=5)
for mid in full_ids[:3]:
    conv = a.conversations.new_conversation(f"记忆-{mid}")
    a.cfg.model = mid
    r, plan = a.send(conv, "我的专属暗号是什么？只回答暗号。")
    hit = "紫罗兰" in (r.content or "")
    print(f"     [{'OK' if r.ok else 'ERR'}] {mid:44s} "
          f"注入{plan.memory_count}条 命中暗号={hit}")
    a.conversations.delete(conv)

a.cfg.model = "auto"
a.shutdown()
print("\n" + "=" * 68)
print("验证完成")
print("=" * 68)
