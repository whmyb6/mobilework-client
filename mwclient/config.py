"""客户端配置。

设计：环境变量 + 默认值，全部可通过 GUI 覆盖并持久化到 settings 表。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

#: 项目根目录（mobilework-client/）。打包（frozen）后取 exe 同级目录，
#: 保证数据库/日志与 exe 放在一起，配置、定时任务、对话、记忆全部延续。
if getattr(sys, "frozen", False):
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent.parent

#: 客户端数据目录（数据库、日志）
DATA_DIR = Path(os.environ.get("MWCLIENT_DATA", ROOT / "data")).expanduser()

#: 默认数据库文件
DEFAULT_DB = DATA_DIR / "client.db"

#: 默认调用本机 OpenAI 兼容服务的地址
DEFAULT_API_BASE = os.environ.get("MWCLIENT_API_BASE", "http://127.0.0.1:8788")

#: OpenAI 兼容服务的启动脚本（自动发现用）
SERVICE_SCRIPT_CANDIDATES = (
    ROOT.parent / "mobilework-openai-api" / "server.py",
    ROOT / "server.py",
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class ClientConfig:
    """客户端运行配置（可在 GUI 中修改后保存到数据库）。"""

    # -- 服务 --------------------------------------------------------------
    api_base: str = DEFAULT_API_BASE
    service_port: int = _env_int("MWCLIENT_SERVICE_PORT", 8788)
    autostart_service: bool = True

    # -- 上游大模型直连 -----------------------------------------------------
    #: 上游 OpenAI 兼容 API 地址（如 https://api.deepseek.com）。配置后
    #: 「拉取模型清单」与对话直连该地址；留空则走本地 8788 服务端转发。
    llm_api_base: str = ""
    #: 上游 API Key（Bearer 认证）
    api_key: str = ""

    # -- 模型 --------------------------------------------------------------
    model: str = "auto"
    max_tokens: int = 4000
    temperature: float = 0.7

    # -- 上下文管理 --------------------------------------------------------
    #: 上下文窗口（token 估算上限），超出则触发裁剪
    context_window: int = 32000
    #: 保留的最近消息条数（裁剪时优先保留）
    keep_recent: int = 12
    #: 是否在裁剪时生成摘要
    summarize_on_trim: bool = True
    #: 是否把长期记忆注入系统提示
    inject_memory: bool = True
    #: 最多注入的记忆条数
    memory_inject_limit: int = 8

    # -- 长期记忆 ----------------------------------------------------------
    #: 是否自动从对话中提取记忆
    auto_extract_memory: bool = True
    #: 每隔多少轮用户消息触发一次自动提取
    extract_every_turns: int = 4
    #: 记忆时效半衰期（天）：超过该时长未强化的记忆权重会衰减一半
    memory_half_life_days: float = 30.0
    #: 遗忘策略：重要度 ≤ 该值的记忆可作为遗忘候选
    forget_importance_threshold: int = 2
    #: 遗忘策略：超过该天数未强化则可能被遗忘降权
    forget_after_days: float = 32.0

    # -- 请求 --------------------------------------------------------------
    request_timeout: float = _env_float("MWCLIENT_TIMEOUT", 300.0)

    # -- 定时任务 ----------------------------------------------------------
    #: 调度器轮询间隔（秒）
    scheduler_tick: float = 5.0

    @property
    def chats_url(self) -> str:
        return f"{self.api_base.rstrip('/')}/v1/chat/completions"

    @property
    def models_url(self) -> str:
        return f"{self.api_base.rstrip('/')}/v1/models"

    @property
    def health_url(self) -> str:
        return f"{self.api_base.rstrip('/')}/health"

    @property
    def ready_url(self) -> str:
        return f"{self.api_base.rstrip('/')}/ready"

    def to_dict(self) -> dict:
        return {
            "api_base": self.api_base,
            "service_port": self.service_port,
            "autostart_service": self.autostart_service,
            "llm_api_base": self.llm_api_base,
            "api_key": self.api_key,
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "context_window": self.context_window,
            "keep_recent": self.keep_recent,
            "summarize_on_trim": self.summarize_on_trim,
            "inject_memory": self.inject_memory,
            "memory_inject_limit": self.memory_inject_limit,
            "auto_extract_memory": self.auto_extract_memory,
            "extract_every_turns": self.extract_every_turns,
            "memory_half_life_days": self.memory_half_life_days,
            "forget_importance_threshold": self.forget_importance_threshold,
            "forget_after_days": self.forget_after_days,
            "request_timeout": self.request_timeout,
            "scheduler_tick": self.scheduler_tick,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ClientConfig":
        cfg = cls()
        for key, value in (data or {}).items():
            if hasattr(cfg, key) and value is not None:
                cur = getattr(cfg, key)
                try:
                    if isinstance(cur, bool):
                        setattr(cfg, key, bool(value) if not isinstance(value, str)
                                else value.lower() in ("1", "true", "yes", "on"))
                    elif isinstance(cur, int) and not isinstance(cur, bool):
                        setattr(cfg, key, int(value))
                    elif isinstance(cur, float):
                        setattr(cfg, key, float(value))
                    else:
                        setattr(cfg, key, str(value))
                except (TypeError, ValueError):
                    pass
        return cfg


def ensure_data_dir() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR


def find_service_script() -> Path | None:
    """定位 OpenAI 兼容服务的启动脚本。"""
    for path in SERVICE_SCRIPT_CANDIDATES:
        if path.is_file():
            return path
    return None
