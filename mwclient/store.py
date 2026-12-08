"""SQLite 持久化层。

单文件数据库，线程安全（每次操作独立连接 + WAL 模式）。
所有表在 init_db() 中建立，支持幂等升级。

表结构：
    settings         键值配置
    conversations    会话（多对话任务）
    messages         消息（含 token 估算、是否被裁剪）
    memories         长期记忆（含类型、重要度、关键词）
    schedules        定时任务（含下次运行时间、运行历史）
    runs             定时任务每次执行记录
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import DEFAULT_DB, ensure_data_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    system      TEXT NOT NULL DEFAULT '',
    summary     TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    archived    INTEGER NOT NULL DEFAULT 0,
    meta        TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    reasoning       TEXT NOT NULL DEFAULT '',
    tool_calls      TEXT NOT NULL DEFAULT '[]',
    tokens          INTEGER NOT NULL DEFAULT 0,
    trimmed         INTEGER NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    meta            TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, id);

CREATE TABLE IF NOT EXISTS memories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope       TEXT NOT NULL DEFAULT 'global',
    kind        TEXT NOT NULL DEFAULT 'fact',
    content     TEXT NOT NULL,
    keywords    TEXT NOT NULL DEFAULT '',
    importance  INTEGER NOT NULL DEFAULT 3,
    source_conv INTEGER,
    hits        INTEGER NOT NULL DEFAULT 0,
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(scope, active);

CREATE TABLE IF NOT EXISTS schedules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    prompt       TEXT NOT NULL,
    conv_mode    TEXT NOT NULL DEFAULT 'reuse',
    conv_id      INTEGER,
    trigger_kind TEXT NOT NULL DEFAULT 'interval',
    trigger_expr TEXT NOT NULL DEFAULT '{}',
    enabled      INTEGER NOT NULL DEFAULT 1,
    use_tools    INTEGER NOT NULL DEFAULT 0,
    next_run     REAL NOT NULL DEFAULT 0,
    last_run     REAL,
    run_count    INTEGER NOT NULL DEFAULT 0,
    fail_count   INTEGER NOT NULL DEFAULT 0,
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_schedules_next ON schedules(enabled, next_run);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id INTEGER NOT NULL,
    status      TEXT NOT NULL,
    started_at  REAL NOT NULL,
    ended_at    REAL,
    output      TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    conv_id     INTEGER,
    FOREIGN KEY (schedule_id) REFERENCES schedules(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_runs_sched ON runs(schedule_id, id);
"""


