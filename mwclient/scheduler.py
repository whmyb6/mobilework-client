"""定时任务调度器。

支持三种触发器（与 MobileWork 自动化任务风格一致）：
    interval : {"every": N, "unit": "minute|hour|day"}
    daily    : {"time": "HH:MM"}
    weekly   : {"time": "HH:MM", "weekdays": [0-6]}   # 0=周一
    once     : {"at": "YYYY-MM-DD HH:MM"}

执行语义：
    conv_mode = "reuse"  复用指定会话（默认，形成连续上下文）
              = "new"    每次执行新建会话，避免污染历史
调度器为守护线程，按 tick 间隔轮询到期任务；任务执行在独立线程中串行排队，
避免阻塞调度循环。
"""

from __future__ import annotations

import calendar
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable

from .config import ClientConfig
from .store import Store

UNIT_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}

#: once 任务执行后 next_run 的"远未来"值（year 9999），
#: 用于保持 enabled=1 的同时避免被无限重复触发。
FAR_FUTURE_TS = 253402300800.0  # 9999-12-31 23:59:59 UTC


def next_run_time(trigger_kind: str, expr: dict, *, now: float | None = None) -> float:
    """计算下一次运行时间戳。"""
    now_dt = datetime.fromtimestamp(now if now is not None else time.time())

    if trigger_kind == "interval":
        every = max(1, int(expr.get("every") or 1))
        unit = expr.get("unit") or "minute"
        return (now_dt + timedelta(seconds=every * UNIT_SECONDS.get(unit, 60))).timestamp()

    if trigger_kind == "daily":
        hh, mm = _parse_hhmm(expr.get("time") or "09:00")
        target = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now_dt:
            target += timedelta(days=1)
        return target.timestamp()

    if trigger_kind == "weekly":
        hh, mm = _parse_hhmm(expr.get("time") or "09:00")
        weekdays = expr.get("weekdays") or [0]
        weekdays = sorted({int(d) % 7 for d in weekdays})
        for delta in range(0, 8):
            cand_date = (now_dt + timedelta(days=delta)).date()
            # Python 的 weekday(): 周一=0，与配置一致
            if cand_date.weekday() not in weekdays:
                continue
            cand = datetime.combine(cand_date, datetime.min.time()).replace(
                hour=hh, minute=mm)
            if cand > now_dt:
                return cand.timestamp()
        # 回退：一周后
        return (now_dt + timedelta(days=7)).timestamp()

    if trigger_kind == "once":
        raw = expr.get("at") or ""
        try:
            dt = datetime.strptime(raw, "%Y-%m-%d %H:%M")
        except ValueError:
            return now_dt.timestamp() + 60
        return dt.timestamp()

    # 未知类型：一小时后
    return (now_dt + timedelta(hours=1)).timestamp()


def _parse_hhmm(text: str) -> tuple[int, int]:
    try:
        parts = str(text).split(":")
        return max(0, min(23, int(parts[0]))), max(0, min(59, int(parts[1])))
    except (ValueError, IndexError):
        return 9, 0


def describe_trigger(trigger_kind: str, expr: dict) -> str:
    """人类可读的触发器描述。"""
    if trigger_kind == "interval":
        every = int(expr.get("every") or 1)
        unit = {"second": "秒", "minute": "分钟", "hour": "小时", "day": "天"}.get(
            expr.get("unit") or "minute", "分钟")
        return f"每 {every} {unit}"
    if trigger_kind == "daily":
        return f"每天 {expr.get('time') or '09:00'}"
    if trigger_kind == "weekly":
        names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        days = "、".join(names[int(d) % 7] for d in (expr.get("weekdays") or [0]))
        return f"{days} {expr.get('time') or '09:00'}"
    if trigger_kind == "once":
        return f"一次性 {expr.get('at') or ''}"
    return trigger_kind


