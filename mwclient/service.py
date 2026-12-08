"""本机 OpenAI 兼容服务端的连接探测。

重要：客户端**不启动服务端**。服务端是独立的应用程序
（`python server.py --gui` 或 `python server_gui.py`）。
本模块只做只读探测，确认服务端是否已在运行。
"""

from __future__ import annotations

import urllib.request
from typing import Callable

from .config import ClientConfig


class ServiceManager:
    """只读探测服务端可用性（不启动、不停止）。"""

    def __init__(self, cfg: ClientConfig,
                 on_log: Callable[[str, str], None] | None = None) -> None:
        self.cfg = cfg
        self.on_log = on_log or (lambda level, text: None)

    # -- 探测 --------------------------------------------------------------

    def probe(self, timeout: float = 2.0) -> bool:
        """轻量就绪探测（/ready，不触发上游调用）。"""
        try:
            with urllib.request.urlopen(self.cfg.ready_url, timeout=timeout) as resp:
                return resp.status == 200
        except Exception:  # noqa: BLE001
            return False

    # -- 兼容接口（客户端不再启动/停止服务端）--------------------------------

    @property
    def running(self) -> bool:
        """客户端不再管理服务端进程，恒为 False。"""
        return False

    def ensure(self) -> bool:
        """仅探测，不启动。"""
        ok = self.probe()
        if not ok:
            self.on_log("ERR", f"未连接到服务端 {self.cfg.api_base}。")
        return ok

    def start(self) -> bool:
        """已禁用：服务端必须作为独立应用程序启动。"""
        self.on_log(
            "WARN",
            "客户端不再启动服务端。请独立运行："
            f"python server.py --gui --port {self.cfg.service_port}",
        )
        return False

    def stop(self) -> None:
        """客户端不停止服务端（它是独立进程）。"""
        return None