class Store:
    """数据库访问门面。"""

    def __init__(self, path: str | Path | None = None) -> None:
        ensure_data_dir()
        self.path = Path(path) if path else DEFAULT_DB
        self._lock = threading.RLock()
        self.init_db()

    # -- 连接 --------------------------------------------------------------

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            # busy_timeout 让并发写等待而非立即报 locked
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _retry_write(self, attempts: int = 3) -> Iterator[sqlite3.Connection]:
        """带重试的写连接：锁冲突/只读等瞬时错误自动重试。

        适用于高频写操作（消息、记忆命中、会话更新等），
        避免并发下单个写失败向上抛异常导致 GUI 线程崩溃。
        若全部重试仍失败，允许异常冒泡（由更上层兜底决策）。
        """
        last_exc: sqlite3.Error | None = None
        for attempt in range(attempts):
            try:
                conn = sqlite3.connect(str(self.path), timeout=30,
                                       isolation_level=None)
                conn.row_factory = sqlite3.Row
                try:
                    conn.execute("PRAGMA busy_timeout=30000")
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    yield conn
                finally:
                    conn.close()
                return
            except sqlite3.Error as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    time.sleep(0.25 * (attempt + 1))
        if last_exc is not None:
            raise last_exc

    def init_db(self) -> None:
        with self._lock, self.connect() as conn:
            conn.executescript(SCHEMA)

    # -- 设置 --------------------------------------------------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self.connect() as conn:
            conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def all_settings(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key,value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def load_config(self):
        """把 settings 里的 client_config 还原为 ClientConfig。"""
        from .config import ClientConfig
        raw = self.get_setting("client_config")
        if not raw:
            return ClientConfig()
        try:
            return ClientConfig.from_dict(json.loads(raw))
        except (json.JSONDecodeError, TypeError):
            return ClientConfig()

    def save_config(self, cfg) -> None:
        self.set_setting("client_config", json.dumps(cfg.to_dict(), ensure_ascii=False))

    # -- 版本控制 ----------------------------------------------------------

    def record_launch(self, version: str) -> dict[str, Any]:
        """记录一次客户端启动（版本号 + 时间戳），返回本次启动信息。

        启动历史保存在 settings 表的 launch_history 键中（JSON 数组，
        最多保留 20 条），供「版本信息」对话框与升级排查使用。
        """
        now = time.time()
        entry = {"version": version, "launched_at": now,
                 "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))}
        history: list[dict[str, Any]] = []
        raw = self.get_setting("launch_history")
        if raw:
            try:
                history = json.loads(raw)
            except json.JSONDecodeError:
                history = []
        history.insert(0, entry)
        del history[20:]
        try:
            self.set_setting("launch_history", json.dumps(history, ensure_ascii=False))
        except Exception:
            pass  # 记录失败不影响启动
        return entry

    def launch_history(self) -> list[dict[str, Any]]:
        """读取客户端启动历史（最新在前）。"""
        raw = self.get_setting("launch_history")
        if not raw:
            return []
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return []

    # -- 会话 --------------------------------------------------------------

    def create_conversation(self, title: str, system: str = "") -> int:
        now = time.time()
        with self._lock, self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO conversations(title,system,created_at,updated_at) VALUES(?,?,?,?)",
                (title, system, now, now),
            )
            return int(cur.lastrowid)

    def list_conversations(self, include_archived: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM conversations"
        if not include_archived:
            sql += " WHERE archived=0"
        sql += " ORDER BY updated_at DESC"
        with self.connect() as conn:
            rows = conn.execute(sql).fetchall()
            # 一次查出所有会话的消息数，避免 N+1 查询
            counts: dict[int, int] = {}
            for r in conn.execute(
                "SELECT conversation_id, COUNT(*) c FROM messages GROUP BY conversation_id"
            ).fetchall():
                counts[r["conversation_id"]] = r["c"]
            result = []
            for r in rows:
                d = dict(r)
                d["message_count"] = counts.get(r["id"], 0)
                result.append(d)
        return result

    def get_conversation(self, conv_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE id=?", (conv_id,)).fetchone()
        return dict(row) if row else None

    def update_conversation(self, conv_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._lock, self._retry_write() as conn:
            conn.execute(f"UPDATE conversations SET {cols} WHERE id=?",
                         (*fields.values(), conv_id))

    def delete_conversation(self, conv_id: int) -> None:
        with self._lock, self._retry_write() as conn:
            conn.execute("DELETE FROM messages WHERE conversation_id=?", (conv_id,))
            conn.execute("DELETE FROM conversations WHERE id=?", (conv_id,))

    def delete_conversations(self, conv_ids: list[int]) -> list[int]:
        """批量删除多个会话（单事务）。

        相比循环调 delete_conversation，只开启一次写连接 + 一次事务提交，
        大幅减少与调度线程的锁竞争时间，避免 GUI 主线程长时间阻塞。
        返回实际删除成功的会话 ID 列表。
        """
        if not conv_ids:
            return []
        deleted: list[int] = []
        with self._lock, self._retry_write(attempts=2) as conn:
            for cid in conv_ids:
                conn.execute("DELETE FROM messages WHERE conversation_id=?", (cid,))
                conn.execute("DELETE FROM conversations WHERE id=?", (cid,))
                deleted.append(cid)
        return deleted

    def rename_conversation(self, conv_id: int, title: str) -> None:
        self.update_conversation(conv_id, title=title)

    # -- 消息 --------------------------------------------------------------

    def add_message(
        self, conv_id: int, role: str, content: str, *,
        reasoning: str = "", tool_calls: Any = None, tokens: int = 0,
        meta: dict | None = None,
    ) -> int:
        now = time.time()
        with self._lock, self._retry_write() as conn:
            cur = conn.execute(
                "INSERT INTO messages(conversation_id,role,content,reasoning,tool_calls,"
                "tokens,created_at,meta) VALUES(?,?,?,?,?,?,?,?)",
                (conv_id, role, content, reasoning,
                 json.dumps(tool_calls or [], ensure_ascii=False),
                 tokens, now, json.dumps(meta or {}, ensure_ascii=False)),
            )
            conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conv_id))
            return int(cur.lastrowid)

    def get_messages(self, conv_id: int, *, include_trimmed: bool = False,
                     limit: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM messages WHERE conversation_id=?"
        if not include_trimmed:
            sql += " AND trimmed=0"
        sql += " ORDER BY id"
        params: list[Any] = [conv_id]
        # limit 语义：返回**最近** limit 条（SQL 层裁剪，避免全量读取）
        if limit:
            sql = (f"SELECT * FROM (SELECT * FROM messages "
                   f"WHERE conversation_id=? "
                   + ("AND trimmed=0 " if not include_trimmed else "")
                   + "ORDER BY id DESC LIMIT ?) ORDER BY id")
            params = [conv_id, limit]
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            try:
                d["tool_calls"] = json.loads(d["tool_calls"] or "[]")
            except json.JSONDecodeError:
                d["tool_calls"] = []
            try:
                d["meta"] = json.loads(d["meta"] or "{}")
            except json.JSONDecodeError:
                d["meta"] = {}
            items.append(d)
        return items

    def count_messages(self, conv_id: int) -> int:
        with self.connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) c FROM messages WHERE conversation_id=? AND trimmed=0",
                (conv_id,),
            ).fetchone()["c"]

    def mark_trimmed(self, message_ids: list[int]) -> None:
        if not message_ids:
            return
        with self._lock, self.connect() as conn:
            conn.executemany("UPDATE messages SET trimmed=1 WHERE id=?",
                             [(mid,) for mid in message_ids])

    def delete_message(self, message_id: int) -> None:
        with self._lock, self.connect() as conn:
            conn.execute("DELETE FROM messages WHERE id=?", (message_id,))

    def clear_messages(self, conv_id: int) -> None:
        with self._lock, self.connect() as conn:
            conn.execute("DELETE FROM messages WHERE conversation_id=?", (conv_id,))

    def conversation_tokens(self, conv_id: int) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(tokens),0) t FROM messages "
                "WHERE conversation_id=? AND trimmed=0", (conv_id,)
            ).fetchone()
        return int(row["t"])

    def conversation_tokens_batch(self, conv_ids: list[int]) -> dict[int, int]:
        """批量获取多个会话的 token 总数（一次查询，避免 N+1）。"""
        if not conv_ids:
            return {}
        placeholders = ",".join("?" * len(conv_ids))
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT conversation_id, COALESCE(SUM(tokens),0) t FROM messages "
                f"WHERE conversation_id IN ({placeholders}) AND trimmed=0 "
                f"GROUP BY conversation_id", conv_ids
            ).fetchall()
        return {r["conversation_id"]: int(r["t"]) for r in rows}

    def max_message_id(self, conv_id: int) -> int:
        """会话最大消息 id（用于上下文缓存失效判断）。"""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(id),0) m FROM messages "
                "WHERE conversation_id=?", (conv_id,)
            ).fetchone()
        return int(row["m"]) if row else 0

    def active_memory_count(self) -> int:
        """活跃记忆总数（用于上下文缓存失效判断）。"""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) c FROM memories WHERE active=1"
            ).fetchone()
        return int(row["c"]) if row else 0

    # -- 记忆 --------------------------------------------------------------

    def add_memory(self, content: str, *, scope: str = "global", kind: str = "fact",
                   keywords: str = "", importance: int = 3,
                   source_conv: int | None = None) -> int:
        now = time.time()
        with self._lock, self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO memories(scope,kind,content,keywords,importance,source_conv,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (scope, kind, content, keywords, importance, source_conv, now, now),
            )
            return int(cur.lastrowid)

    def list_memories(self, *, scope: str | None = None, include_inactive: bool = False,
                      limit: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM memories WHERE 1=1"
        params: list[Any] = []
        if scope:
            sql += " AND scope=?"
            params.append(scope)
        if not include_inactive:
            sql += " AND active=1"
        sql += " ORDER BY importance DESC, updated_at DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def update_memory(self, mem_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._lock, self._retry_write() as conn:
            conn.execute(f"UPDATE memories SET {cols} WHERE id=?",
                         (*fields.values(), mem_id))

    def delete_memory(self, mem_id: int) -> None:
        with self._lock, self._retry_write() as conn:
            conn.execute("DELETE FROM memories WHERE id=?", (mem_id,))

    def touch_memory(self, mem_id: int) -> None:
        """命中计数 +1 并按遗忘曲线强化记忆。

        被检索命中会轻微提升 importance（封顶 5）并刷新 updated_at，
        使"常用记忆"权重持续上升、"冷门记忆"自然沉降——模拟人类记忆
        的强化与遗忘曲线（艾宾浩斯），确保长期有效。
        """
        self.touch_memories([mem_id])

    def touch_memories(self, mem_ids: list[int] | tuple[int, ...]) -> None:
        """批量命中多条记忆（单事务提交），显著减少写库互斥。

        相比逐条 touch_memory()，只开启一次写连接 + 一次事务，
        在记忆检索命中多条（如注入 8 条记忆）时把 8 次串行写合并为 1 次，
        大幅降低 GUI 主线程的卡顿时间。
        """
        if not mem_ids:
            return
        now = time.time()
        params: list[tuple[float, int]] = []
        for mid in mem_ids:
            if mid is None:
                continue
            try:
                params.append((now, int(mid)))
            except (TypeError, ValueError):
                continue
        if not params:
            return
        for attempt in range(3):
            try:
                with self._lock, self._retry_write() as conn:
                    conn.executemany(
                        "UPDATE memories SET hits=hits+1, "
                        "importance=MIN(5, importance + 1), "
                        "updated_at=? WHERE id=?",
                        params)
                return
            except sqlite3.Error:
                if attempt >= 2:
                    return  # 静默放弃：命中计数丢失不影响功能
                time.sleep(0.2 * (attempt + 1))

    # -- 定时任务 ----------------------------------------------------------

    def create_schedule(self, name: str, prompt: str, trigger_kind: str,
                        trigger_expr: dict, *, conv_mode: str = "reuse",
                        conv_id: int | None = None, next_run: float = 0.0,
                        use_tools: int = 0) -> int:
        now = time.time()
        with self._lock, self._retry_write() as conn:
            cur = conn.execute(
                "INSERT INTO schedules(name,prompt,conv_mode,conv_id,trigger_kind,"
                "trigger_expr,enabled,use_tools,next_run,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (name, prompt, conv_mode, conv_id, trigger_kind,
                 json.dumps(trigger_expr, ensure_ascii=False), 1, use_tools,
                 next_run, now, now),
            )
            return int(cur.lastrowid)

    def list_schedules(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM schedules ORDER BY id").fetchall()
        items = []
        for r in rows:
            d = dict(r)
            try:
                d["trigger_expr"] = json.loads(d["trigger_expr"] or "{}")
            except json.JSONDecodeError:
                d["trigger_expr"] = {}
            items.append(d)
        return items

    def get_schedule(self, sched_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE id=?", (sched_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["trigger_expr"] = json.loads(d["trigger_expr"] or "{}")
        except json.JSONDecodeError:
            d["trigger_expr"] = {}
        return d

    def update_schedule(self, sched_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "trigger_expr" in fields and isinstance(fields["trigger_expr"], dict):
            fields["trigger_expr"] = json.dumps(fields["trigger_expr"], ensure_ascii=False)
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._lock, self._retry_write() as conn:
            conn.execute(f"UPDATE schedules SET {cols} WHERE id=?",
                         (*fields.values(), sched_id))

    def delete_schedule(self, sched_id: int) -> None:
        with self._lock, self._retry_write() as conn:
            conn.execute("DELETE FROM runs WHERE schedule_id=?", (sched_id,))
            conn.execute("DELETE FROM schedules WHERE id=?", (sched_id,))

    def due_schedules(self, now: float | None = None) -> list[dict[str, Any]]:
        now = now if now is not None else time.time()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules WHERE enabled=1 AND next_run<=? ORDER BY next_run",
                (now,),
            ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            try:
                d["trigger_expr"] = json.loads(d["trigger_expr"] or "{}")
            except json.JSONDecodeError:
                d["trigger_expr"] = {}
            items.append(d)
        return items

    # -- 运行记录 ----------------------------------------------------------

    def add_run(self, schedule_id: int, status: str, *, conv_id: int | None = None) -> int:
        with self._lock, self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO runs(schedule_id,status,started_at,conv_id) VALUES(?,?,?,?)",
                (schedule_id, status, time.time(), conv_id),
            )
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, *, output: str = "",
                   error: str = "", conv_id: int | None = None) -> None:
        with self._lock, self.connect() as conn:
            if conv_id is not None:
                conn.execute(
                    "UPDATE runs SET status=?,ended_at=?,output=?,error=?,conv_id=? "
                    "WHERE id=?",
                    (status, time.time(), output, error, conv_id, run_id),
                )
            else:
                conn.execute(
                    "UPDATE runs SET status=?,ended_at=?,output=?,error=? WHERE id=?",
                    (status, time.time(), output, error, run_id),
                )

    def list_runs(self, schedule_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = "SELECT * FROM runs"
        params: list[Any] = []
        if schedule_id is not None:
            sql += " WHERE schedule_id=?"
            params.append(schedule_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # -- 统计 --------------------------------------------------------------

    def stats(self) -> dict[str, int]:
        with self.connect() as conn:
            def count(sql: str) -> int:
                return int(conn.execute(sql).fetchone()[0])
            return {
                "conversations": count("SELECT COUNT(*) FROM conversations WHERE archived=0"),
                "messages": count("SELECT COUNT(*) FROM messages"),
                "memories": count("SELECT COUNT(*) FROM memories WHERE active=1"),
                "schedules": count("SELECT COUNT(*) FROM schedules"),
                "runs": count("SELECT COUNT(*) FROM runs"),
            }
