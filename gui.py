"""MobileWork 客户端 —— Windows GUI。

单窗口多标签客户端，覆盖全部能力：

    对话    多会话聊天、流式输出、重试/重新生成
    会话    会话管理（新建/切换/重命名/归档/删除/清空）
    上下文  实时显示 token 占用、裁剪情况、历史摘要
    记忆    长期记忆增删改查、检索、自动提取
    定时    定时任务创建/启停/立即执行/运行历史
    测试    内置全部能力自检（8 组），过程日志实时显示
    设置    模型、参数、上下文与记忆策略
    日志    全量工作日志（服务输出 + 客户端 + 测试）

设计要点：
- tkinter 非线程安全：后台线程只投递事件到队列，UI 用 after() 轮询消费；
- 所有网络与模型调用都在后台线程执行，界面不卡顿；
- 服务由客户端首发自动拉起，输出被实时接管进日志面板。

用法：
    python gui.py                      # 启动客户端
    python gui.py --autostart          # 启动后自动连接服务端（不启动服务端）
    python gui.py --autotest           # 启动后自动跑全部自检
    python gui.py --logfile ui.log --export-state state.txt

注意：服务端是**独立的应用程序**，客户端不负责启动它。
请先运行：python server.py --gui --port 8788
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import mwclient
from mwclient import __version__ as APP_VERSION  # noqa: E402
from mwclient import HISTORY as VERSION_HISTORY  # noqa: E402
from mwclient import RELEASE_DATE as VERSION_RELEASE_DATE  # noqa: E402
from mwclient import selftest as selftest_mod  # noqa: E402
from mwclient.assistant import Assistant  # noqa: E402
from mwclient.config import ROOT as CFG_ROOT  # noqa: E402
from mwclient.config import ClientConfig, ensure_data_dir  # noqa: E402
from mwclient.scheduler import (  # noqa: E402
    FAR_FUTURE_TS, describe_trigger, next_run_time)
from mwclient.store import Store  # noqa: E402

# 打包（frozen）后统一使用 exe 同级目录作为程序根目录
if getattr(sys, "frozen", False):
    ROOT = str(CFG_ROOT)

# ---------------------------------------------------------------------------
# 单实例保护
# ---------------------------------------------------------------------------


class SingleInstance:
    """进程级单实例保护（跨进程互斥）。

    多个 GUI 进程同时写同一个 client.db / 触发定时任务会造成：
    - 数据库锁竞争与消息丢失；
    - 定时任务被重复触发（同一任务被每个实例各执行一次）；
    - 对话请求因资源竞争长时间无响应。

    实现：在 data/ 下独占创建 .gui.lock 文件（O_EXCL 原子语义），
    已存在则视为已有实例。文件内容记录 PID，供残留清理判断。
    """

    LOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "data", ".gui.lock")

    def __init__(self, title: str = "MobileWork 客户端") -> None:
        self._title = title
        self._locked = False

    def acquire(self) -> bool:
        """尝试获取锁。成功返回 True；已有实例在运行返回 False。"""
        ensure_data_dir()
        lock_path = self.LOCK_FILE
        # 残留锁文件：若记录的 PID 已不存在，则视为僵尸锁并清理
        if os.path.exists(lock_path):
            try:
                stale_pid = int(open(lock_path, encoding="utf-8").read().strip() or "0")
                if stale_pid and not self._pid_alive(stale_pid):
                    try:
                        os.remove(lock_path)
                    except OSError:
                        pass
            except (OSError, ValueError):
                pass
        try:
            fd = os.open(lock_path,
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            self._locked = True
            return True
        except FileExistsError:
            return False
        except OSError:
            return True  # 目录不可写时放宽（避免阻断正常使用）

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """Windows 下判断 PID 是否存在。"""
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            ctypes.windll.kernel32.CloseHandle(h)
            return True
        except Exception:  # noqa: BLE001
            return True  # 无法判断时保守认为仍在（不误删）

    def if_already_running(self) -> bool:
        return not self.acquire()

    def release(self) -> None:
        if not self._locked:
            return
        try:
            os.remove(self.LOCK_FILE)
        except OSError:
            pass
        self._locked = False


# ---------------------------------------------------------------------------
# 事件总线
# ---------------------------------------------------------------------------


@dataclass
class LogEvent:
    level: str
    text: str
    tag: str = ""


class Bus:
    """线程安全事件队列。"""

    def __init__(self) -> None:
        self._q: queue.Queue[tuple[str, Any]] = queue.Queue()

    def log(self, level: str, text: str, tag: str = "") -> None:
        self._q.put(("log", LogEvent(level, text, tag)))

    def event(self, name: str, payload: Any = None) -> None:
        self._q.put((name, payload))

    def drain(self, limit: int = 400) -> list[tuple[str, Any]]:
        items: list[tuple[str, Any]] = []
        for _ in range(limit):
            try:
                items.append(self._q.get_nowait())
            except queue.Empty:
                break
        return items


LOG_COLORS = {
    "INFO": "#8ab4d8",
    "OK": "#4ec9a0",
    "WARN": "#e0a33a",
    "ERR": "#f26b5e",
    "STEP": "#7aa2f7",
    "SYS": "#c9a4ff",
    "RAW": "#8b98a9",
    "USER": "#ffffff",
    "AI": "#9fd3ff",
}


# ---------------------------------------------------------------------------
# GUI 应用
# ---------------------------------------------------------------------------


class App:
    """客户端主窗口。"""

    def __init__(self, args: argparse.Namespace) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.args = args
        self.bus = Bus()
        self.current_conv: int | None = None
        self.testing = False
        self.streaming = False
        self._cancel_flag = False
        self._thinking_tag = ""      # 流式思考占位标记（"" = 无占位）
        self._stream_ts_start = 0.0  # 流式开始时间戳
        self._log_count = 0
        self._selftest_thread: threading.Thread | None = None

        ensure_data_dir()
        db_path = args.db or None
        self.store = Store(db_path)
        # 版本控制：记录本次启动
        try:
            self._launch_entry = self.store.record_launch(APP_VERSION)
        except Exception:
            self._launch_entry = {"version": APP_VERSION, "time": "—"}
        self.asst = Assistant(store=self.store,
                              on_log=lambda lv, tx: self.bus.log(lv, tx, "[客户端]"),
                              on_event=lambda n, p: self.bus.event(n, p))

        # 日志落盘与状态导出
        self._logfh = None
        if args.logfile:
            try:
                self._logfh = open(args.logfile, "w", encoding="utf-8", buffering=1)
            except OSError:
                self._logfh = None
        self.export_path = args.export_state

        self._build_window()
        self._refresh_conversations()
        self._refresh_memories()
        self._refresh_schedules()
        self._load_settings_into_form()
        self._update_stats()
        # 设置页首次显示时自动拉取模型清单
        self.model_combo.set(self.set_vars["model"].get())
        self.root.after(2500, self.on_load_models)

        self._schedule_pump()

        # 启动调度器
        self.asst.scheduler.start()
        self.bus.log("OK", "定时任务调度器已启动", "[客户端]")

        # 启动后自动探测服务端状态（不依赖 --autostart），
        # 使状态栏"服务：未探测"始终更新为真实状态（可用/不可用）。
        self.root.after(500, self.on_connect_service)
        if args.autotest:
            self.root.after(1800, self.on_run_selftest)

    # ------------------------------------------------------------------
    # 界面构建
    # ------------------------------------------------------------------

    def _set_window_icon(self, win) -> None:
        """设置窗口图标（标题栏 + 任务栏）。

        iconbitmap 只影响标题栏小图标（需要 .ico）；
        任务栏显示的是进程图标，需 iconphoto(默认图) 覆盖（需要 PNG/GIF）。
        资源定位优先级：PyInstaller 解压目录（sys._MEIPASS）→ 程序根目录。
        """
        try:
            dirs: list[str] = []
            meipass = getattr(sys, "_MEIPASS", "")
            if meipass:
                dirs.append(meipass)
            dirs.append(ROOT)

            ico_path = png_path = ""
            for d in dirs:
                if not ico_path and os.path.isfile(os.path.join(d, "app_icon.ico")):
                    ico_path = os.path.join(d, "app_icon.ico")
                # 任务栏优先用 32x32 小图（大图缩放模糊）
                if not png_path:
                    for png_name in ("app_icon_small.png", "app_icon.png"):
                        if os.path.isfile(os.path.join(d, png_name)):
                            png_path = os.path.join(d, png_name)
                            break
                if ico_path and png_path:
                    break

            if ico_path:
                win.iconbitmap(default=ico_path)      # 标题栏
            if png_path:
                img = self.tk.PhotoImage(file=png_path)  # 任务栏
                win.iconphoto(True, img)
                if not hasattr(self, "_icon_refs"):
                    self._icon_refs = []
                self._icon_refs.append(img)           # 防 GC 图标消失
            if not ico_path and not png_path:
                self.bus.log("WARN", "未找到 app_icon，使用默认窗口图标。", "[UI]")
        except Exception:  # noqa: BLE001
            pass

    def _build_window(self) -> None:
        tk = self.tk
        ttk = self.ttk
        self.root = tk.Tk()
        self.root.title(f"MobileWork 客户端 v{APP_VERSION} —— 多会话 · 长期记忆 · 定时任务")
        self.root.geometry("1320x840")
        self.root.minsize(1080, 700)
        self.root.configure(bg="#1e1e24")
        # 窗口图标（源码运行与打包 exe 均从同级目录读取 app_icon.ico）
        self._set_window_icon(self.root)

        # 防线：tkinter 回调中的任何异常都只记录日志，不退出 GUI
        def _safe_callback(exc, val, tb):
            try:
                import traceback
                lines = "".join(traceback.format_exception(exc, val, tb))
                self.bus.log("ERR", f"界面回调异常（已捕获，程序继续运行）：\n{lines[-800:]}",
                             "[UI]")
            except Exception:
                pass
        self.root.report_callback_exception = _safe_callback

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#1e1e24")
        style.configure("TLabel", background="#1e1e24", foreground="#e6e6e6")
        style.configure("TLabelframe", background="#1e1e24", foreground="#9fb3c8",
                        bordercolor="#33333d")
        style.configure("TLabelframe.Label", background="#1e1e24", foreground="#9fb3c8")
        style.configure("TButton", padding=(9, 4))
        style.configure("TNotebook", background="#1e1e24", borderwidth=0)
        style.configure("TNotebook.Tab", padding=(14, 7))
        style.configure("Treeview", background="#14141a", fieldbackground="#14141a",
                        foreground="#d4d4d4", rowheight=22)
        style.configure("Treeview.Heading", background="#252530", foreground="#9fb3c8")

        # 顶部状态条
        top = ttk.Frame(self.root, padding=(12, 8, 12, 2))
        top.pack(fill="x")
        ver_lbl = tk.Label(top, text=f"MobileWork 客户端  v{APP_VERSION}", bg="#1e1e24",
                           fg="#ffffff", font=("Microsoft YaHei UI", 14, "bold"),
                           cursor="hand2")
        ver_lbl.pack(side="left")
        ver_lbl.bind("<Button-1>", lambda e: self._show_version_dialog())
        tk.Label(top, text="（点击查看版本详情）", bg="#1e1e24", fg="#5a6472",
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(6, 0))
        self.svc_var = tk.StringVar(value="服务：未探测")
        self.model_var = tk.StringVar(value=f"模型：{self.asst.cfg.model}")
        self.stats_var = tk.StringVar(value="")
        tk.Label(top, textvariable=self.svc_var, bg="#1e1e24", fg="#4ec9a0",
                 font=("Microsoft YaHei UI", 10, "bold")).pack(side="right", padx=(16, 0))
        tk.Label(top, textvariable=self.model_var, bg="#1e1e24", fg="#7aa2f7",
                 font=("Microsoft YaHei UI", 10)).pack(side="right", padx=(16, 0))
        tk.Label(top, textvariable=self.stats_var, bg="#1e1e24", fg="#8b98a9",
                 font=("Microsoft YaHei UI", 9)).pack(side="right")

        # 操作条
        bar = ttk.Frame(self.root, padding=(12, 4, 12, 6))
        bar.pack(fill="x")
        ttk.Button(bar, text="🔗 连接服务端", command=self.on_connect_service).pack(side="left")
        ttk.Button(bar, text="⬤ 健康检查", command=self.on_health).pack(side="left", padx=6)
        ttk.Button(bar, text="⟳ 刷新", command=self.on_refresh_all).pack(side="left", padx=6)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(bar, text="▶▶ 运行全部自检",
                   command=self.on_run_selftest).pack(side="left", padx=4)
        ttk.Button(bar, text="🧩 MCP 工具", command=self.on_open_mcp_tab).pack(side="left", padx=4)
        ttk.Button(bar, text="清空日志", command=self.on_clear_log).pack(side="left", padx=6)
        ttk.Button(bar, text="保存日志", command=self.on_save_log).pack(side="left", padx=6)

        # 进度条
        self.progress = ttk.Progressbar(self.root, mode="determinate", maximum=100)
        self.progress.pack(fill="x", padx=12, pady=(0, 6))

        # 主标签页
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(0, 10))

        self.tab_chat = ttk.Frame(self.nb, padding=6)
        self.tab_conv = ttk.Frame(self.nb, padding=6)
        self.tab_context = ttk.Frame(self.nb, padding=6)
        self.tab_memory = ttk.Frame(self.nb, padding=6)
        self.tab_sched = ttk.Frame(self.nb, padding=6)
        self.tab_mcp = ttk.Frame(self.nb, padding=6)
        self.tab_test = ttk.Frame(self.nb, padding=6)
        self.tab_settings = ttk.Frame(self.nb, padding=6)
        self.tab_log = ttk.Frame(self.nb, padding=6)

        self.nb.add(self.tab_chat, text="对话")
        self.nb.add(self.tab_conv, text="会话")
        self.nb.add(self.tab_context, text="上下文")
        self.nb.add(self.tab_memory, text="长期记忆")
        self.nb.add(self.tab_sched, text="定时任务")
        self.nb.add(self.tab_mcp, text="MCP 工具")
        self.nb.add(self.tab_test, text="测试")
        self.nb.add(self.tab_settings, text="设置")
        self.nb.add(self.tab_log, text="工作日志")

        self._build_chat_tab()
        self._build_conv_tab()
        self._build_context_tab()
        self._build_memory_tab()
        self._build_sched_tab()
        self._build_mcp_tab()
        self._build_test_tab()
        self._build_settings_tab()
        self._build_log_tab()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------------
    # 版本控制
    # ------------------------------------------------------------------

    def _show_version_dialog(self) -> None:
        """显示版本详情对话框（版本号、发布日期、历史记录、启动历史）。"""
        tk = self.tk
        ttk = self.ttk
        from tkinter import scrolledtext

        dlg = tk.Toplevel(self.root)
        dlg.title(f"版本信息 —— v{APP_VERSION}")
        dlg.geometry("640x520")
        dlg.configure(bg="#1e1e24")
        dlg.transient(self.root)
        dlg.grab_set()
        self._set_window_icon(dlg)

        # 当前版本概览
        info = ttk.Frame(dlg, padding=12)
        info.pack(fill="x")
        tk.Label(info, text=f"MobileWork 客户端  v{APP_VERSION}", bg="#1e1e24",
                 fg="#ffffff", font=("Microsoft YaHei UI", 16, "bold")).pack(anchor="w")
        tk.Label(info, text=f"发布日期：{VERSION_RELEASE_DATE}",
                 bg="#1e1e24", fg="#8b98a9",
                 font=("Microsoft YaHei UI", 10)).pack(anchor="w", pady=(4, 0))

        # 启动历史
        try:
            launches = self.store.launch_history()
        except Exception:
            launches = []
        if launches:
            latest = launches[0]
            tk.Label(info, text=f"最近启动：{latest.get('time', '—')}（第 {len(launches)} 次启动记录）",
                     bg="#1e1e24", fg="#8b98a9",
                     font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(2, 0))

        # 版本历史
        ttk.Label(dlg, text="版本历史：").pack(anchor="w", padx=12)
        view = scrolledtext.ScrolledText(dlg, wrap="word", bg="#14141a",
                                         fg="#d4d4d4", font=("Consolas", 9),
                                         relief="flat")
        view.pack(fill="both", expand=True, padx=12, pady=(4, 8))
        view.configure(state="normal")
        for v in VERSION_HISTORY:
            view.insert("end", f"◆ v{v['version']}  ({v['date']})\n", "ver")
            view.insert("end", f"    {v['summary']}\n", "sum")
            for ch in v.get("changes", []):
                view.insert("end", f"    · {ch}\n", "chg")
            view.insert("end", "\n")
        if launches:
            view.insert("end", "◆ 启动记录\n", "ver")
            for l in launches[:10]:
                view.insert("end", f"    {l.get('time', '—')}  v{l.get('version', '?')}\n",
                            "chg")
        view.tag_config("ver", foreground="#7aa2f7",
                        font=("Microsoft YaHei UI", 10, "bold"))
        view.tag_config("sum", foreground="#e6e6e6")
        view.tag_config("chg", foreground="#8b98a9")
        view.configure(state="disabled")

        ttk.Button(dlg, text="关闭", command=dlg.destroy).pack(pady=(0, 10))

    # ------------------------------------------------------------------
    # 对话标签页
    # ------------------------------------------------------------------

    def _build_chat_tab(self) -> None:
        tk = self.tk
        ttk = self.ttk
        from tkinter import scrolledtext

        # 左：会话列表 | 右：聊天区
        left = ttk.LabelFrame(self.tab_chat, text=" 会话 ", padding=6)
        left.pack(side="left", fill="y", padx=(0, 6))
        conv_list_frame = ttk.Frame(left)
        conv_list_frame.pack(fill="both", expand=True)
        self.chat_conv_list = tk.Listbox(conv_list_frame, width=26, bg="#14141a",
                                         fg="#d4d4d4", selectbackground="#2d4a6b",
                                         relief="flat", font=("Microsoft YaHei UI", 9),
                                         activestyle="none")
        self.chat_conv_list.pack(side="left", fill="both", expand=True)
        conv_list_sb = ttk.Scrollbar(conv_list_frame, orient="vertical",
                                     command=self.chat_conv_list.yview)
        self.chat_conv_list.configure(yscrollcommand=conv_list_sb.set)
        conv_list_sb.pack(side="right", fill="y")
        self.chat_conv_list.bind("<<ListboxSelect>>", self.on_chat_conv_select)

        lb = ttk.Frame(left)
        lb.pack(fill="x", pady=(6, 0))
        ttk.Button(lb, text="＋ 新会话", command=self.on_new_conversation).pack(fill="x")
        ttk.Button(lb, text="✎ 重命名会话", command=self.on_rename_chat_conv).pack(fill="x", pady=3)
        ttk.Button(lb, text="⟳ 重新生成", command=self.on_regenerate).pack(fill="x", pady=3)
        ttk.Button(lb, text="↺ 重试上一条", command=self.on_retry).pack(fill="x")
        ttk.Label(lb, text="⏱ = 存在定时任务", foreground="#8b98a9",
                  font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(6, 0))

        right = ttk.Frame(self.tab_chat)
        right.pack(side="left", fill="both", expand=True)

        # 当前会话名标题栏（选中会话时醒目提示）
        self.conv_title_var = tk.StringVar(value="（未选择会话）")
        tk.Label(right, textvariable=self.conv_title_var, bg="#1e1e24",
                 fg="#7aa2f7", font=("Microsoft YaHei UI", 11, "bold"),
                 anchor="w", padx=4).pack(fill="x", pady=(0, 4))

        self.chat_view = scrolledtext.ScrolledText(
            right, wrap="word", bg="#14141a", fg="#d4d4d4",
            insertbackground="#d4d4d4", font=("Microsoft YaHei UI", 10),
            relief="flat", state="disabled")
        self.chat_view.pack(fill="both", expand=True)
        self.chat_view.tag_config("user", foreground="#ffffff",
                                  font=("Microsoft YaHei UI", 10, "bold"))
        self.chat_view.tag_config("ai", foreground="#00a8ff")
        self.chat_view.tag_config("meta", foreground="#6b7684",
                                  font=("Consolas", 8))
        self.chat_view.tag_config("sys", foreground="#c9a4ff")
        self.chat_view.tag_config("err", foreground="#f26b5e")

        # 输入区
        inp = ttk.Frame(right)
        inp.pack(fill="x", pady=(6, 0))
        self.chat_input = tk.Text(inp, height=3, bg="#1c1c24", fg="#e6e6e6",
                                  insertbackground="#e6e6e6", relief="flat",
                                  font=("Microsoft YaHei UI", 10), wrap="word")
        self.chat_input.pack(side="left", fill="both", expand=True)
        self.chat_input.bind("<Control-Return>", lambda e: (self.on_send(), "break"))

        btns = ttk.Frame(inp)
        btns.pack(side="left", fill="y", padx=(6, 0))
        self.btn_send = ttk.Button(btns, text="发送\n(Ctrl+Enter)", command=self.on_send)
        self.btn_send.pack(fill="x")
        self.btn_stop = ttk.Button(btns, text="停止", command=self.on_cancel_stream)
        self.btn_stop.pack(fill="x", pady=3)

        self.stream_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(btns, text="流式", variable=self.stream_var,
                        state="disabled").pack()
        ttk.Label(btns, text="（固定流式）", foreground="#8b98a9").pack()

        # 状态提示
        self.chat_status = tk.StringVar(value="就绪")
        tk.Label(right, textvariable=self.chat_status, bg="#1e1e24", fg="#8b98a9",
                 font=("Microsoft YaHei UI", 9), anchor="w").pack(fill="x", pady=(4, 0))

    # ------------------------------------------------------------------
    # 会话标签页
    # ------------------------------------------------------------------

    def _build_conv_tab(self) -> None:
        ttk = self.ttk
        tk = self.tk
        top = ttk.Frame(self.tab_conv)
        top.pack(fill="x")
        ttk.Label(top, text="所有会话（双击切换）").pack(side="left")
        ttk.Button(top, text="＋ 新建", command=self.on_new_conversation).pack(side="right")
        self.btn_delete_convs = ttk.Button(top, text="🗑 删除",
                                           command=self.on_delete_conversation)
        self.btn_delete_convs.pack(side="right", padx=4)
        ttk.Button(top, text="归档/取消", command=self.on_archive_conversation).pack(side="right", padx=4)
        ttk.Button(top, text="重命名", command=self.on_rename_conversation).pack(side="right", padx=4)
        ttk.Button(top, text="清空消息", command=self.on_clear_conversation).pack(side="right", padx=4)

        cols = ("id", "title", "msgs", "tokens", "summary", "updated")
        tree_frame = ttk.Frame(self.tab_conv)
        tree_frame.pack(fill="both", expand=True, pady=(6, 0))
        self.conv_tree = ttk.Treeview(tree_frame, columns=cols, show="headings",
                                      selectmode="extended")
        for col, text, width in (
            ("id", "ID", 50), ("title", "标题", 300), ("msgs", "消息数", 70),
            ("tokens", "token", 80), ("summary", "摘要", 90), ("updated", "更新时间", 150),
        ):
            self.conv_tree.heading(col, text=text)
            self.conv_tree.column(col, width=width, anchor="w")
        conv_tree_vsb = ttk.Scrollbar(tree_frame, orient="vertical",
                                      command=self.conv_tree.yview)
        conv_tree_hsb = ttk.Scrollbar(tree_frame, orient="horizontal",
                                      command=self.conv_tree.xview)
        self.conv_tree.configure(yscrollcommand=conv_tree_vsb.set,
                                 xscrollcommand=conv_tree_hsb.set)
        self.conv_tree.grid(row=0, column=0, sticky="nsew")
        conv_tree_vsb.grid(row=0, column=1, sticky="ns")
        conv_tree_hsb.grid(row=1, column=0, sticky="ew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.conv_tree.bind("<Double-1>", lambda e: self.on_switch_from_tree())
        self.conv_tree.bind("<Shift-Button-1>", lambda e: self._on_conv_shift_select(e))

        ttk.Label(self.tab_conv, text="提示：按住 Ctrl/Shift 可多选，进行批量删除",
                  foreground="#8b98a9").pack(anchor="w", pady=(4, 0))

        self.archived_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(self.tab_conv, text="显示已归档",
                        variable=self.archived_var,
                        command=self._refresh_conversations).pack(anchor="w", pady=4)

    # ------------------------------------------------------------------
    # 上下文标签页
    # ------------------------------------------------------------------

    def _build_context_tab(self) -> None:
        tk = self.tk
        ttk = self.ttk
        top = ttk.Frame(self.tab_context)
        top.pack(fill="x")
        ttk.Button(top, text="刷新上下文报告", command=self.on_refresh_context).pack(side="left")
        ttk.Button(top, text="立即裁剪", command=self.on_trim_context).pack(side="left", padx=6)
        ttk.Button(top, text="生成摘要", command=self.on_make_summary).pack(side="left", padx=6)

        self.ctx_var = tk.StringVar(value="（选择一个会话后点击刷新）")
        tk.Label(self.tab_context, textvariable=self.ctx_var, bg="#1e1e24", fg="#d4d4d4",
                 justify="left", anchor="nw", font=("Consolas", 10)).pack(fill="x", pady=6)

        self.ctx_bar = ttk.Progressbar(self.tab_context, mode="determinate", maximum=100)
        self.ctx_bar.pack(fill="x", pady=(0, 8))

        ttk.Label(self.tab_context, text="上下文实际内容预览：").pack(anchor="w")
        from tkinter import scrolledtext
        self.ctx_view = scrolledtext.ScrolledText(
            self.tab_context, wrap="word", bg="#14141a", fg="#c9d5e2",
            font=("Consolas", 9), relief="flat", state="disabled")
        self.ctx_view.pack(fill="both", expand=True, pady=(4, 0))

    # ------------------------------------------------------------------
    # 长期记忆标签页
    # ------------------------------------------------------------------

    def _build_memory_tab(self) -> None:
        tk = self.tk
        ttk = self.ttk
        top = ttk.Frame(self.tab_memory)
        top.pack(fill="x")
        ttk.Label(top, text="检索：").pack(side="left")
        self.mem_query = tk.Entry(top, bg="#1c1c24", fg="#e6e6e6",
                                  insertbackground="#e6e6e6", relief="flat", width=28)
        self.mem_query.pack(side="left", padx=4)
        ttk.Button(top, text="搜索", command=self.on_search_memory).pack(side="left")
        ttk.Button(top, text="显示全部", command=self._refresh_memories).pack(side="left", padx=4)
        ttk.Button(top, text="自动提取", command=self.on_auto_extract).pack(side="left", padx=4)
        ttk.Button(top, text="🗑 删除", command=self.on_delete_memory).pack(side="right")
        ttk.Button(top, text="停用/启用", command=self.on_toggle_memory).pack(side="right", padx=4)
        ttk.Button(top, text="编辑", command=self.on_edit_memory).pack(side="right", padx=4)

        cols = ("id", "kind", "importance", "content", "hits", "scope")
        self.mem_tree = ttk.Treeview(self.tab_memory, columns=cols, show="headings",
                                     selectmode="extended")
        for col, text, width in (
            ("id", "ID", 50), ("kind", "类型", 70), ("importance", "重要度", 70),
            ("content", "内容", 520), ("hits", "命中", 60), ("scope", "范围", 80),
        ):
            self.mem_tree.heading(col, text=text)
            self.mem_tree.column(col, width=width, anchor="w")
        # 记忆列表滚动条（垂直 + 水平）
        mem_sb_y = ttk.Scrollbar(self.tab_memory, orient="vertical",
                                 command=self.mem_tree.yview)
        mem_sb_x = ttk.Scrollbar(self.tab_memory, orient="horizontal",
                                 command=self.mem_tree.xview)
        self.mem_tree.configure(yscrollcommand=mem_sb_y.set,
                                xscrollcommand=mem_sb_x.set)
        self.mem_tree.pack(side="left", fill="both", expand=True, pady=(6, 0))
        mem_sb_y.pack(side="right", fill="y", pady=(6, 0))
        mem_sb_x.pack(side="bottom", fill="x")
        self.mem_tree.bind("<Double-1>", lambda e: self.on_edit_memory())

        add = ttk.LabelFrame(self.tab_memory, text=" 手动添加记忆 ", padding=6)
        add.pack(fill="x", pady=(6, 0))
        self.mem_new = tk.Text(add, height=2, bg="#1c1c24", fg="#e6e6e6",
                               insertbackground="#e6e6e6", relief="flat",
                               font=("Microsoft YaHei UI", 9))
        self.mem_new.pack(side="left", fill="both", expand=True)
        side = ttk.Frame(add)
        side.pack(side="left", padx=(6, 0))
        ttk.Label(side, text="类型").pack()
        self.mem_kind = ttk.Combobox(side, values=("fact", "preference", "profile",
                                                   "task", "term"), width=10,
                                     state="readonly")
        self.mem_kind.set("fact")
        self.mem_kind.pack()
        self.mem_imp = ttk.Combobox(side, values=("1", "2", "3", "4", "5"), width=10,
                                    state="readonly")
        self.mem_imp.set("3")
        self.mem_imp.pack(pady=3)
        ttk.Button(side, text="添加", command=self.on_add_memory).pack()

        self.mem_status = tk.StringVar(value="")
        tk.Label(self.tab_memory, textvariable=self.mem_status, bg="#1e1e24",
                 fg="#8b98a9", anchor="w").pack(fill="x", pady=(4, 0))

    # ------------------------------------------------------------------
    # 定时任务标签页
    # ------------------------------------------------------------------

    def _build_sched_tab(self) -> None:
        tk = self.tk
        ttk = self.ttk
        top = ttk.Frame(self.tab_sched)
        top.pack(fill="x")
        ttk.Button(top, text="＋ 新建任务", command=self.on_new_schedule).pack(side="left")
        ttk.Button(top, text="✎ 修改任务", command=self.on_edit_schedule).pack(side="left", padx=4)
        ttk.Button(top, text="▶ 立即执行", command=self.on_run_now).pack(side="left", padx=4)
        ttk.Button(top, text="▶ 批量启用", command=self.on_batch_enable).pack(side="left", padx=4)
        ttk.Button(top, text="⏸ 批量停用", command=self.on_batch_disable).pack(side="left", padx=4)
        ttk.Button(top, text="🗑 删除", command=self.on_delete_schedule).pack(side="left", padx=4)
        ttk.Button(top, text="⟳ 刷新", command=self._refresh_schedules).pack(side="left", padx=4)

        cols = ("id", "name", "conv", "trigger", "next", "enabled", "runs", "fails")
        self.sched_tree = ttk.Treeview(self.tab_sched, columns=cols, show="headings",
                                       height=8, selectmode="extended")
        for col, text, width in (
            ("id", "ID", 50), ("name", "名称", 170), ("conv", "会话", 180),
            ("trigger", "触发规则", 160), ("next", "下次运行", 145),
            ("enabled", "状态", 60), ("runs", "成功", 55), ("fails", "失败", 55),
        ):
            self.sched_tree.heading(col, text=text)
            self.sched_tree.column(col, width=width, anchor="w")
        # 任务列表滚动条（垂直）
        sched_sb_y = ttk.Scrollbar(self.tab_sched, orient="vertical",
                                   command=self.sched_tree.yview)
        self.sched_tree.configure(yscrollcommand=sched_sb_y.set)
        # 水平滚动条（列多时横向滚动）
        sched_sb_x = ttk.Scrollbar(self.tab_sched, orient="horizontal",
                                   command=self.sched_tree.xview)
        self.sched_tree.configure(xscrollcommand=sched_sb_x.set)
        self.sched_tree.pack(side="left", fill="both", expand=True, padx=(0, 0))
        sched_sb_y.pack(side="right", fill="y")
        sched_sb_x.pack(side="bottom", fill="x")
        self.sched_tree.bind("<<TreeviewSelect>>", lambda e: self._refresh_runs())
        self.sched_tree.bind("<Double-1>", lambda e: self.on_edit_schedule())

        ttk.Label(self.tab_sched, text="运行历史：").pack(anchor="w")
        cols2 = ("id", "status", "started", "elapsed", "output")
        self.run_tree = ttk.Treeview(self.tab_sched, columns=cols2, show="headings")
        for col, text, width in (
            ("id", "ID", 50), ("status", "状态", 80), ("started", "开始时间", 150),
            ("elapsed", "耗时", 70), ("output", "输出", 560),
        ):
            self.run_tree.heading(col, text=text)
            self.run_tree.column(col, width=width, anchor="w")
        # 运行历史滚动条（垂直）
        run_sb_y = ttk.Scrollbar(self.tab_sched, orient="vertical",
                                 command=self.run_tree.yview)
        self.run_tree.configure(yscrollcommand=run_sb_y.set)
        self.run_tree.pack(side="left", fill="both", expand=True, pady=(4, 0))
        run_sb_y.pack(side="right", fill="y")
        self.run_tree.bind("<Double-1>", lambda e: self.on_run_go_conv())
        ttk.Label(self.tab_sched, text="提示：按住 Ctrl/Shift 可多选任务，批量启用/停用；"
                                       "双击运行日志可跳转到对应会话",
                  foreground="#8b98a9").pack(anchor="w", pady=(4, 0))

    # ------------------------------------------------------------------
    # MCP 工具标签页
    # ------------------------------------------------------------------

    def _build_mcp_tab(self) -> None:
        tk = self.tk
        ttk = self.ttk
        from tkinter import scrolledtext

        top = ttk.Frame(self.tab_mcp)
        top.pack(fill="x")
        ttk.Button(top, text="＋ 添加服务器",
                   command=self.on_mcp_add).pack(side="left")
        ttk.Button(top, text="✎ 编辑", command=self.on_mcp_edit).pack(side="left", padx=4)
        ttk.Button(top, text="⟳ 发现工具", command=self.on_mcp_discover).pack(side="left", padx=4)
        ttk.Button(top, text="启用/停用", command=self.on_mcp_toggle).pack(side="left", padx=4)
        ttk.Button(top, text="🗑 删除", command=self.on_mcp_delete).pack(side="left", padx=4)
        ttk.Button(top, text="⟳ 刷新列表", command=self._refresh_mcp_tab).pack(side="left", padx=4)
        ttk.Button(top, text="打开 MCP 市场", command=self.on_mcp_open_market).pack(side="left", padx=4)

        self.mcp_status = tk.StringVar(value="MCP 尚未探测")
        tk.Label(self.tab_mcp, textvariable=self.mcp_status, bg="#1e1e24",
                 fg="#e0a33a", font=("Microsoft YaHei UI", 10, "bold"),
                 anchor="w").pack(fill="x", pady=(4, 2))

        cols = ("name", "cmd", "args", "enabled", "tools", "desc")
        self.mcp_tree = ttk.Treeview(self.tab_mcp, columns=cols, show="headings",
                                     height=7)
        for col, text, width in (
            ("name", "服务器名", 120), ("cmd", "命令", 150), ("args", "参数", 260),
            ("enabled", "启用", 60), ("tools", "工具数", 60), ("desc", "描述", 200),
        ):
            self.mcp_tree.heading(col, text=text)
            self.mcp_tree.column(col, width=width, anchor="w")
        # MCP 服务器列表滚动条（垂直 + 水平）
        mcp_sb_y = ttk.Scrollbar(self.tab_mcp, orient="vertical",
                                 command=self.mcp_tree.yview)
        mcp_sb_x = ttk.Scrollbar(self.tab_mcp, orient="horizontal",
                                 command=self.mcp_tree.xview)
        self.mcp_tree.configure(yscrollcommand=mcp_sb_y.set,
                                xscrollcommand=mcp_sb_x.set)
        self.mcp_tree.pack(side="left", fill="both", expand=True, pady=(2, 4))
        mcp_sb_y.pack(side="right", fill="y", pady=(2, 4))
        mcp_sb_x.pack(side="bottom", fill="x")
        self.mcp_tree.bind("<Double-1>", lambda e: self.on_mcp_edit())

        ttk.Label(self.tab_mcp, text="服务器下已发现的工具：").pack(anchor="w")
        cols2 = ("tname", "desc")
        self.mcp_tool_tree = ttk.Treeview(self.tab_mcp, columns=cols2, show="headings",
                                          height=5)
        for col, text, width in (("tname", "工具名（模型调用格式）", 360),
                                 ("desc", "描述", 620)):
            self.mcp_tool_tree.heading(col, text=text)
            self.mcp_tool_tree.column(col, width=width, anchor="w")
        # MCP 工具列表滚动条（垂直 + 水平）
        mcp_tool_sb_y = ttk.Scrollbar(self.tab_mcp, orient="vertical",
                                      command=self.mcp_tool_tree.yview)
        mcp_tool_sb_x = ttk.Scrollbar(self.tab_mcp, orient="horizontal",
                                      command=self.mcp_tool_tree.xview)
        self.mcp_tool_tree.configure(yscrollcommand=mcp_tool_sb_y.set,
                                     xscrollcommand=mcp_tool_sb_x.set)
        self.mcp_tool_tree.pack(side="left", fill="both", expand=True, pady=(2, 4))
        mcp_tool_sb_y.pack(side="right", fill="y", pady=(2, 4))
        mcp_tool_sb_x.pack(side="bottom", fill="x")
        self.mcp_tree.bind("<<TreeviewSelect>>", lambda e: self._refresh_mcp_tools())

        self.mcp_view = scrolledtext.ScrolledText(
            self.tab_mcp, wrap="word", bg="#14141a", fg="#c9d5e2",
            font=("Consolas", 9), relief="flat", height=7, state="disabled")
        self.mcp_view.pack(fill="both", expand=True, pady=(4, 0))
        self.mcp_view.tag_config("info", foreground="#8ab4d8")
        self.mcp_view.tag_config("err", foreground="#f26b5e")
        self.mcp_view.tag_config("ok", foreground="#4ec9a0")
        self._refresh_mcp_tab()

    # ------------------------------------------------------------------
    # MCP 标签页操作
    # ------------------------------------------------------------------

    def on_open_mcp_tab(self) -> None:
        self.nb.select(self.tab_mcp)
        self._refresh_mcp_tab()

    def mcp_sdk_ok(self) -> bool:
        from mwclient.mcp_manager import MCP_AVAILABLE
        if not MCP_AVAILABLE:
            self.bus.log("ERR", "未安装 mcp SDK（pip install mcp），无法连接 MCP 服务器。", "[MCP]")
            return False
        return True

    def _log_mcp(self, text: str, tag: str = "info") -> None:
        self.mcp_view.configure(state="normal")
        self.mcp_view.insert("end", text + "\n", tag)
        self.mcp_view.configure(state="disabled")
        self.mcp_view.see("end")

    def _mcp_mgr(self):
        """返回 MCP 管理器；不可用时返回 None 并记录日志。"""
        try:
            if self.asst.mcp is None:
                self.bus.log("ERR", "MCP 管理器初始化失败（未安装 mcp SDK 或依赖异常）。", "[MCP]")
                return None
            return self.asst.mcp
        except AttributeError:
            self.bus.log("ERR", "客户端不支持 MCP（assistant 未初始化 mcp）。", "[MCP]")
            return None

    def _refresh_mcp_tab(self, *args: Any) -> None:
        if not hasattr(self, "mcp_tree"):
            return
        # 清空树
        for i in self.mcp_tree.get_children():
            self.mcp_tree.delete(i)
        mgr = self._mcp_mgr()
        if mgr:
            # 先从数据库重新加载（GUI 可能落后于外部/文件变更）
            try:
                mgr.reload()
            except Exception:
                pass
        try:
            servers = mgr.list_servers() if mgr else []
        except Exception:
            servers = []
        for s in servers:
            self.mcp_tree.insert("", "end", iid=s["name"], values=(
                s["name"], s.get("command", ""), " ".join(s.get("args") or []),
                "✔" if s.get("enabled", False) else "✘",
                s.get("tools_count", 0), s.get("description", "")))
        if mgr is None:
            self.mcp_status.set("MCP 管理器不可用（请检查 mcp SDK 安装）")
        else:
            from mwclient.mcp_manager import MCP_AVAILABLE
            if not MCP_AVAILABLE:
                self.mcp_status.set("MCP SDK 未安装 — 请先运行：pip install mcp")
            else:
                n = len(servers)
                self.mcp_status.set(f"MCP 可用 · 已配置 {n} 个服务器")
        self._refresh_mcp_tools()

    def _refresh_mcp_tools(self) -> None:
        if not hasattr(self, "mcp_tool_tree"):
            return
        sel = self.mcp_tree.selection()
        if not sel:
            return
        name = sel[0]
        for i in self.mcp_tool_tree.get_children():
            self.mcp_tool_tree.delete(i)
        mgr = self._mcp_mgr()
        if not mgr:
            return
        # 从缓存读取；若无则尝试发现一次
        tools = mgr._tools_cache.get(name)
        if tools is None:
            tools = mgr.discover_tools(name)
        for t in tools:
            fn = t.get("function", {})
            self.mcp_tool_tree.insert("", "end", values=(
                fn.get("name", "?"), fn.get("description", "")))

    def on_mcp_add(self) -> None:
        if not self.mcp_sdk_ok():
            return
        if not self._mcp_mgr():
            return
        McpDialog(self, None)

    def on_mcp_edit(self) -> None:
        sel = self.mcp_tree.selection()
        if not sel:
            self.bus.log("WARN", "请先选择要编辑的 MCP 服务器。", "[MCP]")
            return
        if not self.mcp_sdk_ok():
            return
        mgr = self._mcp_mgr()
        if not mgr:
            return
        cfg = mgr._servers.get(sel[0])
        if cfg:
            McpDialog(self, dict(cfg))

    def _mcp_selected_name(self) -> str | None:
        sel = self.mcp_tree.selection()
        return sel[0] if sel else None

    def on_mcp_toggle(self) -> None:
        name = self._mcp_selected_name()
        if not name:
            self.bus.log("WARN", "请先选择服务器。", "[MCP]")
            return
        mgr = self._mcp_mgr()
        if not mgr:
            return
        cfg = mgr._servers[name]
        new_state = not cfg.get("enabled", False)
        mgr.set_enabled(name, new_state)
        # 状态切换后清缓存，下次调用重新发现
        mgr.clear_cache(name)
        self._refresh_mcp_tab()
        self.bus.log("OK", f"MCP 服务器 {name} 已{'启用' if new_state else '停用'}。", "[MCP]")

    def on_mcp_delete(self) -> None:
        name = self._mcp_selected_name()
        if not name:
            self.bus.log("WARN", "请先选择服务器。", "[MCP]")
            return
        ret = self.tk.messagebox.askyesno(
            "删除 MCP 服务器", f"确定要删除服务器「{name}」吗？\n（不会卸载其程序，仅移除配置）",
            parent=self.root)
        if not ret:
            return
        mgr = self._mcp_mgr()
        if not mgr:
            return
        mgr.remove_server(name)
        self._refresh_mcp_tab()
        self.bus.log("OK", f"MCP 服务器 {name} 已删除。", "[MCP]")

    def on_mcp_discover(self) -> None:
        name = self._mcp_selected_name()
        if not name:
            self.bus.log("WARN", "请先选择服务器。", "[MCP]")
            return
        mgr = self._mcp_mgr()
        if not mgr:
            return
        self._log_mcp(f"⟳ 正在发现 {name} 的工具清单……", "info")
        self.bus.log("INFO", f"正在发现 MCP 服务器 {name} 的工具", "[MCP]")

        def worker() -> None:
            try:
                tools = mgr.discover_tools(name)
            except Exception as exc:  # noqa: BLE001
                self.bus.event("mcp_log", f"发现工具失败：{exc}", )
                return
            self.bus.event("mcp_discovered", {"name": name, "tools": tools})
        threading.Thread(target=worker, daemon=True).start()

    def on_mcp_open_market(self) -> None:
        """打开 MCP 官方工具市场页面。"""
        import webbrowser
        url = "https://github.com/modelcontextprotocol/servers"
        webbrowser.open(url)
        self.bus.log("INFO", f"已打开 MCP 官方服务器市场：{url}", "[MCP]")
        self._log_mcp("打开 MCP 官方服务器市场：\n"
                      "    https://github.com/modelcontextprotocol/servers\n"
                      "选好服务器后，在本页「＋ 添加服务器」中填入 command/args 即可。\n"
                      "常用示例：\n"
                      "  • 文件系统  npx -y @modelcontextprotocol/server-filesystem D:/", "info")

    def _on_mcp_event(self, name: str, payload: Any) -> None:
        if name == "mcp_discovered":
            data = payload or {}
            tools = data.get("tools") or []
            sname = data.get("name", "?")
            ok = len(tools)
            self._log_mcp(f"✔ {sname} 发现 {ok} 个工具：" +
                          ", ".join(t["function"]["name"] for t in tools[:20])
                          + (" …" if ok > 20 else ""), "ok" if ok else "err")
            self._refresh_mcp_tab()
        elif name == "mcp_log":
            self._log_mcp(str(payload), "err")

    # ------------------------------------------------------------------
    # 测试标签页
    # ------------------------------------------------------------------

    def _build_test_tab(self) -> None:
        tk = self.tk
        ttk = self.ttk
        from tkinter import scrolledtext

        top = ttk.Frame(self.tab_test)
        top.pack(fill="x")
        ttk.Button(top, text="▶▶ 运行全部自检（A-H）",
                   command=self.on_run_selftest).pack(side="left")
        ttk.Button(top, text="⚡ 快速冒烟", command=self.on_run_smoke).pack(side="left", padx=6)
        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Label(top, text="分组：").pack(side="left")
        self.group_vars: dict[str, Any] = {}
        for key, label in (("A", "基础"), ("B", "服务"), ("C", "对话"), ("D", "多会话"),
                           ("E", "上下文"), ("F", "记忆"), ("G", "定时"), ("H", "整合")):
            var = tk.BooleanVar(value=True)
            self.group_vars[key] = var
            ttk.Checkbutton(top, text=f"{key} {label}", variable=var).pack(side="left", padx=2)
        self.offline_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="离线模式", variable=self.offline_var).pack(side="left", padx=8)

        self.test_summary = tk.StringVar(value="尚未运行自检")
        tk.Label(self.tab_test, textvariable=self.test_summary, bg="#1e1e24",
                 fg="#e0a33a", font=("Microsoft YaHei UI", 10, "bold"),
                 anchor="w").pack(fill="x", pady=6)

        self.test_view = scrolledtext.ScrolledText(
            self.tab_test, wrap="word", bg="#14141a", fg="#d4d4d4",
            font=("Consolas", 9), relief="flat", state="disabled")
        self.test_view.pack(fill="both", expand=True)
        self.test_view.tag_config("pass", foreground="#4ec9a0")
        self.test_view.tag_config("fail", foreground="#f26b5e")
        self.test_view.tag_config("head", foreground="#c9a4ff",
                                  font=("Consolas", 9, "bold"))
        self.test_view.tag_config("info", foreground="#8ab4d8")

    # ------------------------------------------------------------------
    # 设置标签页
    # ------------------------------------------------------------------

    def _build_settings_tab(self) -> None:
        tk = self.tk
        ttk = self.ttk
        from tkinter import scrolledtext
        grid = ttk.Frame(self.tab_settings)
        grid.pack(fill="x", pady=4)
        self.set_vars: dict[str, Any] = {}

        def row(label: str, key: str, kind: str = "str", hint: str = "") -> None:
            r = ttk.Frame(grid)
            r.pack(fill="x", pady=2)
            ttk.Label(r, text=label, width=26, anchor="w").pack(side="left")
            var = tk.StringVar()
            self.set_vars[key] = var
            if kind == "bool":
                ttk.Checkbutton(r, variable=var, onvalue="1", offvalue="0").pack(side="left")
            else:
                tk.Entry(r, textvariable=var, bg="#1c1c24", fg="#e6e6e6",
                         insertbackground="#e6e6e6", relief="flat", width=34).pack(side="left")
            if hint:
                ttk.Label(r, text=hint, foreground="#8b98a9").pack(side="left", padx=8)

        row("服务地址", "api_base", hint="本地 8788 服务地址，如 http://127.0.0.1:8788")
        row("上游模型 API 地址", "llm_api_base",
            hint="OpenAI 兼容接口地址，如 https://api.deepseek.com；留空则走本地服务")
        row("API Key", "api_key", hint="上游接口的 Bearer Key（可留空）")
        row("服务端口", "service_port", hint="服务端自动拉起时使用（客户端不启动服务端）")
        row("模型", "model", hint="可直接填写，或从下方下拉选择")

        # 模型下拉选择（从上游/服务端实时拉取全部模型，支持手工输入）
        pick = ttk.Frame(grid)
        pick.pack(fill="x", pady=2)
        ttk.Label(pick, text="选择模型", width=26, anchor="w").pack(side="left")
        self.model_combo = ttk.Combobox(pick, width=44, state="normal")
        self.model_combo.pack(side="left")
        ttk.Button(pick, text="⟳ 刷新模型",
                   command=self.on_load_models).pack(side="left", padx=8)
        ttk.Button(pick, text="应用为当前模型",
                   command=self.on_apply_model).pack(side="left")
        self.model_combo.bind("<<ComboboxSelected>>", lambda e: self.on_apply_model())
        self.model_combo.bind("<Return>", lambda e: self.on_apply_model())
        row("max_tokens", "max_tokens")
        row("temperature", "temperature", hint="开区间 (0,2)")
        row("上下文窗口", "context_window", hint="token 预算")
        row("保留最近消息数", "keep_recent")
        row("裁剪时生成摘要", "summarize_on_trim", "bool")
        row("注入长期记忆", "inject_memory", "bool")
        row("注入记忆条数", "memory_inject_limit")
        row("自动提取记忆", "auto_extract_memory", "bool")
        row("每 N 轮提取一次", "extract_every_turns")
        row("调度轮询间隔(秒)", "scheduler_tick")

        btns = ttk.Frame(self.tab_settings)
        btns.pack(fill="x", pady=8)
        ttk.Button(btns, text="保存设置", command=self.on_save_settings).pack(side="left")
        ttk.Button(btns, text="恢复默认", command=self.on_reset_settings).pack(side="left", padx=6)
        ttk.Button(btns, text="查看数据库路径", command=self.on_show_db_path).pack(side="left", padx=6)
        ttk.Button(btns, text="统计信息", command=self.on_show_stats).pack(side="left", padx=6)

        self.set_view = scrolledtext.ScrolledText(
            self.tab_settings, wrap="word", bg="#14141a", fg="#c9d5e2",
            font=("Consolas", 9), relief="flat", height=8, state="disabled")
        self.set_view.pack(fill="both", expand=True, pady=(4, 0))

    # ------------------------------------------------------------------
    # 日志标签页
    # ------------------------------------------------------------------

    def _build_log_tab(self) -> None:
        tk = self.tk
        ttk = self.ttk
        from tkinter import scrolledtext
        self.log = scrolledtext.ScrolledText(
            self.tab_log, wrap="none", bg="#14141a", fg="#d4d4d4",
            insertbackground="#d4d4d4", font=("Consolas", 10),
            relief="flat", state="disabled")
        self.log.pack(fill="both", expand=True)
        for level, color in LOG_COLORS.items():
            self.log.tag_config(level, foreground=color)
        self.log.tag_config("TS", foreground="#5a6472")

    # ------------------------------------------------------------------
    # 事件泵与日志
    # ------------------------------------------------------------------

    def _schedule_pump(self) -> None:
        self.root.after(110, self._pump)

    def _pump(self) -> None:
        for kind, payload in self.bus.drain():
            if kind == "log":
                self._append_log(payload)
            else:
                self._handle_event(kind, payload)
        self._schedule_pump()

    def _append_log(self, ev: LogEvent) -> None:
        ts = time.strftime("%H:%M:%S")
        prefix = f"{ts} " + (f"{ev.tag} " if ev.tag else "")
        line = prefix + ev.text
        if self._logfh:
            try:
                self._logfh.write(line + "\n")
            except OSError:
                pass
        self.log.configure(state="normal")
        self.log.insert("end", prefix, "TS")
        self.log.insert("end", f"{ev.text}\n",
                        ev.level if ev.level in LOG_COLORS else "INFO")
        self.log.configure(state="disabled")
        self.log.see("end")
        self._log_count += 1
        if self._log_count % 10 == 0:
            self._update_stats()

    def _handle_event(self, name: str, payload: Any) -> None:
        if name == "context_plan":
            self._show_context_plan(payload)
        elif name == "service_ready":
            self.svc_var.set(f"服务：可用 {self.asst.cfg.api_base}")
            self._update_stats()
        elif name == "conversation_updated":
            if payload == self.current_conv:
                self._render_conversation(payload)
            self._refresh_conversations()
        elif name == "memory_added":
            self._refresh_memories()
        elif name in ("test_progress", "test_done"):
            pass
        elif name == "schedule_changed":
            self._refresh_schedules()
        elif name in ("mcp_discovered", "mcp_log"):
            self._on_mcp_event(name, payload)

    def _update_stats(self) -> None:
        st = self.store.stats()
        self.stats_var.set(
            f"会话 {st['conversations']} · 消息 {st['messages']} · "
            f"记忆 {st['memories']} · 定时 {st['schedules']} · 日志 {self._log_count}"
        )

    # ------------------------------------------------------------------
    # 服务操作
    # ------------------------------------------------------------------

    def on_connect_service(self) -> None:
        """连接服务端（客户端不启动服务端，只做连接探测）。"""
        self.bus.log("SYS", "用户操作：连接服务端", "[UI]")
        threading.Thread(target=self._connect_worker, daemon=True).start()

    def _connect_worker(self) -> None:
        ok = self.asst.ensure_service()
        # 无论成败都更新状态栏标签（避免停留在"未探测"）
        if ok:
            self.bus.log("OK", f"已连接服务端：{self.asst.cfg.api_base}", "[UI]")
            self.bus.log("INFO", json.dumps(self.asst.service_status(),
                                            ensure_ascii=False)[:300], "[健康]")
            self._svc_set_ready()
            self.bus.event("service_ready", None)
        else:
            self.bus.log(
                "ERR",
                "未连接到服务端。请先启动独立服务端程序：\n"
                f"    python server.py --gui --port {self.asst.cfg.service_port}\n"
                "（服务端是独立应用，客户端不再代为启动。）",
                "[UI]")
            self._svc_set_unavailable()

    def _svc_set_ready(self) -> None:
        """状态栏置为服务可用（UI 线程安全）。"""
        try:
            self.root.after(0, lambda: self.svc_var.set(
                f"服务：可用 {self.asst.cfg.api_base}"))
        except Exception:  # noqa: BLE001
            pass

    def _svc_set_unavailable(self) -> None:
        """状态栏置为服务不可用（UI 线程安全）。"""
        try:
            self.root.after(0, lambda: self.svc_var.set("服务：不可用"))
        except Exception:  # noqa: BLE001
            pass

    def on_health(self) -> None:
        self.bus.log("SYS", "用户操作：健康检查", "[UI]")

        def worker() -> None:
            if not self.asst.ensure_service():
                self.bus.log("ERR", "服务不可用。", "[健康]")
                return
            st = self.asst.service_status()
            self.bus.log("INFO", f"服务状态：{json.dumps(st, ensure_ascii=False)[:300]}",
                         "[健康]")
            up = st.get("upstream") or {}
            if st.get("health_ok"):
                self.bus.log(
                    "OK",
                    f"健康检查通过：上游端口 {up.get('endpoint', {}).get('port')}，"
                    f"路由模型 {up.get('probeRoutedModel')}", "[健康]")
            else:
                self.bus.log("ERR", "健康检查未通过。", "[健康]")

        threading.Thread(target=worker, daemon=True).start()

    def on_refresh_all(self) -> None:
        self._refresh_conversations()
        self._refresh_memories()
        self._refresh_schedules()
        self._update_stats()
        self.bus.log("INFO", "已刷新列表。", "[UI]")

    # ------------------------------------------------------------------
    # 对话操作
    # ------------------------------------------------------------------

    def _sched_bound_convs(self) -> dict[int, list[str]]:
        """返回 {conv_id: [任务名...]}，标识被定时任务绑定的会话。"""
        bound: dict[int, list[str]] = {}
        for s in self.asst.scheduler.list():
            cid = s.get("conv_id")
            if cid:
                bound.setdefault(cid, []).append(str(s.get("name") or s["id"]))
        return bound

    def _refresh_conversations(self) -> None:
        convs = self.store.list_conversations(include_archived=self.archived_var.get())
        bound = self._sched_bound_convs()
        self.chat_conv_list.delete(0, "end")
        for c in convs:
            mark = " ⏱" if c["id"] in bound else ""
            self.chat_conv_list.insert("end", f"[{c['id']}] {c['title'][:18]}{mark}")
        self.conv_tree.delete(*self.conv_tree.get_children())
        # 批量获取 token，避免每个会话一次连接查询（N+1）
        conv_ids = [c["id"] for c in convs]
        tokens_map = self.store.conversation_tokens_batch(conv_ids)
        for c in convs:
            title = c["title"]
            if c["id"] in bound:
                title = f"{title} ⏱存在定时任务"
            self.conv_tree.insert("", "end", values=(
                c["id"], title, c["message_count"], tokens_map.get(c["id"], 0),
                "有" if c.get("summary") else "无",
                time.strftime("%m-%d %H:%M", time.localtime(c["updated_at"])),
            ))
        if self.current_conv is None and convs:
            self._select_conversation(convs[0]["id"])

    def _select_conversation(self, conv_id: int) -> None:
        self.current_conv = conv_id
        conv = self.store.get_conversation(conv_id) or {}
        bound = self._sched_bound_convs()
        sched_mark = "⏱ 存在定时任务" if conv_id in bound else ""
        title = conv.get('title', '')
        self.conv_title_var.set(
            f"📁 会话 #{conv_id}：{title}"
            + (f"   [{sched_mark}]" if sched_mark else ""))
        self.chat_status.set(
            f"当前会话 #{conv_id}：{title}"
            f"{('（' + sched_mark + '）') if sched_mark else ''}"
            f"（消息 {self.store.count_messages(conv_id)} 条）")
        # 同步列表选中（含标记匹配）
        convs = self.store.list_conversations(
            include_archived=self.archived_var.get())
        for idx, c in enumerate(convs):
            if c["id"] == conv_id:
                self.chat_conv_list.selection_clear(0, "end")
                self.chat_conv_list.selection_set(idx)
                break
        self._render_conversation(conv_id)
        self.on_refresh_context()

    def on_chat_conv_select(self, _event=None) -> None:
        sel = self.chat_conv_list.curselection()
        if not sel:
            return
        convs = self.store.list_conversations(include_archived=self.archived_var.get())
        idx = sel[0]
        if 0 <= idx < len(convs):
            self._select_conversation(convs[idx]["id"])

    def on_switch_from_tree(self) -> None:
        sel = self.conv_tree.selection()
        if sel:
            values = self.conv_tree.item(sel[0], "values")
            self._select_conversation(int(values[0]))

    @staticmethod
    def _msg_ts(ts: float) -> str:
        """消息时间戳 → 友好的日期时间显示。"""
        return time.strftime("%m-%d %H:%M:%S", time.localtime(ts))

    #: 对话视图单次渲染的最大消息条数（超出只渲染最近的，避免超大历史卡死 UI）
    RENDER_MSG_LIMIT = 300

    def _render_conversation(self, conv_id: int) -> None:
        tk = self.tk
        view = self.chat_view
        view.configure(state="normal")
        view.delete("1.0", "end")
        conv = self.store.get_conversation(conv_id) or {}
        view.insert("end", f"── 会话 #{conv_id}：{conv.get('title', '')} ──\n\n", "meta")
        if conv.get("system"):
            view.insert("end", f"[系统提示] {conv['system']}\n\n", "sys")
        if conv.get("summary"):
            view.insert("end", f"[历史摘要] {conv['summary']}\n\n", "meta")
        total = self.store.count_messages(conv_id)
        # 超长会话限量渲染：只显示最近 RENDER_MSG_LIMIT 条，保留对账提示
        if total > self.RENDER_MSG_LIMIT:
            msgs = self.store.get_messages(conv_id, limit=self.RENDER_MSG_LIMIT)
            view.insert(
                "end",
                f"… 共 {total} 条消息，仅显示最近 {self.RENDER_MSG_LIMIT} 条"
                f"（会话历史仍完整保留）…\n\n",
                "meta")
        else:
            msgs = self.store.get_messages(conv_id)
        for m in msgs:
            role = m["role"]
            ts = m.get("created_at") or 0
            ts_txt = self._msg_ts(ts) if ts else "——"
            if role == "user":
                view.insert("end", "🙂 我：", "user")
            elif role == "assistant":
                view.insert("end", "🤖 AI：", "ai")
            else:
                view.insert("end", f"{role}：", "sys")
            view.insert("end", f"{m['content']}\n")
            view.insert("end", f"    ⏱ {ts_txt}", "meta")
            if m.get("reasoning"):
                view.insert("end", f"  （思维链 {len(m['reasoning'])} 字）\n", "meta")
            meta = m.get("meta") or {}
            if meta.get("elapsed"):
                view.insert("end", f"  [{meta['elapsed']}s, {m.get('tokens', 0)} token]\n",
                            "meta")
            view.insert("end", "\n")
        view.configure(state="disabled")
        view.see("end")

    def on_send(self) -> None:
        text = self.chat_input.get("1.0", "end").strip()
        if not text:
            return
        if self.streaming:
            self.bus.log("WARN", "正在生成中，请稍候或先停止。", "[UI]")
            return
        if not self.current_conv:
            self.current_conv = self.asst.conversations.new_conversation()
            self._refresh_conversations()
        self.chat_input.delete("1.0", "end")
        conv_id = self.current_conv
        stream = True  # 需求：大模型输出固定采用流式输出
        self.streaming = True
        self._cancel_flag = False
        self.btn_send.state(["disabled"])
        self.chat_status.set("正在生成…")
        threading.Thread(target=self._send_worker, args=(conv_id, text, stream),
                         daemon=True).start()

    def _send_worker(self, conv_id: int, text: str, stream: bool) -> None:
        view = self.chat_view
        try:
            self.bus.log("STEP", f"发送消息（会话 #{conv_id}）：{text[:60]}",
                         "[对话]")

            def append_user() -> None:
                view.configure(state="normal")
                view.insert("end", "🙂 我：", "user")
                view.insert("end", f"{text}\n")
                view.insert("end", f"    ⏱ {self._msg_ts(time.time())}\n\n", "meta")
                view.configure(state="disabled")
                view.see("end")

            self.bus.event("ui_append_user", None)
            self.root.after(0, append_user)

            if stream:
                reasoning_chars = {"n": 0}
                content_started = {"n": False}

                def on_delta(chunk: str) -> None:
                    # 正文增量：标记正文已开始，直接逐字追加
                    content_started["n"] = True
                    self.root.after(0, lambda: self._append_stream(chunk, first=True))

                def on_reasoning(chunk: str) -> None:
                    # 思维链增量：正文出现前显示「思考中…」，限频避免刷屏
                    reasoning_chars["n"] += len(chunk)
                    if not content_started["n"]:
                        self.root.after(0, self._show_thinking)

                self.root.after(0, self._start_stream_bubble)
                result, _ = self.asst.send(conv_id, text, stream=True,
                                           on_delta=on_delta,
                                           on_reasoning=on_reasoning,
                                           cancel=lambda: self._cancel_flag)
                # 流式结束：隐藏「思考中」，补时间戳与统计
                self.root.after(0, lambda: self._finish_stream_bubble(
                    result, reasoning_chars=reasoning_chars["n"]))
            else:
                result, _ = self.asst.send(conv_id, text, stream=False)
                self.root.after(0, lambda: self._append_reply(result))

            if not result.ok:
                self.bus.log("ERR", f"对话失败：{result.error}", "[对话]")
                self.root.after(0, lambda: self._show_chat_error(result.error))
        finally:
            self.streaming = False
            self.root.after(0, self._on_send_done)

    def _start_stream_bubble(self) -> None:
        self.chat_view.configure(state="normal")
        self.chat_view.insert("end", "🤖 AI：", "ai")
        self._stream_start = self.chat_view.index("end-1c")
        self._stream_ts_start = time.time()
        self.chat_view.configure(state="disabled")
        self.chat_view.see("end")

    def _append_stream(self, chunk: str, first: bool) -> None:
        view = self.chat_view
        view.configure(state="normal")
        # 正文开始时，移除「思考中」占位提示
        if first and self._thinking_tag:
            self._clear_thinking()
        view.insert("end", chunk, "ai")
        view.configure(state="disabled")
        view.see("end")

    def _show_thinking(self) -> None:
        """在正文出现前的思考阶段显示占位提示（幂等：只插入一次）。"""
        if self._thinking_tag:
            return
        view = self.chat_view
        view.configure(state="normal")
        self._thinking_tag = "thinking"
        view.insert("end", "🤔 思考中…\n", self._thinking_tag)
        view.configure(state="disabled")
        view.see("end")

    def _clear_thinking(self) -> None:
        """移除思考占位提示（流式正文开始或结束时调用）。"""
        if not self._thinking_tag:
            return
        view = self.chat_view
        view.configure(state="normal")
        # 从结尾删到最后插入的思考占位
        idx = view.search("🤔 思考中…", "end-1c", backwards=True)
        if idx:
            view.delete(idx, f"{idx} + 6c")
        self._thinking_tag = ""
        view.configure(state="disabled")

    def _finish_stream_bubble(self, result, *, reasoning_chars: int = 0) -> None:
        """流式结束时补上时间戳与统计信息。"""
        view = self.chat_view
        view.configure(state="normal")
        # 若正文从未出现（仅思考或失败），清理占位
        self._clear_thinking()
        view.insert("end", f"\n    ⏱ {self._msg_ts(self._stream_ts_start)}", "meta")
        if result.reasoning or reasoning_chars:
            view.insert("end",
                        f"  （思维链 {max(len(result.reasoning or ''), reasoning_chars)} 字）\n",
                        "meta")
        if getattr(result, "elapsed", None):
            usage = result.usage or {}
            view.insert("end", f"  [{result.elapsed:.1f}s, "
                               f"{usage.get('total_tokens', 0)} token, "
                               f"finish={result.finish}]\n", "meta")
        view.insert("end", "\n", "meta")
        view.configure(state="disabled")
        view.see("end")

    def _append_reply(self, result) -> None:
        view = self.chat_view
        view.configure(state="normal")
        view.insert("end", "🤖 AI：", "ai")
        view.insert("end", f"{result.content}\n")
        view.insert("end", f"    ⏱ {self._msg_ts(time.time())}", "meta")
        if result.reasoning:
            view.insert("end", f"  （思维链 {len(result.reasoning)} 字）\n", "meta")
        view.insert("end", f"  [{result.elapsed:.1f}s, "
                           f"{result.usage.get('total_tokens', 0)} token, "
                           f"finish={result.finish}]\n\n", "meta")
        view.configure(state="disabled")
        view.see("end")

    def _show_chat_error(self, error: str) -> None:
        view = self.chat_view
        view.configure(state="normal")
        view.insert("end", f"⚠ {error}\n\n", "err")
        view.configure(state="disabled")
        view.see("end")

    def _on_send_done(self) -> None:
        self.btn_send.state(["!disabled"])
        self.chat_status.set("就绪")
        self._refresh_conversations()
        self._refresh_memories()
        self.on_refresh_context()
        self._update_stats()

    def on_cancel_stream(self) -> None:
        if self.streaming:
            self._cancel_flag = True
            self.bus.log("WARN", "已请求停止生成。", "[UI]")
            self.chat_status.set("已请求停止…")

    def on_new_conversation(self) -> None:
        conv_id = self.asst.conversations.new_conversation()
        self.bus.log("OK", f"已新建会话 #{conv_id}", "[UI]")
        self._refresh_conversations()
        self._select_conversation(conv_id)
        self.nb.select(self.tab_chat)

    def on_regenerate(self) -> None:
        if not self.current_conv or self.streaming:
            return
        self.bus.log("SYS", "用户操作：重新生成", "[UI]")
        self.streaming = True
        self.btn_send.state(["disabled"])
        threading.Thread(target=self._regen_worker, daemon=True).start()

    def _regen_worker(self) -> None:
        try:
            result, _ = self.asst.regenerate(self.current_conv)
            if not result.ok:
                self.bus.log("ERR", f"重新生成失败：{result.error}", "[对话]")
        finally:
            self.streaming = False
            self.root.after(0, self._on_send_done)

    def on_retry(self) -> None:
        if not self.current_conv or self.streaming:
            return
        self.bus.log("SYS", "用户操作：重试上一条", "[UI]")
        self.streaming = True
        self.btn_send.state(["disabled"])
        threading.Thread(target=self._retry_worker, daemon=True).start()

    def _retry_worker(self) -> None:
        try:
            result, _ = self.asst.retry_last(self.current_conv)
            if not result.ok:
                self.bus.log("ERR", f"重试失败：{result.error}", "[对话]")
        finally:
            self.streaming = False
            self.root.after(0, self._on_send_done)

    # ------------------------------------------------------------------
    # 会话管理操作
    # ------------------------------------------------------------------

    def _on_conv_shift_select(self, event) -> None:
        """Shift 点击时选中一段连续行（Treeview 默认不支持 Range 选择）。"""
        tree = self.conv_tree
        kids = tree.get_children()
        if not kids:
            return
        try:
            iid = tree.identify_row(event.y)
        except Exception:  # noqa: BLE001
            return
        if not iid:
            return
        # 找到当前焦点行与点击行之间的所有行
        sel = tree.selection()
        anchor = sel[0] if sel else kids[0]
        try:
            a, b = kids.index(anchor), kids.index(iid)
        except ValueError:
            return
        lo, hi = (a, b) if a <= b else (b, a)
        tree.selection_set(*kids[lo:hi + 1])
        tree.focus(iid)
        return "break"

    def on_rename_chat_conv(self) -> None:
        """从对话页左侧列表重命名当前选中的会话。"""
        conv_id = self.current_conv
        if not conv_id:
            self.bus.log("WARN", "请先选择一个会话。", "[会话]")
            return
        conv = self.store.get_conversation(conv_id) or {}
        from tkinter import simpledialog
        new_title = simpledialog.askstring(
            "重命名会话", f"会话 #{conv_id} 的新名称：",
            initialvalue=conv.get("title", ""))
        if new_title and new_title.strip():
            self.asst.conversations.rename(conv_id, new_title.strip())
            self.bus.log("OK", f"会话 #{conv_id} 已重命名为：{new_title.strip()}", "[会话]")
            self._refresh_conversations()
            self._select_conversation(conv_id)

    def on_rename_conversation(self) -> None:
        sel = self.conv_tree.selection()
        if not sel:
            return
        from tkinter import simpledialog
        conv_id = int(self.conv_tree.item(sel[0], "values")[0])
        conv = self.store.get_conversation(conv_id) or {}
        new_title = simpledialog.askstring("重命名会话", "新标题：",
                                           initialvalue=conv.get("title", ""))
        if new_title:
            self.asst.conversations.rename(conv_id, new_title)
            self.bus.log("OK", f"会话 #{conv_id} 已重命名", "[UI]")
            self._refresh_conversations()

    def on_delete_conversation(self) -> None:
        """批量删除会话：存在定时任务绑定的会话禁止删除并提示。

        在后台线程执行删除（避免主线程与调度器争锁导致界面卡死），
        删除期间禁用按钮，完成后回到主线程一次性刷新。
        """
        sel = self.conv_tree.selection()
        if not sel:
            self.bus.log("WARN", "请先选择要删除的会话（可多选）。", "[会话]")
            return
        from tkinter import messagebox
        conv_ids = [int(self.conv_tree.item(i, "values")[0]) for i in sel]
        # 检查是否有定时任务绑定（统一走 _sched_bound_convs）
        bound = self._sched_bound_convs()
        if bound:
            lines = []
            for cid in conv_ids:
                if cid in bound:
                    conv = self.store.get_conversation(cid) or {}
                    lines.append(f"  #{cid}（{conv.get('title', '')}）"
                                 f" ← 定时任务：{', '.join(bound[cid])}")
            if lines:
                messagebox.showwarning(
                    "存在定时任务绑定",
                    "以下会话被定时任务绑定，为保护任务连续性不可删除：\n\n"
                    + "\n".join(lines) + "\n\n请先在「定时任务」页停用/删除对应任务后再删除会话。")
                # 只删除未被绑定的会话
                deletable = [cid for cid in conv_ids if cid not in bound]
                if not deletable:
                    self.bus.log("WARN", "所选会话均被定时任务绑定，未执行删除。", "[会话]")
                    return
                conv_ids = deletable
        if not messagebox.askyesno(
                "批量删除会话",
                f"确认删除所选 {len(conv_ids)} 个会话及其全部消息？\n"
                f"会话 ID：{conv_ids}"):
            return

        import threading

        deleted_holder: list[int] = []

        def _do_delete() -> None:
            try:
                deleted = self.store.delete_conversations(conv_ids)
                deleted_holder.extend(deleted)
            except Exception as exc:  # noqa: BLE001
                self.bus.log("ERR", f"删除会话失败：{type(exc).__name__}: {exc}", "[会话]")
            self.root.after(0, _finish_delete, deleted_holder)

        def _finish_delete(deleted: list[int]) -> None:
            # 回到主线程：更新当前会话引用并刷新 UI
            if self.current_conv in deleted:
                self.current_conv = None
            self.bus.log("OK", f"已批量删除 {len(deleted)} 个会话：{deleted}", "[会话]")
            self._refresh_conversations()
            self._update_stats()
            if self.current_conv:
                self._render_conversation(self.current_conv)
            else:
                self.chat_view.configure(state="normal")
                self.chat_view.delete("1.0", "end")
                self.chat_view.configure(state="disabled")
            self.btn_delete_convs.configure(state="normal")

        self.btn_delete_convs.configure(state="disabled")
        self.bus.log("INFO", f"正在删除 {len(conv_ids)} 个会话（后台执行）…", "[会话]")
        threading.Thread(target=_do_delete, daemon=True).start()

    def on_archive_conversation(self) -> None:
        sel = self.conv_tree.selection()
        if not sel:
            return
        conv_id = int(self.conv_tree.item(sel[0], "values")[0])
        conv = self.store.get_conversation(conv_id) or {}
        new_state = not bool(conv.get("archived"))
        self.asst.conversations.archive(conv_id, new_state)
        self.bus.log("OK", f"会话 #{conv_id} {'已归档' if new_state else '已取消归档'}",
                     "[UI]")
        self._refresh_conversations()

    def on_clear_conversation(self) -> None:
        sel = self.conv_tree.selection()
        if not sel:
            return
        from tkinter import messagebox
        conv_id = int(self.conv_tree.item(sel[0], "values")[0])
        if not messagebox.askyesno("清空消息", f"确认清空会话 #{conv_id} 的全部消息？"):
            return
        self.asst.conversations.clear(conv_id)
        self.bus.log("OK", f"会话 #{conv_id} 消息已清空", "[UI]")
        self._refresh_conversations()
        if self.current_conv == conv_id:
            self._render_conversation(conv_id)

    # ------------------------------------------------------------------
    # 上下文操作
    # ------------------------------------------------------------------

    def on_refresh_context(self) -> None:
        if not self.current_conv:
            self.ctx_var.set("（未选择会话）")
            return
        conv = self.asst.conversations
        # 只构建一次上下文方案，报告与可视化视图复用，避免重复记忆检索
        plan = conv.build_context(self.current_conv)
        rep = {
            "conversation_id": self.current_conv,
            "message_count": self.store.count_messages(self.current_conv),
            "total_tokens_stored": self.store.conversation_tokens(
                self.current_conv),
            "input_budget": plan.budget,
            "used_tokens": plan.used_tokens,
            "usage_ratio": round(plan.usage_ratio, 4),
            "trimmed_count": plan.trimmed_count,
            "has_summary": plan.has_summary,
            "memory_count": plan.memory_count,
            "keep_recent": conv.cfg.keep_recent,
            "context_window": conv.cfg.context_window,
            "notes": plan.notes,
        }
        lines = [
            f"会话 #{rep['conversation_id']}",
            f"存储消息数      : {rep['message_count']}",
            f"已存 token      : {rep['total_tokens_stored']}",
            f"上下文窗口      : {rep['context_window']}",
            f"输入预算        : {rep['input_budget']}",
            f"本次将用 token  : {rep['used_tokens']}",
            f"预算使用率      : {rep['usage_ratio'] * 100:.1f}%",
            f"将裁剪消息      : {rep['trimmed_count']}",
            f"保留最近        : {rep['keep_recent']}",
            f"历史摘要        : {'有' if rep['has_summary'] else '无'}",
            f"注入记忆        : {rep['memory_count']}",
            f"备注            : {'；'.join(rep['notes']) or '—'}",
        ]
        self.ctx_var.set("\n".join(lines))
        self.ctx_bar["value"] = min(100, rep["usage_ratio"] * 100)
        self._show_context_plan(plan)

    # 上下文预览最多渲染的消息条数（与 _render_conversation 的
    # RENDER_MSG_LIMIT 策略对齐）：超长上下文只渲染代表性区间，
    # 避免 plan.messages 上百/上千条时 Text 控件被全量插入拖垮主线程。
    CTX_VIEW_MSG_LIMIT = 80

    def _show_context_plan(self, plan) -> None:
        view = self.ctx_view
        view.configure(state="normal")
        view.delete("1.0", "end")
        msgs = list(plan.messages or [])
        total = len(msgs)
        view.insert("end", f"共 {total} 条消息，"
                           f"估算 {plan.used_tokens} token / 预算 {plan.budget}\n"
                           f"{'─' * 60}\n")
        # 限量渲染：只显示前若干条 + 末尾最近 20 条（最新上下文最相关），
        # 中间用折叠提示占位，避免全量插入 Text 控件卡死 GUI 主线程。
        limit = self.CTX_VIEW_MSG_LIMIT
        if total > limit:
            head = msgs[:limit // 2]
            tail = msgs[-max(1, min(20, limit // 4)):]
            shown: list[tuple[int, dict]] = list(enumerate(head)) + \
                list(zip(range(total - len(tail), total), tail))
            view.insert(
                "end",
                f"… 共 {total} 条消息，仅预览 {len(shown)} 条"
                f"（头部 {limit // 2} 条 + 末尾 {len(tail)} 条）…\n\n",
                "meta")
        else:
            shown = list(enumerate(msgs))
        for i, m in shown:
            content = m.get("content")
            if isinstance(content, list):
                content = json.dumps(content, ensure_ascii=False)[:200]
            content = (content or "")[:300]
            view.insert("end", f"[{i}] {m['role']}: {content}\n\n")
        view.configure(state="disabled")

    def on_trim_context(self) -> None:
        if not self.current_conv:
            return
        ids = self.asst.conversations.trim(self.current_conv)
        if ids:
            self.bus.log("OK", f"已裁剪 {len(ids)} 条消息（id: {ids[:10]}…）", "[上下文]")
        else:
            self.bus.log("INFO", "当前无需裁剪。", "[上下文]")
        self.on_refresh_context()

    def on_make_summary(self) -> None:
        if not self.current_conv:
            return
        self.bus.log("STEP", "正在生成历史摘要…", "[上下文]")

        def worker() -> None:
            summary = self.asst.conversations.make_summary(
                self.current_conv, api_client=self.asst.client, cfg=self.asst.cfg)
            self.bus.log("OK", f"摘要已生成（{len(summary)} 字）：{summary[:120]}",
                         "[上下文]")
            self.root.after(0, self._render_conversation, self.current_conv)
            self.root.after(0, self.on_refresh_context)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # 记忆操作
    # ------------------------------------------------------------------

    def _refresh_memories(self, query: str = "") -> None:
        mems = (self.asst.memory.search(query, limit=200) if query
                else self.asst.memory.list(include_inactive=True))
        self.mem_tree.delete(*self.mem_tree.get_children())
        for m in mems:
            state = "" if m.get("active") else "（已停用）"
            self.mem_tree.insert("", "end", values=(
                m["id"], m.get("kind", "fact"), m.get("importance", 3),
                f"{m['content'][:120]}{state}", m.get("hits", 0), m.get("scope", "")))
        st = self.asst.memory.stats()
        self.mem_status.set(f"共 {st['total']} 条有效记忆（停用 {st['inactive']}），"
                            f"累计命中 {st['total_hits']} 次；类型："
                            f"{json.dumps(st['by_kind'], ensure_ascii=False)}")

    def on_search_memory(self) -> None:
        q = self.mem_query.get().strip()
        self.bus.log("INFO", f"检索记忆：{q or '（全部）'}", "[记忆]")
        self._refresh_memories(q)

    def on_add_memory(self) -> None:
        content = self.mem_new.get("1.0", "end").strip()
        if not content:
            return
        mid = self.asst.memory.add(content, kind=self.mem_kind.get(),
                                   importance=int(self.mem_imp.get()))
        if mid:
            self.bus.log("OK", f"已添加记忆 #{mid}", "[记忆]")
            self.mem_new.delete("1.0", "end")
        else:
            self.bus.log("WARN", "内容与已有记忆重复，已跳过。", "[记忆]")
        self._refresh_memories()

    def _selected_memory_id(self) -> int | None:
        sel = self.mem_tree.selection()
        if not sel:
            return None
        return int(self.mem_tree.item(sel[0], "values")[0])

    def on_edit_memory(self) -> None:
        mid = self._selected_memory_id()
        if mid is None:
            return
        from tkinter import simpledialog
        mems = [m for m in self.asst.memory.list(include_inactive=True) if m["id"] == mid]
        if not mems:
            return
        new_content = simpledialog.askstring("编辑记忆", "内容：",
                                             initialvalue=mems[0]["content"])
        if new_content:
            self.asst.memory.update(mid, content=new_content)
            self.bus.log("OK", f"记忆 #{mid} 已更新", "[记忆]")
            self._refresh_memories()

    def on_delete_memory(self) -> None:
        mid = self._selected_memory_id()
        if mid is None:
            return
        self.asst.memory.delete(mid)
        self.bus.log("OK", f"记忆 #{mid} 已删除", "[记忆]")
        self._refresh_memories()

    def on_toggle_memory(self) -> None:
        mid = self._selected_memory_id()
        if mid is None:
            return
        mems = [m for m in self.asst.memory.list(include_inactive=True) if m["id"] == mid]
        if not mems:
            return
        self.asst.memory.set_active(mid, not bool(mems[0].get("active")))
        self.bus.log("OK", f"记忆 #{mid} 状态已切换", "[记忆]")
        self._refresh_memories()

    def on_auto_extract(self) -> None:
        if not self.current_conv:
            return
        self.bus.log("STEP", "正在从当前会话提取长期记忆…", "[记忆]")

        def worker() -> None:
            added = self.asst.memory.extract_from_conversation(
                self.current_conv, api_client=self.asst.client)
            self.bus.log("OK" if added else "INFO",
                         f"提取完成，新增 {len(added)} 条记忆", "[记忆]")
            self.root.after(0, self._refresh_memories)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # 定时任务操作
    # ------------------------------------------------------------------

    def _refresh_schedules(self) -> None:
        self.sched_tree.delete(*self.sched_tree.get_children())
        for s in self.asst.scheduler.list():
            nxt = s.get("next_run") or 0
            conv_txt = self._sched_conv_text(s)
            # once 任务已执行完（next_run 远未来）：显示「已执行」
            if s.get("trigger_kind") == "once" and nxt >= FAR_FUTURE_TS:
                nxt_txt = "已执行"
            else:
                nxt_txt = (time.strftime("%m-%d %H:%M:%S", time.localtime(nxt))
                           if nxt else "—")
            self.sched_tree.insert("", "end", values=(
                s["id"], s["name"], conv_txt,
                describe_trigger(s["trigger_kind"], s.get("trigger_expr") or {}),
                nxt_txt,
                "启用" if s.get("enabled") else "停用",
                s.get("run_count", 0), s.get("fail_count", 0)))
        self._refresh_runs()

    def _sched_conv_text(self, s: dict[str, Any]) -> str:
        """定时任务的会话列文字：新建专属 → 专属；复用 → #ID 名称；无 → —。"""
        if s.get("conv_mode") == "new":
            return "新建专属"
        cid = s.get("conv_id")
        if not cid:
            return "—"
        conv = self.store.get_conversation(cid) or {}
        title = conv.get("title") or ""
        return f"#{cid} {title[:20]}" if title else f"#{cid}"

    def _selected_schedule_id(self) -> int | None:
        sel = self.sched_tree.selection()
        if not sel:
            return None
        return int(self.sched_tree.item(sel[0], "values")[0])

    def _selected_schedule_ids(self) -> list[int]:
        """返回当前选中的所有定时任务 id（支持 Ctrl/Shift 多选）。"""
        sel = self.sched_tree.selection()
        if not sel:
            return []
        ids: list[int] = []
        for item in sel:
            vals = self.sched_tree.item(item, "values")
            if vals:
                try:
                    ids.append(int(vals[0]))
                except (ValueError, IndexError):
                    continue
        # 去重并保持顺序
        return list(dict.fromkeys(ids))

    def _refresh_runs(self) -> None:
        sid = self._selected_schedule_id()
        self.run_tree.delete(*self.run_tree.get_children())
        for r in self.asst.scheduler.runs(sid, limit=60):
            elapsed = ""
            if r.get("ended_at") and r.get("started_at"):
                elapsed = f"{r['ended_at'] - r['started_at']:.1f}s"
            text = r.get("output") or r.get("error") or ""
            started = r.get("started_at")
            start_txt = time.strftime("%m-%d %H:%M:%S",
                                      time.localtime(started)) if started else "—"
            self.run_tree.insert("", "end", values=(
                r["id"], r["status"], start_txt, elapsed,
                " ".join(str(text).split())[:160]))

    def on_new_schedule(self) -> None:
        dlg = ScheduleDialog(self)
        self.root.wait_window(dlg.top)
        if not dlg.result:
            return
        r = dlg.result
        sid = self.asst.scheduler.create(
            r["name"], r["prompt"], r["trigger_kind"], r["trigger_expr"],
            conv_mode=r["conv_mode"],
            conv_id=r.get("conv_id") if r["conv_mode"] == "reuse" else None)
        self.bus.log("OK", f"已创建定时任务 #{sid}：{r['name']}", "[定时]")
        self._refresh_schedules()
        self._update_stats()

    def on_edit_schedule(self) -> None:
        """修改已有的定时任务（名称、提示词、触发规则、执行会话）。"""
        sid = self._selected_schedule_id()
        if sid is None:
            self.bus.log("WARN", "请先选择一个定时任务。", "[定时]")
            return
        sched = self.store.get_schedule(sid)
        if not sched:
            return
        dlg = ScheduleDialog(self, schedule=sched)
        self.root.wait_window(dlg.top)
        if not dlg.result:
            return
        r = dlg.result
        fields: dict[str, Any] = {
            "name": r["name"],
            "prompt": r["prompt"],
            "trigger_kind": r["trigger_kind"],
            "trigger_expr": r["trigger_expr"],
            "conv_mode": r["conv_mode"],
        }
        # 会话模式切换时同步 conv_id（使用对话框下拉选中的会话）
        if r["conv_mode"] == "reuse":
            fields["conv_id"] = r.get("conv_id") or sched.get("conv_id")
        self.asst.scheduler.update(sid, **fields)
        self.bus.log(
            "OK",
            f"已修改定时任务 #{sid}：{r['name']}（"
            f"{describe_trigger(r['trigger_kind'], r['trigger_expr'])}）",
            "[定时]")
        self._refresh_schedules()

    def on_run_now(self) -> None:
        sid = self._selected_schedule_id()
        if sid is None:
            return
        if self.asst.scheduler.run_now(sid):
            self.bus.log("STEP", f"已触发任务 #{sid} 立即执行", "[定时]")
            self.root.after(2000, self._refresh_runs)
            self.root.after(6000, self._refresh_runs)
            self.root.after(20000, self._refresh_runs)
        else:
            self.bus.log("WARN", f"任务 #{sid} 正在执行中。", "[定时]")

    def on_toggle_schedule(self) -> None:
        sid = self._selected_schedule_id()
        if sid is None:
            return
        s = self.store.get_schedule(sid)
        if not s:
            return
        self.asst.scheduler.enable(sid, not bool(s.get("enabled")))
        self.bus.log("OK", f"任务 #{sid} 已{'启用' if not s.get('enabled') else '停用'}",
                     "[定时]")
        self._refresh_schedules()

    def _batch_set_enabled(self, enabled: bool) -> int:
        """对当前选中的任务批量设置启用/停用，返回操作数量。"""
        ids = self._selected_schedule_ids()
        if not ids:
            self.bus.log("WARN", "请先选择一个或多个定时任务。", "[定时]")
            return 0
        changed = 0
        for sid in ids:
            s = self.store.get_schedule(sid)
            if not s:
                continue
            # 已是目标状态则跳过（如全部启用时跳过已启用的）
            if bool(s.get("enabled")) == enabled:
                continue
            self.asst.scheduler.enable(sid, enabled)
            changed += 1
        if changed:
            action = "启用" if enabled else "停用"
            self.bus.log("OK", f"已{action} {changed} 个定时任务："
                               f"{', '.join('#' + str(i) for i in ids)}", "[定时]")
        else:
            action = "启用" if enabled else "停用"
            self.bus.log("INFO",
                         f"所选任务均已处于「{action}」状态，无需操作。", "[定时]")
        self._refresh_schedules()
        return changed

    def on_batch_enable(self) -> None:
        """批量启用选中的定时任务。"""
        self._batch_set_enabled(True)

    def on_batch_disable(self) -> None:
        """批量停用选中的定时任务。"""
        self._batch_set_enabled(False)

    def on_delete_schedule(self) -> None:
        sid = self._selected_schedule_id()
        if sid is None:
            return
        self.asst.scheduler.delete(sid)
        self._refresh_schedules()
        self._update_stats()

    def on_run_go_conv(self) -> None:
        """双击运行日志：跳转到对应会话窗口。"""
        sel = self.run_tree.selection()
        if not sel:
            return
        run_id = int(self.run_tree.item(sel[0], "values")[0])
        runs = [r for r in self.asst.store.list_runs(limit=500) if r["id"] == run_id]
        if not runs:
            self.bus.log("WARN", f"未找到运行记录 #{run_id}", "[定时]")
            return
        r = runs[0]
        conv_id = r.get("conv_id")
        if not conv_id:
            self.bus.log("WARN", f"该运行记录 #{run_id} 没有关联会话，无法跳转。", "[定时]")
            return
        conv = self.store.get_conversation(conv_id)
        if not conv:
            self.bus.log("WARN", f"会话 #{conv_id} 已不存在，无法跳转。", "[定时]")
            return
        # 跳转到对话页并打开该会话
        self._select_conversation(conv_id)
        self.nb.select(self.tab_chat)
        self.bus.log("OK", f"已跳转到运行 #{run_id} 对应的会话 #{conv_id}：{conv['title']}",
                     "[定时]")

    # ------------------------------------------------------------------
    # 自检操作
    # ------------------------------------------------------------------

    def on_run_selftest(self) -> None:
        if self.testing:
            self.bus.log("WARN", "自检正在执行中。", "[UI]")
            return
        groups = [k for k, v in self.group_vars.items() if v.get()]
        if not groups:
            groups = list(selftest_mod.GROUPS.keys())
        offline = self.offline_var.get()
        self.testing = True
        self.progress["value"] = 0
        self.test_summary.set("自检进行中…")
        self._clear_test_view()
        self.bus.log("SYS", f"开始自检：分组={'/'.join(groups)} "
                            f"模式={'离线' if offline else '在线'}", "[测试]")
        threading.Thread(target=self._selftest_worker, args=(groups, offline),
                         daemon=True).start()

    def _clear_test_view(self) -> None:
        self.test_view.configure(state="normal")
        self.test_view.delete("1.0", "end")
        self.test_view.configure(state="disabled")

    def _test_write(self, text: str, tag: str = "") -> None:
        self.test_view.configure(state="normal")
        self.test_view.insert("end", text + "\n", tag)
        self.test_view.configure(state="disabled")
        self.test_view.see("end")

    def _selftest_worker(self, groups: list[str], offline: bool) -> None:
        """在后台运行自检，把每条断言实时投递到测试面板与日志。"""
        rep = UiReport(self)
        try:
            if not offline and "B" in groups:
                self.bus.log("STEP", "自检前连接服务端…", "[测试]")
                ok = self.asst.ensure_service()
                if ok:
                    self.bus.event("service_ready", None)
            total_groups = len(groups)
            for gi, key in enumerate(groups, 1):
                fn = selftest_mod.GROUPS.get(key.upper())
                if not fn:
                    continue
                rep.group(f"{key} 组")
                self.bus.event("test_group", (gi, total_groups, key))
                fn(rep, self.asst, offline)
                self.root.after(0, lambda g=gi, t=total_groups:
                                self.progress.configure(
                                    value=(g / t) * 100 if t else 0))
            code = rep.finish()
            self.bus.log("SYS", f"自检结束：通过 {rep.passed}，失败 {rep.failed}",
                         "[测试]")
            self.root.after(0, lambda: self.test_summary.set(
                f"自检结果：通过 {rep.passed} 项，失败 {rep.failed} 项"
                + ("" if code == 0 else "  ← 存在失败项")))
        except Exception as exc:  # noqa: BLE001
            self.bus.log("ERR", f"自检异常：{type(exc).__name__}: {exc}", "[测试]")
            self.root.after(0, lambda: self.test_summary.set(f"自检异常：{exc}"))
        finally:
            self.testing = False
            self.root.after(0, lambda: self.progress.configure(value=100))
            self.root.after(0, self._update_stats)
            if self.export_path:
                self.root.after(1200, lambda: self.export_state(self.export_path))

    def on_run_smoke(self) -> None:
        self.bus.log("SYS", "用户操作：快速冒烟测试", "[测试]")
        self._clear_test_view()

        def worker() -> None:
            checks = [
                ("服务端已连接", lambda: self.asst.ensure_service()),
                ("模型清单", lambda: bool(self.asst.client.list_models())),
                ("新建会话", lambda: self.asst.conversations.new_conversation("冒烟") > 0),
                ("记忆写入", lambda: self.asst.memory.add(
                    f"冒烟记忆 {time.time():.0f}") is not None),
                ("定时任务创建", lambda: self.asst.scheduler.create(
                    f"冒烟任务 {time.time():.0f}", "输出 OK",
                    "interval", {"every": 1, "unit": "day"}) > 0),
            ]
            passed = 0
            for label, fn in checks:
                try:
                    ok = bool(fn())
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    self.bus.log("ERR", f"冒烟项异常 {label}：{exc}", "[测试]")
                passed += 1 if ok else 0
                self.root.after(0, lambda l=label, o=ok: self._test_write(
                    f"{'[PASS]' if o else '[FAIL]'} {l}", "pass" if o else "fail"))
            self.bus.log("SYS", f"冒烟结束：通过 {passed}/{len(checks)}", "[测试]")
            self.root.after(0, lambda: self.test_summary.set(
                f"冒烟结果：通过 {passed}/{len(checks)}"))
            self.root.after(0, self._refresh_schedules)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # 设置
    # ------------------------------------------------------------------

    def _load_settings_into_form(self) -> None:
        cfg = self.asst.cfg
        for key, var in self.set_vars.items():
            value = getattr(cfg, key, "")
            if isinstance(value, bool):
                var.set("1" if value else "0")
            else:
                var.set(str(value))

    def on_save_settings(self) -> None:
        cfg = ClientConfig()
        for key, var in self.set_vars.items():
            raw = var.get()
            cur = getattr(cfg, key)
            try:
                if isinstance(cur, bool):
                    setattr(cfg, key, raw in ("1", "true", "True"))
                elif isinstance(cur, int):
                    setattr(cfg, key, int(raw))
                elif isinstance(cur, float):
                    setattr(cfg, key, float(raw))
                else:
                    setattr(cfg, key, raw)
            except (TypeError, ValueError):
                self.bus.log("ERR", f"设置项 {key} 的值非法：{raw!r}", "[设置]")
                return
        self.asst.apply_config(cfg)
        self.model_var.set(f"模型：{cfg.model}")
        self.bus.log("OK", "设置已保存并生效。", "[设置]")
        self._show_settings_text(json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2))

    def on_load_models(self) -> None:
        """拉取模型清单并填入下拉框。

        优先使用设置表单里的上游模型 API 地址 + Key（可用未保存的表单值）：
        - 填了 llm_api_base：直接 GET {llm_api_base}/v1/models（Bearer Key）；
        - 没填：回退到本地 8788 服务端拉取。
        """
        self.bus.log("SYS", "用户操作：刷新模型", "[UI]")

        # 读取表单当前值（即使未保存也生效）
        llm_base = (self.set_vars["llm_api_base"].get() or "").strip()
        api_key = (self.set_vars["api_key"].get() or "").strip()
        # 同步到配置，使对话也走相同上游
        if llm_base and llm_base != self.asst.cfg.llm_api_base:
            self.asst.cfg.llm_api_base = llm_base
        if api_key != self.asst.cfg.api_key:
            self.asst.cfg.api_key = api_key
            self.asst.client = self._new_api_client()

        def worker() -> None:
            base = llm_base or self.asst.cfg.api_base.rstrip("/")
            if llm_base:
                self.root.after(0, lambda: self.bus.log(
                    "INFO", f"从上游 {base} 拉取模型清单（Bearer Key {len(api_key)>0}）…", "[UI]"))
                client = self._new_api_client()
                models = client.list_models()
            else:
                if not self.asst.ensure_service():
                    self.root.after(0, lambda: self.bus.log(
                        "ERR", "未连接到服务端，无法拉取模型清单。", "[UI]"))
                    return
                models = self.asst.client.list_models()
            if not models:
                self.root.after(0, lambda: self.bus.log(
                    "ERR", "未获取到模型列表（请检查 API 地址与 Key）。", "[UI]"))
                return
            # 优先展示带 provider 前缀的完整 ID（可直接调用）
            full = [m["id"] for m in models if "/" in m.get("id", "")]
            bare = [m["id"] for m in models if "/" not in m.get("id", "")]
            items = full + bare
            self.root.after(0, lambda: self._fill_model_combo(items, models))

        threading.Thread(target=worker, daemon=True).start()

    def _new_api_client(self):
        """按当前表单/配置构造 API 客户端（支持上游直连）。"""
        from mwclient.api_client import ApiClient
        base = (self.set_vars["llm_api_base"].get() or "").strip() \
            or self.asst.cfg.api_base
        key = (self.set_vars["api_key"].get() or "").strip() \
            or self.asst.cfg.api_key
        return ApiClient(base, timeout=self.asst.cfg.request_timeout, api_key=key)

    def _fill_model_combo(self, items: list, models: list) -> None:
        current = self.model_combo.get().strip()
        # 保留用户已输入/选中的模型名，仅在为空时设默认
        self.model_combo["values"] = items
        if not current:
            cur = self.set_vars["model"].get()
            self.model_combo.set(cur if cur in items else items[0] if items else "")
        else:
            self.model_combo.set(current)
        self.bus.log("OK", f"已刷新 {len(items)} 个模型，可从下拉选择或手工输入。", "[UI]")

    def on_apply_model(self) -> None:
        """把下拉选中的模型写入设置表单并保存。"""
        chosen = self.model_combo.get().strip()
        if not chosen:
            return
        self.set_vars["model"].set(chosen)
        self.on_save_settings()
        self.bus.log("OK", f"当前模型已切换为：{chosen}", "[UI]")

    def on_reset_settings(self) -> None:
        self.asst.apply_config(ClientConfig())
        self._load_settings_into_form()
        self.model_var.set(f"模型：{self.asst.cfg.model}")
        self.bus.log("OK", "已恢复默认设置。", "[设置]")

    def _show_settings_text(self, text: str) -> None:
        self.set_view.configure(state="normal")
        self.set_view.delete("1.0", "end")
        self.set_view.insert("end", text)
        self.set_view.configure(state="disabled")

    def on_show_db_path(self) -> None:
        self._show_settings_text(
            f"数据库路径：{self.store.path}\n"
            f"数据目录：{self.store.path.parent}\n"
            f"日志文件：{self.args.logfile or '（未启用）'}\n"
            f"状态导出：{self.export_path or '（未启用）'}\n\n"
            f"配置：\n{json.dumps(self.asst.cfg.to_dict(), ensure_ascii=False, indent=2)}")
        self.bus.log("INFO", f"数据库：{self.store.path}", "[设置]")

    def on_show_stats(self) -> None:
        st = self.asst.stats()
        self._show_settings_text(json.dumps(st, ensure_ascii=False, indent=2))
        self.bus.log("INFO", f"统计：{json.dumps(st, ensure_ascii=False)}", "[设置]")

    # ------------------------------------------------------------------
    # 日志与导出
    # ------------------------------------------------------------------

    def on_clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self._log_count = 0
        self._update_stats()

    def on_save_log(self) -> None:
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(
            defaultextension=".log", initialfile="mobilework-client.log",
            filetypes=[("日志文件", "*.log"), ("文本", "*.txt"), ("全部", "*.*")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(self.log.get("1.0", "end"))
            self.bus.log("OK", f"日志已保存：{path}", "[UI]")
        except Exception as exc:  # noqa: BLE001
            self.bus.log("ERR", f"保存失败：{exc}", "[UI]")

    def export_state(self, path: str) -> None:
        """导出界面实际渲染的状态（供自动化核查）。"""
        try:
            lines = [ln for ln in self.log.get("1.0", "end").split("\n") if ln.strip()]
            test_lines = [ln for ln in self.test_view.get("1.0", "end").split("\n")
                          if ln.strip()]
            convs = self.store.list_conversations(include_archived=True)
            mems = self.asst.memory.list(include_inactive=True)
            scheds = self.asst.scheduler.list()
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("=== 窗口标题 ===\n" + self.root.title() + "\n")
                fh.write("=== 顶部状态 ===\n")
                fh.write(self.svc_var.get() + "\n" + self.model_var.get() + "\n"
                         + self.stats_var.get() + "\n")
                fh.write(f"进度条={self.progress['value']:.0f}%\n")
                fh.write("=== 自检结果（测试面板实际渲染）===\n")
                fh.write(self.test_summary.get() + "\n")
                fh.write("\n".join(test_lines[-120:]) + "\n")
                fh.write("=== 数据统计 ===\n")
                fh.write(f"会话 {len(convs)}，消息 {self.store.stats()['messages']}，"
                         f"记忆 {len(mems)}，定时任务 {len(scheds)}\n")
                fh.write("=== 会话列表 ===\n")
                for c in convs:
                    fh.write(f"  #{c['id']} {c['title']} "
                             f"({c['message_count']} 条消息)\n")
                fh.write("=== 长期记忆 ===\n")
                for m in mems[:30]:
                    fh.write(f"  #{m['id']} [{m.get('kind')}] {m['content'][:80]}\n")
                fh.write("=== 定时任务 ===\n")
                for s in scheds:
                    fh.write(f"  #{s['id']} {s['name']} | "
                             f"{describe_trigger(s['trigger_kind'], s.get('trigger_expr') or {})}"
                             f" | {'启用' if s.get('enabled') else '停用'}"
                             f" | 成功{s.get('run_count', 0)} 失败{s.get('fail_count', 0)}\n")
                fh.write("=== 工作日志（界面实际渲染，末 200 行）===\n")
                fh.write("\n".join(lines[-200:]) + "\n")
            self.bus.log("OK", f"界面状态已导出：{path}", "[UI]")
        except Exception as exc:  # noqa: BLE001
            self.bus.log("ERR", f"导出界面状态失败：{exc}", "[UI]")

    # ------------------------------------------------------------------
    # 收尾
    # ------------------------------------------------------------------

    def on_close(self) -> None:
        self.bus.log("SYS", "关闭窗口，正在停止调度器与服务…", "[UI]")
        try:
            self.asst.shutdown()
        except Exception:  # noqa: BLE001
            pass
        if self.export_path:
            try:
                self.export_state(self.export_path)
            except Exception:  # noqa: BLE001
                pass
        if self._logfh:
            try:
                self._logfh.close()
            except OSError:
                pass
        self.root.after(300, self.root.destroy)

    def run(self) -> None:
        self.bus.log("SYS", "═" * 60, "[UI]")
        self.bus.log("SYS", "MobileWork 客户端已启动", "[UI]")
        self.bus.log("INFO", f"数据库：{self.store.path}", "[UI]")
        self.bus.log("INFO", f"服务地址：{self.asst.cfg.api_base}", "[UI]")
        self.bus.log("INFO", "能力：多会话对话 · 上下文管理 · 长期记忆 · 定时任务", "[UI]")
        self.bus.log("SYS", "═" * 60, "[UI]")
        if self.args.autostart:
            pass  # 已在 __init__ 中安排
        self.root.mainloop()


# ---------------------------------------------------------------------------
# 自检报告（把断言实时写入测试面板与日志）
# ---------------------------------------------------------------------------


class McpDialog:
    """新建 / 修改 MCP 服务器配置的对话框。"""

    def __init__(self, app: "App", cfg: dict[str, Any] | None = None) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.app = app
        self.cfg = cfg
        self.editing = cfg is not None
        self.result: dict[str, Any] | None = None

        self.top = tk.Toplevel(app.root)
        self.top.title("修改 MCP 服务器" if self.editing else "添加 MCP 服务器")
        self.top.geometry("640x430")
        self.top.configure(bg="#1e1e24")
        self.top.transient(app.root)
        self.top.grab_set()
        app._set_window_icon(self.top)

        frm = ttk.Frame(self.top, padding=12)
        frm.pack(fill="both", expand=True)

        def field(label: str, key: str, default: str = "", width: int = 52):
            r = ttk.Frame(frm)
            r.pack(fill="x", pady=(4, 2))
            ttk.Label(r, text=label, width=10, anchor="w").pack(side="left")
            var = tk.StringVar(value=(cfg or {}).get(key) or default)
            ent = tk.Entry(r, textvariable=var, bg="#1c1c24", fg="#e6e6e6",
                           insertbackground="#e6e6e6", relief="flat", width=width)
            ent.pack(side="left", expand=True, fill="x")
            return var

        self.name_var = field("名称", "name", "my_server")
        ttk.Label(frm, text="示例：filesystem（文件系统）、fetch（网页抓取）、git 等",
                  foreground="#8b98a9").pack(anchor="w")

        self.cmd_var = field("命令", "command", "npx")
        ttk.Label(frm, text="启动命令，如 npx / python / uvx / node",
                  foreground="#8b98a9").pack(anchor="w")

        # args 单独给大输入
        ttk.Label(frm, text="参数（空格分隔）", anchor="w").pack(fill="x", pady=(6, 2))
        self.args_var = tk.StringVar(value=" ".join((cfg or {}).get("args") or []))
        tk.Entry(frm, textvariable=self.args_var, bg="#1c1c24", fg="#e6e6e6",
                 insertbackground="#e6e6e6", relief="flat",
                 font=("Consolas", 9)).pack(fill="x")
        ttk.Label(frm, text="示例：-y @modelcontextprotocol/server-filesystem E:/",
                  foreground="#8b98a9").pack(anchor="w", pady=(0, 6))

        self.desc_var = field("描述", "description", "文件系统访问")
        cur_env = (cfg or {}).get("env") or {}
        env_str = ";".join(f"{k}={v}" for k, v in cur_env.items())
        self.env_var = field("环境变量", "", env_str, width=52)
        if env_str:
            self.env_var.set(env_str)

        self.enabled_var = tk.BooleanVar(value=(cfg or {}).get("enabled", True))
        ttk.Checkbutton(frm, text="启用此服务器", variable=self.enabled_var).pack(anchor="w", pady=4)

        ttk.Label(frm,
                  text="保存后点击「发现工具」即可拉取工具清单。\n"
                       "模型会在对话中自动看到这些工具，并按需调用。",
                  foreground="#8b98a9", justify="left").pack(anchor="w", pady=4)

        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=8)
        ttk.Button(btns, text="保存修改" if self.editing else "添加",
                   command=self._on_ok).pack(side="right")
        ttk.Button(btns, text="取消", command=self.top.destroy).pack(side="right", padx=6)

    def _on_ok(self) -> None:
        name = (self.name_var.get() or "").strip()
        if not name:
            self.app.tk.messagebox.showwarning("名称必填", "请填写服务器名称。", parent=self.top)
            return
        args_str = self.args_var.get().strip()
        args = [a for a in args_str.split() if a]
        env: dict[str, str] = {}
        env_str = self.env_var.get().strip()
        if env_str:
            try:
                for part in env_str.split(";"):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        env[k.strip()] = v.strip()
            except Exception:
                env = {}
        desc = self.desc_var.get().strip()
        try:
            mgr = self.app._mcp_mgr()
            if mgr:
                mgr.add_server(
                    name=name,
                    command=(self.cmd_var.get() or "npx").strip(),
                    args=args,
                    env=env,
                    description=desc,
                    enabled=self.enabled_var.get(),
                )
        except Exception as exc:  # noqa: BLE001
            self.app.bus.log("ERR", f"保存 MCP 服务器失败：{exc}", "[MCP]")
            self.top.destroy()
            return
        self.app.bus.log("OK", f"MCP 服务器「{name}」已保存。点击「发现工具」拉取清单。", "[MCP]")
        self.app._refresh_mcp_tab()
        self.top.destroy()


class UiReport:
    """替代 selftest.Report，把结果同时投递到界面与日志。"""

    def __init__(self, app: "App") -> None:
        self.app = app
        self.passed = 0
        self.failed = 0
        self.records: list[tuple[str, str, bool, str]] = []
        self._group = ""

    def group(self, name: str) -> None:
        self._group = name
        text = f"\n{'─' * 58}\n{name}\n{'─' * 58}"
        self.app.root.after(0, lambda t=text: self.app._test_write(t, "head"))
        self.app.bus.log("STEP", f"自检分组：{name}", "[测试]")

    def check(self, label: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.passed += 1
            line = f"  [PASS] {label}"
            tag = "pass"
        else:
            self.failed += 1
            line = f"  [FAIL] {label}" + (f" —— {detail}" if detail else "")
            tag = "fail"
        self.records.append((self._group, label, cond, detail))
        self.app.root.after(0, lambda l=line, t=tag: self.app._test_write(l, t))
        self.app.bus.log("OK" if cond else "ERR", line.strip(), "[测试]")
        return cond

    def finish(self) -> int:
        total = self.passed + self.failed
        summary = (f"\n{'=' * 58}\n"
                   f"合计 {total} 项：通过 {self.passed} 项，失败 {self.failed} 项\n"
                   f"{'=' * 58}")
        self.app.root.after(0, lambda s=summary: self.app._test_write(s, "head"))
        return 1 if self.failed else 0


# ---------------------------------------------------------------------------
# 定时任务编辑对话框
# ---------------------------------------------------------------------------


def _kind_label(kind: str) -> str:
    """把 trigger_kind 转成对话框下拉的显示文本。"""
    mapping = {
        "interval": "interval 间隔",
        "daily": "daily 每天",
        "weekly": "weekly 每周",
        "once": "once 一次性",
    }
    return mapping.get(kind or "", "interval 间隔")


class ScheduleDialog:
    """新建 / 修改定时任务的对话框。

    传入 schedule 时为**编辑模式**：表单预填该任务现有配置，标题变为「修改定时任务」。
    """

    def __init__(self, app: "App", schedule: dict[str, Any] | None = None) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.app = app
        self.schedule = schedule
        self.editing = schedule is not None
        self.result: dict[str, Any] | None = None

        self.top = tk.Toplevel(app.root)
        self.top.title("修改定时任务" if self.editing else "新建定时任务")
        self.top.geometry("580x470")
        self.top.configure(bg="#1e1e24")
        self.top.transient(app.root)
        self.top.grab_set()
        app._set_window_icon(self.top)

        frm = ttk.Frame(self.top, padding=12)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="任务名称").pack(anchor="w")
        self.name = tk.Entry(frm, bg="#1c1c24", fg="#e6e6e6",
                             insertbackground="#e6e6e6", relief="flat")
        self.name.insert(0, (schedule or {}).get("name")
                         or f"任务 {time.strftime('%m-%d %H:%M')}")
        self.name.pack(fill="x", pady=(2, 8))

        ttk.Label(frm, text="提示词（每次执行时发送给模型）").pack(anchor="w")
        self.prompt = tk.Text(frm, height=5, bg="#1c1c24", fg="#e6e6e6",
                              insertbackground="#e6e6e6", relief="flat",
                              font=("Microsoft YaHei UI", 9))
        self.prompt.insert("1.0", (schedule or {}).get("prompt")
                           or "请总结今天的待办事项并给出优先级。")
        self.prompt.pack(fill="x", pady=(2, 8))

        ttk.Label(frm, text="触发方式").pack(anchor="w")
        self.kind = ttk.Combobox(frm, state="readonly",
                                 values=("interval 间隔", "daily 每天",
                                         "weekly 每周", "once 一次性"))
        self.kind.set(_kind_label((schedule or {}).get("trigger_kind", "interval")))
        self.kind.pack(fill="x", pady=(2, 8))
        self.kind.bind("<<ComboboxSelected>>", lambda e: self._sync_fields())

        # 动态参数区
        self.params = ttk.Frame(frm)
        self.params.pack(fill="x", pady=(0, 8))

        expr = (schedule or {}).get("trigger_expr") or {}

        ttk.Label(self.params, text="间隔数值").pack(side="left")
        self.every = tk.Entry(self.params, width=6, bg="#1c1c24", fg="#e6e6e6",
                              insertbackground="#e6e6e6", relief="flat")
        self.every.insert(0, str(expr.get("every") or 30))
        self.every.pack(side="left", padx=4)
        self.unit = ttk.Combobox(self.params, width=8, state="readonly",
                                 values=("second", "minute", "hour", "day"))
        self.unit.set(str(expr.get("unit") or "minute"))
        self.unit.pack(side="left", padx=4)

        self.time_lbl = ttk.Label(self.params, text="时间 HH:MM")
        self.time_lbl.pack(side="left", padx=(12, 0))
        self.time_val = tk.Entry(self.params, width=8, bg="#1c1c24", fg="#e6e6e6",
                                 insertbackground="#e6e6e6", relief="flat")
        default_time = str(expr.get("time") or expr.get("at") or "09:00")
        self.time_val.insert(0, default_time)
        self.time_val.pack(side="left", padx=4)

        self.week_lbl = ttk.Label(self.params, text="星期(0=一)")
        self.week_lbl.pack(side="left", padx=(8, 0))
        self.week_val = tk.Entry(self.params, width=12, bg="#1c1c24", fg="#e6e6e6",
                                 insertbackground="#e6e6e6", relief="flat")
        weekdays = expr.get("weekdays") or [0, 2, 4]
        self.week_val.insert(0, ",".join(str(w) for w in weekdays))
        self.week_val.pack(side="left", padx=4)

        ttk.Label(frm, text="执行会话").pack(anchor="w")
        self.mode = ttk.Combobox(frm, state="readonly",
                                 values=("new 新建专属会话（推荐，任务间互不干扰）",
                                         "reuse 复用指定会话（形成连续上下文）"))
        cur_mode = (schedule or {}).get("conv_mode") or "new"
        self.mode.set("reuse 复用指定会话（形成连续上下文）" if cur_mode == "reuse"
                      else "new 新建专属会话（推荐，任务间互不干扰）")
        self.mode.pack(fill="x", pady=(2, 4))
        self.mode.bind("<<ComboboxSelected>>", lambda e: self._sync_session_ui())

        # 会话选择区（仅 reuse 模式显示）：ID + 名称 下拉，可重命名
        self.sess_frame = ttk.Frame(frm)
        self.sess_frame.pack(fill="x", pady=(2, 4))
        ttk.Label(self.sess_frame, text="会话").pack(side="left")
        self.conv_combo = ttk.Combobox(self.sess_frame, width=34, state="readonly")
        self.conv_combo.pack(side="left", padx=4)
        ttk.Button(self.sess_frame, text="✎ 重命名",
                   command=self._on_rename_conv).pack(side="left")

        ttk.Label(frm, text="提示：多个任务复用同一会话会互相叠加历史，建议各自独立会话。",
                  foreground="#8b98a9").pack(anchor="w")

        self.hint = ttk.Label(frm, text="", foreground="#8b98a9")
        self.hint.pack(anchor="w", pady=4)

        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=8)
        ttk.Button(btns, text="保存修改" if self.editing else "创建",
                   command=self._on_ok).pack(side="right")
        ttk.Button(btns, text="取消", command=self.top.destroy).pack(side="right", padx=6)

        self._sync_fields()
        self._init_session_choices(cur_mode == "reuse")

    # -- 会话选择 -----------------------------------------------------------

    def _load_sessions(self) -> list[dict[str, Any]]:
        """加载全部未归档会话（含 ID 与名称）。"""
        convs = self.app.store.list_conversations()
        if self.schedule and self.schedule.get("conv_id"):
            # 编辑模式下，确保已绑定的会话（可能已归档）也在列表里
            bound = self.app.store.get_conversation(self.schedule["conv_id"])
            if bound and bound.get("archived") and all(
                    c["id"] != bound["id"] for c in convs):
                convs.append(bound)
        return convs

    def _init_session_choices(self, show: bool) -> None:
        convs = self._load_sessions()
        items = [f"#{c['id']} {c['title']}" for c in convs]
        self._conv_sessions = convs
        self.conv_combo["values"] = items
        cur = self.schedule.get("conv_id") if self.schedule else None
        if cur is None:
            cur = self.app.current_conv
        # 定位当前绑定会话
        idx = next((i for i, c in enumerate(convs) if c["id"] == cur), -1)
        if idx >= 0:
            self.conv_combo.current(idx)
        elif items:
            self.conv_combo.current(0)
        self._sync_session_ui()

    def _sync_session_ui(self) -> None:
        mode = self.mode.get().split()[0]
        if mode == "reuse":
            self.sess_frame.pack(fill="x", pady=(2, 4))
            self.conv_combo.configure(state="readonly")
        else:
            self.sess_frame.pack_forget()

    def _selected_conv_id(self) -> int | None:
        idx = self.conv_combo.current()
        if idx < 0 or not getattr(self, "_conv_sessions", None):
            return None
        return self._conv_sessions[idx]["id"]

    def _on_rename_conv(self) -> None:
        from tkinter import simpledialog
        conv_id = self._selected_conv_id()
        if conv_id is None:
            return
        conv = self.app.store.get_conversation(conv_id) or {}
        new_title = simpledialog.askstring(
            "重命名会话", f"会话 #{conv_id} 的新名称：",
            initialvalue=conv.get("title", ""), parent=self.top)
        if new_title and new_title.strip():
            self.app.asst.conversations.rename(conv_id, new_title.strip())
            self.app.bus.log("OK", f"会话 #{conv_id} 已重命名为：{new_title.strip()}",
                             "[定时]")
            self._init_session_choices(show=True)

    def _sync_fields(self) -> None:
        kind = self.kind.get().split()[0]
        need_interval = kind == "interval"
        need_time = kind in ("daily", "weekly")
        need_week = kind == "weekly"
        need_once = kind == "once"

        for w in (self.every, self.unit):
            w.configure(state="normal" if need_interval else "disabled")
        for w in (self.time_val,):
            w.configure(state="normal" if (need_time or need_once) else "disabled")
        self.time_lbl.configure(text="时间 YYYY-MM-DD HH:MM" if need_once else "时间 HH:MM")
        self.week_val.configure(state="normal" if need_week else "disabled")

        if need_interval:
            self.hint.configure(text="每 N 分钟/小时/天执行一次")
        elif kind == "daily":
            self.hint.configure(text="每天固定时刻执行")
        elif kind == "weekly":
            self.hint.configure(text="每周指定星期执行（0=周一 … 6=周日）")
        else:
            self.hint.configure(text="到指定时刻执行一次（执行后保持启用，需手动停用）")

    def _on_ok(self) -> None:
        kind = self.kind.get().split()[0]
        name = self.name.get().strip()
        prompt = self.prompt.get("1.0", "end").strip()
        if not name or not prompt:
            return

        expr: dict[str, Any] = {}
        try:
            if kind == "interval":
                expr = {"every": max(1, int(self.every.get())), "unit": self.unit.get()}
            elif kind == "daily":
                expr = {"time": self.time_val.get().strip()}
            elif kind == "weekly":
                weekdays = [int(x) for x in self.week_val.get().replace("，", ",").split(",")
                            if x.strip() != ""]
                expr = {"time": self.time_val.get().strip(), "weekdays": weekdays or [0]}
            elif kind == "once":
                raw = self.time_val.get().strip()
                # 允许输入 "HH:MM"，自动补当天日期
                if len(raw) <= 5:
                    raw = f"{time.strftime('%Y-%m-%d')} {raw}"
                expr = {"at": raw}
        except ValueError:
            self.hint.configure(text="参数格式不正确，请检查数值与时间。")
            return

        self.result = {
            "name": name,
            "prompt": prompt,
            "trigger_kind": kind,
            "trigger_expr": expr,
            "conv_mode": self.mode.get().split()[0],
            "conv_id": self._selected_conv_id(),
        }
        self.top.destroy()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mobilework-client-gui",
                                     description="MobileWork 客户端 GUI")
    parser.add_argument("--db", help="使用指定数据库文件")
    parser.add_argument("--autostart", action="store_true",
                        help="启动后自动连接服务端（不启动服务端）")
    parser.add_argument("--autotest", action="store_true", help="启动后自动运行全部自检")
    parser.add_argument("--logfile", help="界面日志落盘文件")
    parser.add_argument("--export-state", help="自检结束后导出界面状态到该文件")
    parser.add_argument("--allow-multi", action="store_true",
                        help="允许启动多个实例（默认单实例保护）")
    args = parser.parse_args(argv)

    if not args.allow_multi:
        guard = SingleInstance()
        if guard.if_already_running():
            try:
                import tkinter.messagebox as mbox
                mbox.showwarning(
                    "MobileWork 客户端已在运行",
                    "检测到已有另一个 MobileWork 客户端实例正在运行。\n\n"
                    "为避免数据库冲突、定时任务重复执行与消息丢失，\n"
                    "请先关闭已有窗口，再重新打开。\n\n"
                    "（若确需双开，可使用 --allow-multi 参数绕过保护）")
            except Exception:  # noqa: BLE001
                pass
            return 2

    app = App(args)
    try:
        app.run()
    finally:
        if not args.allow_multi:
            try:
                guard.release()
            except Exception:  # noqa: BLE001
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
