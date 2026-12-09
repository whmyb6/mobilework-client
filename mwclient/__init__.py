"""MobileWork 客户端核心包。

模块：
    config      配置
    store       SQLite 持久化
    api_client  OpenAI 兼容 API 调用
    conversation 会话与上下文管理
    memory      长期记忆
    scheduler   定时任务
    service     本机服务生命周期
    assistant   整合门面
    selftest    自检
"""

#: 客户端版本号（语义化版本）
__version__ = "1.2.1"

#: 结构化版本信息：(major, minor, patch, stage)
__version_info__ = (1, 2, 1, "stable")

#: 版本发布日期
RELEASE_DATE = "2026-12-09"

#: 版本历史（最新在前）
HISTORY = [
    {
        "version": "1.2.1",
        "date": "2026-12-09",
        "summary": "修复主界面图标与 exe 不一致：任务栏图标、打包资源定位、对话框图标",
        "changes": [
            "窗口图标双通道：iconbitmap 标题栏（.ico）+ iconphoto 任务栏（.png），主界面与 exe 图标一致",
            "新增 app_icon_small.png（32x32）作为任务栏图标，避免大图缩放模糊",
            "图标资源定位：PyInstaller _MEIPASS 解压目录优先，其次程序根目录（修复 exe 运行显示默认图标）",
            "版本信息 / MCP 配置 / 定时任务三个对话框同步设置图标",
        ],
    },
    {
        "version": "1.2.0",
        "date": "2026-12-08",
        "summary": "打包发布支持：应用图标、exe 打包、状态延续、上游大模型直连配置",
        "changes": [
            "新增应用图标（app_icon.ico，对话气泡+闪电设计），GUI 主窗口与打包 exe 共用",
            "PyInstaller 打包为单文件 exe（MobileWorkClient.exe，自带图标）",
            "打包后自动延续现有全部状态：配置、定时任务、对话、记忆（data 目录 junction 共享同一个 client.db）",
            "frozen 环境路径适配：ROOT/DATA_DIR/锁文件统一指向 exe 同级目录",
            "设置页新增「上游模型 API 地址」与「API Key」配置，支持直连 OpenAI 兼容接口",
            "「刷新模型」从上游接口实时拉取全部模型名，下拉选择或手工输入模型名",
            "API 地址带 /v1 时自动去重路径段（修复 /v1/v1/models 404）",
            "对话上下文注入当前毫秒级时间，模型可直接回答精确时间",
        ],
    },
    {
        "version": "1.1.0",
        "date": "2026-11-30",
        "summary": "会话管理增强：批量删除、定时任务标记、会话重命名、滚动条、AI 回复亮蓝配色、角色图标",
        "changes": [
            "会话支持批量选择删除（Shift 范围选），被定时任务绑定的会话禁止删除并提示",
            "存在定时任务的会话在会话名后显示 ⏱ 标记",
            "会话名可由用户修改（对话页与定时任务页均支持）",
            "定时任务列表显示绑定会话信息（#ID 名称）",
            "会话列表添加滚动条",
            "大模型回复改为亮蓝色，角色标识改为图标（🙂 我 / 🤖 AI）",
            "批量删除移到后台线程并单事务执行，消除界面卡死",
            "上下文记忆升级：遗忘曲线、结构化记忆卡片、命中强化、遗忘清理",
        ],
    },
    {
        "version": "1.0.0",
        "date": "2026-11-27",
        "summary": "初始版本：多会话、长期记忆、定时任务",
        "changes": [
            "多会话管理（新建/切换/归档/删除）",
            "长期记忆（自动提取/关键词检索/注入上下文）",
            "定时任务（interval/daily/weekly/once 四种触发器、reuse/new 会话模式）",
            "OpenAI 兼容 API 接入",
        ],
    },
]

from .api_client import ApiClient, ChatResult, estimate_messages_tokens, estimate_tokens
from .assistant import Assistant
from .config import ClientConfig, find_service_script
from .conversation import ConversationManager, ContextPlan
from .mcp_manager import McpManager
from .memory import MemoryManager
from .scheduler import Scheduler, describe_trigger, next_run_time
from .service import ServiceManager
from .store import Store
from .tools import TOOL_HANDLERS, TOOL_SCHEMAS, execute_tool

__all__ = [
    "ApiClient", "ChatResult", "estimate_messages_tokens", "estimate_tokens",
    "Assistant", "ClientConfig", "find_service_script",
    "ConversationManager", "ContextPlan", "McpManager", "MemoryManager",
    "Scheduler", "describe_trigger", "next_run_time",
    "ServiceManager", "Store",
    "TOOL_HANDLERS", "TOOL_SCHEMAS", "execute_tool",
]
