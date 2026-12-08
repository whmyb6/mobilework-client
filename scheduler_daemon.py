"""独立定时任务守护进程 —— 不依赖 GUI 运行。

背景：GUI 在宿主环境中可能被回收/关闭，而定时任务不应随之停止。
本守护进程以无窗口方式独立运行，专门承载调度器：
- GUI 开着时：GUI 与守护进程都可能触发任务（有 _running_ids 防重入，
  且任务的 last_run/next_run 由数据库统一管理，天然幂等去重）。
- GUI 关闭/被回收时：守护进程继续执行定时任务，任务不中断。

用法：
    python scheduler_daemon.py                 # 前台运行
    pythonw scheduler_daemon.py                # 无窗口运行（推荐）
    python scheduler_daemon.py --once          # 只补跑一次到期任务后退出（供手动/测试）
    python scheduler_daemon.py --check         # 打印状态后退出（健康检查用）

注意：守护进程与 GUI 使用同一数据库（data/client.db），
无需额外配置；单实例锁（data/.daemon.lock）防止多开。
"""

from __future__ import annotations

import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from mwclient.assistant import Assistant  # noqa: E402
from mwclient.config import ROOT as CFG_ROOT  # noqa: E402
from mwclient.config import ClientConfig  # noqa: E402
from mwclient.store import Store  # noqa: E402

# 打包（frozen）后统一使用 exe 同级目录作为程序根目录
if getattr(sys, "frozen", False):
    ROOT = str(CFG_ROOT)

LOCK_FILE = os.path.join(ROOT, "data", ".daemon.lock")


class DaemonLock:
    """守护进程单实例锁（O_EXCL 独占文件，PID 存活判定清理残留）。"""

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not h:
                return False
            ctypes.windll.kernel32.CloseHandle(h)
            return True
        except Exception:  # noqa: BLE001
            return True

    @classmethod
    def acquire(cls) -> bool:
        try:
            os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
        except OSError:
            pass
        if os.path.exists(LOCK_FILE):
            try:
                stale = int(open(LOCK_FILE, encoding="utf-8").read().strip() or "0")
                if stale and not cls._pid_alive(stale):
                    try:
                        os.remove(LOCK_FILE)
                    except OSError:
                        pass
            except (OSError, ValueError):
                pass
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            return False
        except OSError:
            return True

    @classmethod
    def release(cls) -> None:
        try:
            if os.path.exists(LOCK_FILE):
                os.remove(LOCK_FILE)
        except OSError:
            pass


def log(level: str, text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} [{level}] {text}", flush=True)


def build_assistant() -> Assistant:
    """构建与 GUI 同配置的 Assistant（无 GUI 依赖）。"""
    store = Store()
    cfg = ClientConfig()
    asst = Assistant(store=store, on_log=lambda lv, tx: log(lv, tx),
                     on_event=lambda n, p: None)
    return asst


def run_loop() -> None:
    """进入常驻调度循环（每 scheduler_tick 秒 tick 一次）。"""
    asst = build_assistant()
    cfg = asst.cfg
    log("INFO", f"独立调度守护进程启动（tick={cfg.scheduler_tick}s）")
    # 启动补跑：把错过的到期任务先执行
    try:
        n = asst.scheduler.catch_up()
        if n:
            log("INFO", f"启动补跑 {n} 个到期任务")
    except Exception as exc:  # noqa: BLE001
        log("ERR", f"启动补跑失败：{type(exc).__name__}: {exc}")
    asst.scheduler.start()
    log("INFO", "调度器运行中（Ctrl+C 退出）")
    try:
        while True:
            time.sleep(max(1.0, cfg.scheduler_tick))
    except KeyboardInterrupt:
        log("INFO", "收到退出信号，正在停止…")
    finally:
        try:
            asst.scheduler.stop()
        except Exception:  # noqa: BLE001
            pass
        log("INFO", "调度器已停止")


def run_once() -> None:
    """补跑所有到期任务后退出（供手动/测试/计划任务调用）。"""
    asst = build_assistant()
    n = asst.scheduler.catch_up()
    log("INFO", f"补跑完成：{n} 个到期任务已触发")
    # 给后台线程一点时间发完请求（正式场景由常驻进程执行）
    time.sleep(1)


def check() -> None:
    """打印状态后退出（健康检查）。"""
    asst = build_assistant()
    scheds = [s for s in asst.store.list_schedules() if s.get("enabled")]
    running = len([s for s in asst.store.list_schedules()
                   if s.get("enabled") and (s.get("next_run") or 0) <= time.time()])
    print(f"启用任务: {len(scheds)} 个")
    print(f"当前到期未执行: {running} 个")
    print(f"服务端: {asst.cfg.api_base}")
    print(f"调度器运行: {asst.scheduler.running}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scheduler-daemon",
                                     description="独立定时任务调度守护进程")
    parser.add_argument("--once", action="store_true", help="补跑一次后退出")
    parser.add_argument("--check", action="store_true", help="打印状态后退出")
    parser.add_argument("--allow-multi", action="store_true",
                        help="允许与 GUI 并存（默认需全局单例，避免多调度器竞争）")
    args = parser.parse_args(argv)

    if args.check:
        check()
        return 0
    if args.once:
        run_once()
        return 0

    if not DaemonLock.acquire():
        print("已有调度守护进程在运行（或 GUI 占用），退出。", file=sys.stderr)
        return 2
    try:
        run_loop()
    finally:
        DaemonLock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