class Scheduler:
    """定时任务调度器。"""

    def __init__(self, store: Store, cfg: ClientConfig,
                 runner: Callable[[dict[str, Any]], Any],
                 logger: Callable[[str, str], None] | None = None) -> None:
        self.store = store
        self.cfg = cfg
        self.runner = runner
        self.log = logger or (lambda level, text: None)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._running_ids: set[int] = set()
        self._lock = threading.Lock()

    # -- 生命周期 ----------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        # 崩溃/重启补跑：启动时若有到期未执行的任务（上次运行后错过的），
        # 立即补执行一次，保证"定时任务不因重启而停止"。
        try:
            self.catch_up()
        except Exception as exc:  # noqa: BLE001
            self.log("ERR", f"启动补跑失败：{type(exc).__name__}: {exc}")
        self.log("INFO", "调度器已启动")

    def catch_up(self, now: float | None = None) -> int:
        """补跑启动前已到期的任务（崩溃/重启恢复）。

        规则：enabled=1 且 next_run<=now 的任务全部触发一次，
        与正常到期触发走同一 _execute 路径（更新 last_run/next_run）。
        返回补跑数量。
        """
        now_ts = now if now is not None else time.time()
        due = self.store.due_schedules(now=now_ts)
        caught = 0
        for sched in due:
            sid = sched["id"]
            with self._lock:
                if sid in self._running_ids:
                    continue
                self._running_ids.add(sid)
            caught += 1
            threading.Thread(target=self._execute, args=(sched,), daemon=True).start()
        if caught:
            self.log("INFO", f"启动补跑 {caught} 个到期任务（重启前错过）")
        return caught

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self.log("INFO", "调度器已停止")

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # -- 调度循环 ----------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001
                self.log("ERR", f"调度循环异常：{type(exc).__name__}: {exc}")
            self._stop.wait(max(1.0, self.cfg.scheduler_tick))

    def tick(self) -> int:
        """处理一轮到期任务，返回本轮触发数量。"""
        due = self.store.due_schedules()
        triggered = 0
        for sched in due:
            sid = sched["id"]
            with self._lock:
                if sid in self._running_ids:
                    continue
                self._running_ids.add(sid)
            triggered += 1
            threading.Thread(target=self._execute, args=(sched,), daemon=True).start()
        return triggered

    def _invoke_runner(self, sched: dict[str, Any]) -> tuple[bool, str, int | None]:
        """调用 runner，兼容返回二元组或三元组（含产出会话 id）。"""
        try:
            out = self.runner(sched)
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}", None
        if isinstance(out, tuple) and len(out) >= 3:
            return bool(out[0]), str(out[1]), out[2]
        if isinstance(out, tuple) and len(out) == 2:
            return bool(out[0]), str(out[1]), None
        return False, f"runner 返回值不合法：{out!r}", None

    def _execute(self, sched: dict[str, Any]) -> None:
        sid = sched["id"]
        try:
            self.log("STEP", f"定时任务触发：{sched['name']}（#{sid}）")
            run_id = self.store.add_run(sid, "running", conv_id=sched.get("conv_id"))
            t0 = time.time()
            ok, output, conv_id = self._invoke_runner(sched)
            elapsed = time.time() - t0

            status = "success" if ok else "failed"
            if ok:
                self.store.finish_run(run_id, status, output=output[:4000],
                                      conv_id=conv_id)
                self.log("OK", f"任务完成：{sched['name']}（{elapsed:.1f}s）")
            else:
                self.store.finish_run(run_id, status, error=output[:2000],
                                      conv_id=conv_id)
                self.log("ERR", f"任务失败：{sched['name']} —— {output[:200]}")

            # 更新下次运行时间
            nxt = next_run_time(sched["trigger_kind"], sched.get("trigger_expr") or {})
            fields: dict[str, Any] = {
                "next_run": nxt,
                "last_run": time.time(),
                "run_count": (sched.get("run_count") or 0) + 1,
            }
            if not ok:
                fields["fail_count"] = (sched.get("fail_count") or 0) + 1
            # once 任务执行后：不再自动停用（不禁用用户状态），
            # 把 next_run 推到极远时刻，避免因 next_run<=now 被无限重复触发。
            if sched["trigger_kind"] == "once":
                fields["next_run"] = FAR_FUTURE_TS
            self.store.update_schedule(sid, **fields)
        finally:
            with self._lock:
                self._running_ids.discard(sid)

    # -- 任务管理 ----------------------------------------------------------

    def create(self, name: str, prompt: str, trigger_kind: str, trigger_expr: dict,
               *, conv_mode: str = "reuse", conv_id: int | None = None,
               enabled: bool = True) -> int:
        nxt = next_run_time(trigger_kind, trigger_expr)
        sid = self.store.create_schedule(
            name, prompt, trigger_kind, trigger_expr,
            conv_mode=conv_mode, conv_id=conv_id, next_run=nxt,
        )
        if not enabled:
            self.store.update_schedule(sid, enabled=0)
        self.log("INFO", f"已创建定时任务 #{sid}：{name}（"
                         f"{describe_trigger(trigger_kind, trigger_expr)}）")
        return sid

    def enable(self, sid: int, enabled: bool = True) -> None:
        sched = self.store.get_schedule(sid)
        if not sched:
            return
        fields: dict[str, Any] = {"enabled": 1 if enabled else 0}
        if enabled:
            # 重新启用时，若下次运行已过期则重算
            if (sched.get("next_run") or 0) <= time.time():
                fields["next_run"] = next_run_time(
                    sched["trigger_kind"], sched.get("trigger_expr") or {})
        self.store.update_schedule(sid, **fields)

    def update(self, sid: int, **fields: Any) -> None:
        if "trigger_kind" in fields or "trigger_expr" in fields:
            sched = self.store.get_schedule(sid) or {}
            kind = fields.get("trigger_kind", sched.get("trigger_kind", "interval"))
            expr = fields.get("trigger_expr", sched.get("trigger_expr") or {})
            fields["next_run"] = next_run_time(kind, expr)
        self.store.update_schedule(sid, **fields)

    def delete(self, sid: int) -> None:
        self.store.delete_schedule(sid)
        self.log("INFO", f"已删除定时任务 #{sid}")

    def list(self) -> list[dict[str, Any]]:
        return self.store.list_schedules()

    def runs(self, sid: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.store.list_runs(sid, limit)

    def run_now(self, sid: int) -> bool:
        """立即执行一次（不改变调度计划）。"""
        sched = self.store.get_schedule(sid)
        if not sched:
            return False
        with self._lock:
            if sid in self._running_ids:
                return False
            self._running_ids.add(sid)
        threading.Thread(target=self._execute_once, args=(sched,), daemon=True).start()
        return True

    def _execute_once(self, sched: dict[str, Any]) -> None:
        """立即执行但不改下次计划（用于手动触发）。"""
        sid = sched["id"]
        try:
            run_id = self.store.add_run(sid, "running", conv_id=sched.get("conv_id"))
            t0 = time.time()
            ok, output, conv_id = self._invoke_runner(sched)
            elapsed = time.time() - t0
            if ok:
                self.store.finish_run(run_id, "success", output=output[:4000],
                                      conv_id=conv_id)
                self.log("OK", f"手动执行完成：{sched['name']}（{elapsed:.1f}s）")
            else:
                self.store.finish_run(run_id, "failed", error=output[:2000],
                                      conv_id=conv_id)
                self.log("ERR", f"手动执行失败：{sched['name']} —— {output[:200]}")
            self.store.update_schedule(sid, last_run=time.time(),
                                       run_count=(sched.get("run_count") or 0) + 1)
        finally:
            with self._lock:
                self._running_ids.discard(sid)

    def next_runs_preview(self, count: int = 3) -> list[tuple[int, str, float]]:
        """预览各任务接下来若干次运行时间（once 已执行完的不再显示）。"""
        preview: list[tuple[int, str, float]] = []
        for sched in self.store.list_schedules():
            if not sched.get("enabled"):
                continue
            ts = sched.get("next_run") or 0
            # once 任务已执行完（next_run 被推到远未来）不再参与预览
            if sched.get("trigger_kind") == "once" and ts >= FAR_FUTURE_TS:
                continue
            preview.append((sched["id"], sched["name"], ts))
        preview.sort(key=lambda x: x[2])
        return preview[:count]
