"""多智能体编排状态存储（P0 任务层）：独立 SQLite。

表：`orch_runs` / `orch_tasks` / `orch_dispatches` / `orch_messages` / `orch_gates` /
`orch_questions` / `orch_message_receipts`。
设计取舍：

- 独立 SQLite（`<data_dir>/orchestration.db`）而不是塞进会话 JSONL：这两类事实的生命周期
  不同——会话日志是逐轮追加的对话事实，编排记录是跨会话/可查询的任务状态；
- 一个锁 + 显式事务，单进程串行写；`journal_mode=WAL` + `busy_timeout` 兜底；
- `PRAGMA user_version` 做迁移版本（当前 v5：v1 五表、v2 自动派发/退避与令牌、
  v3 看护心跳/用量/评审意见、v4 Worker 提问 `orch_questions` 与 Dispatch `waiting` 状态、
  v5 邮件 `reply_to` 线程关联与逐读者已读/ack 回执 `orch_message_receipts`）；
- 所有状态迁移都在本层（`start_dispatch` / `settle_dispatch` / `resolve_gate`），
  调用方只能通过方法改状态，不直接碰 SQL。

结算判定（`plan_settlement`）在 `core.py`（纯函数，可单测）；本层只负责落库。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from universal_agent.orchestration.core import (
    DEFAULT_DEAD_GRACE_SECONDS,
    DEFAULT_DISPATCH_TIMEOUT,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_RETRY_DELAY,
    DEFAULT_STALL_SECONDS,
    LIVENESS_OK,
    MESSAGE_TYPES,
    OrchestrationError,
    WorkerReport,
    classify_liveness,
    deps_satisfied,
    duration_seconds,
    iso_after,
    message_reaches,
    new_id,
    plan_settlement,
    retry_due,
    run_status_for,
    valid_id,
)

DB_FILE_NAME = "orchestration.db"
SCHEMA_VERSION = 5

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS orch_runs (
  id          TEXT PRIMARY KEY,
  session_id  TEXT NOT NULL,
  objective   TEXT NOT NULL,
  coordinator TEXT NOT NULL DEFAULT 'user',
  status      TEXT NOT NULL DEFAULT 'active'
    CHECK (status IN ('active', 'completed', 'failed')),
  created_at  TEXT NOT NULL,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_orch_runs_session ON orch_runs(session_id, created_at);

CREATE TABLE IF NOT EXISTS orch_tasks (
  id            TEXT PRIMARY KEY,
  run_id        TEXT NOT NULL,
  parent_id     TEXT,
  title         TEXT,
  spec          TEXT NOT NULL,
  deps          TEXT NOT NULL DEFAULT '[]',
  status        TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'ready', 'dispatched', 'completed', 'failed', 'blocked')),
  failure_count INTEGER NOT NULL DEFAULT 0,
  result        TEXT,
  created_at    TEXT NOT NULL,
  completed_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_orch_tasks_run ON orch_tasks(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_orch_tasks_status ON orch_tasks(status);

CREATE TABLE IF NOT EXISTS orch_dispatches (
  id            TEXT PRIMARY KEY,
  run_id        TEXT NOT NULL,
  task_id       TEXT NOT NULL,
  session_id    TEXT NOT NULL,
  participant   TEXT NOT NULL,
  attempt       INTEGER NOT NULL DEFAULT 1,
  mode          TEXT NOT NULL DEFAULT 'readonly',
  status        TEXT NOT NULL DEFAULT 'dispatched'
    CHECK (status IN ('pending', 'dispatched', 'completed', 'failed', 'circuit_broken')),
  outcome       TEXT,
  last_failure  TEXT,
  summary       TEXT,
  files_modified TEXT NOT NULL DEFAULT '[]',
  error         TEXT,
  worktree      TEXT,
  output_session TEXT,
  retry_of      TEXT,
  created_at    TEXT NOT NULL,
  settled_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_orch_dispatches_task ON orch_dispatches(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_orch_dispatches_session
  ON orch_dispatches(session_id, status);

CREATE TABLE IF NOT EXISTS orch_messages (
  id          TEXT PRIMARY KEY,
  run_id      TEXT NOT NULL,
  session_id  TEXT NOT NULL,
  from_addr   TEXT NOT NULL,
  to_addr     TEXT NOT NULL,
  type        TEXT NOT NULL
    CHECK (type IN (
      'status', 'dispatch', 'worker_done', 'escalation',
      'question', 'decision_gate', 'heartbeat'
    )),
  subject     TEXT NOT NULL DEFAULT '',
  body        TEXT NOT NULL DEFAULT '',
  payload     TEXT,
  read        INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orch_messages_run ON orch_messages(run_id);

CREATE TABLE IF NOT EXISTS orch_gates (
  id          TEXT PRIMARY KEY,
  run_id      TEXT NOT NULL,
  task_id     TEXT NOT NULL,
  question    TEXT NOT NULL,
  options     TEXT NOT NULL DEFAULT '[]',
  status      TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'resolved', 'timeout')),
  resolution  TEXT,
  created_at  TEXT NOT NULL,
  resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_orch_gates_run ON orch_gates(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_orch_gates_task ON orch_gates(task_id);
"""

# v2（P1）：任务增加自动派发归属与重试退避；元数据表存进程间共享的本地上报令牌。
_SCHEMA_V2 = """
ALTER TABLE orch_tasks ADD COLUMN assignee TEXT;
ALTER TABLE orch_tasks ADD COLUMN retry_at TEXT;
CREATE TABLE IF NOT EXISTS orch_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

# v3（P2）：看护心跳与用量、评审意见（回灌给 worker 的上一轮反馈）。
_SCHEMA_V3 = """
ALTER TABLE orch_dispatches ADD COLUMN last_heartbeat_at TEXT;
ALTER TABLE orch_dispatches ADD COLUMN usage TEXT;
ALTER TABLE orch_tasks ADD COLUMN review_note TEXT;
"""

# v4（ask）：Worker 中途提问表 + Dispatch 增加 `waiting` 状态（重建表以更新 CHECK 约束）。
_SCHEMA_V4 = """
CREATE TABLE orch_dispatches_v4 (
  id            TEXT PRIMARY KEY,
  run_id        TEXT NOT NULL,
  task_id       TEXT NOT NULL,
  session_id    TEXT NOT NULL,
  participant   TEXT NOT NULL,
  attempt       INTEGER NOT NULL DEFAULT 1,
  mode          TEXT NOT NULL DEFAULT 'readonly',
  status        TEXT NOT NULL DEFAULT 'dispatched'
    CHECK (status IN ('pending', 'dispatched', 'waiting', 'completed', 'failed', 'circuit_broken')),
  outcome       TEXT,
  last_failure  TEXT,
  summary       TEXT,
  files_modified TEXT NOT NULL DEFAULT '[]',
  error         TEXT,
  worktree      TEXT,
  output_session TEXT,
  retry_of      TEXT,
  created_at    TEXT NOT NULL,
  settled_at    TEXT,
  last_heartbeat_at TEXT,
  usage         TEXT
);
INSERT INTO orch_dispatches_v4 (
  id, run_id, task_id, session_id, participant, attempt, mode, status, outcome,
  last_failure, summary, files_modified, error, worktree, output_session, retry_of,
  created_at, settled_at, last_heartbeat_at, usage
)
SELECT
  id, run_id, task_id, session_id, participant, attempt, mode, status, outcome,
  last_failure, summary, files_modified, error, worktree, output_session, retry_of,
  created_at, settled_at, last_heartbeat_at, usage
FROM orch_dispatches;
DROP TABLE orch_dispatches;
ALTER TABLE orch_dispatches_v4 RENAME TO orch_dispatches;
CREATE INDEX IF NOT EXISTS idx_orch_dispatches_task ON orch_dispatches(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_orch_dispatches_session ON orch_dispatches(session_id, status);
CREATE TABLE IF NOT EXISTS orch_questions (
  id          TEXT PRIMARY KEY,
  run_id      TEXT NOT NULL,
  session_id  TEXT NOT NULL,
  dispatch_id TEXT NOT NULL,
  task_id     TEXT NOT NULL,
  question    TEXT NOT NULL,
  options     TEXT NOT NULL DEFAULT '[]',
  status      TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'answered', 'expired')),
  answer      TEXT,
  asked_by    TEXT NOT NULL,
  answered_by TEXT,
  created_at  TEXT NOT NULL,
  answered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_orch_questions_run ON orch_questions(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_orch_questions_dispatch ON orch_questions(dispatch_id);
"""

# v5（消息投递语义）：邮件 `reply_to` 线程关联、提问记下对应邮件 id、逐读者已读/ack 回执。
_SCHEMA_V5 = """
ALTER TABLE orch_messages ADD COLUMN reply_to TEXT;
ALTER TABLE orch_questions ADD COLUMN message_id TEXT;
CREATE TABLE IF NOT EXISTS orch_message_receipts (
  message_id TEXT NOT NULL,
  reader     TEXT NOT NULL,
  read_at    TEXT,
  acked_at   TEXT,
  PRIMARY KEY (message_id, reader)
);
CREATE INDEX IF NOT EXISTS idx_orch_message_receipts_reader
  ON orch_message_receipts(reader);
"""

_MIGRATIONS: dict[int, str] = {2: _SCHEMA_V2, 3: _SCHEMA_V3, 4: _SCHEMA_V4, 5: _SCHEMA_V5}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _loads(raw: Any, fallback: Any) -> Any:
    if not isinstance(raw, str) or not raw:
        return fallback
    try:
        return json.loads(raw)
    except ValueError:
        return fallback


def _run(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "objective": row["objective"],
        "coordinator": row["coordinator"],
        "status": row["status"],
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
    }


def _task(row: sqlite3.Row) -> dict[str, Any]:
    deps = _loads(row["deps"], [])
    return {
        "id": row["id"],
        "run_id": row["run_id"],
        "parent_id": row["parent_id"],
        "title": row["title"],
        "spec": row["spec"],
        "deps": [str(item) for item in deps] if isinstance(deps, list) else [],
        "assignee": row["assignee"],
        "status": row["status"],
        "failure_count": int(row["failure_count"]),
        "retry_at": row["retry_at"],
        "review_note": row["review_note"],
        "result": row["result"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
    }


def _dispatch(row: sqlite3.Row) -> dict[str, Any]:
    files = _loads(row["files_modified"], [])
    usage = _loads(row["usage"], None)
    return {
        "id": row["id"],
        "run_id": row["run_id"],
        "task_id": row["task_id"],
        "session_id": row["session_id"],
        "participant": row["participant"],
        "attempt": int(row["attempt"]),
        "mode": row["mode"],
        "status": row["status"],
        "outcome": row["outcome"],
        "last_failure": row["last_failure"],
        "summary": row["summary"],
        "files_modified": [str(item) for item in files] if isinstance(files, list) else [],
        "error": row["error"],
        "worktree": row["worktree"],
        "output_session": row["output_session"],
        "retry_of": row["retry_of"],
        "usage": usage if isinstance(usage, dict) else None,
        "last_heartbeat_at": row["last_heartbeat_at"],
        "created_at": row["created_at"],
        "settled_at": row["settled_at"],
    }


def _message(row: sqlite3.Row) -> dict[str, Any]:
    payload = _loads(row["payload"], None)
    return {
        "id": row["id"],
        "run_id": row["run_id"],
        "session_id": row["session_id"],
        "from": row["from_addr"],
        "to": row["to_addr"],
        "type": row["type"],
        "subject": row["subject"],
        "body": row["body"],
        "payload": payload if isinstance(payload, dict) else None,
        "reply_to": row["reply_to"],
        "read": bool(row["read"]),
        "created_at": row["created_at"],
    }


def _gate(row: sqlite3.Row) -> dict[str, Any]:
    options = _loads(row["options"], [])
    return {
        "id": row["id"],
        "run_id": row["run_id"],
        "task_id": row["task_id"],
        "question": row["question"],
        "options": [str(item) for item in options] if isinstance(options, list) else [],
        "status": row["status"],
        "resolution": row["resolution"],
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
    }


def _question(row: sqlite3.Row) -> dict[str, Any]:
    options = _loads(row["options"], [])
    return {
        "id": row["id"],
        "run_id": row["run_id"],
        "session_id": row["session_id"],
        "dispatch_id": row["dispatch_id"],
        "task_id": row["task_id"],
        "question": row["question"],
        "options": [str(item) for item in options] if isinstance(options, list) else [],
        "status": row["status"],
        "answer": row["answer"],
        "asked_by": row["asked_by"],
        "answered_by": row["answered_by"],
        "message_id": row["message_id"],
        "created_at": row["created_at"],
        "answered_at": row["answered_at"],
    }


def _empty_tokens() -> dict[str, int]:
    return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


def _dispatch_stats(dispatches: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """一组派发的汇总：次数、失败数、改动文件、耗时（已结算）与 token 用量。"""
    tokens = _empty_tokens()
    files: set[str] = set()
    duration = 0.0
    failed = 0
    for item in dispatches:
        if item.get("status") in ("failed", "circuit_broken"):
            failed += 1
        for path in item.get("files_modified") or []:
            files.add(str(path))
        duration += duration_seconds(item.get("created_at"), item.get("settled_at"))
        usage = item.get("usage")
        if isinstance(usage, Mapping):
            tokens["input_tokens"] += int(usage.get("input_tokens", 0) or 0)
            tokens["output_tokens"] += int(usage.get("output_tokens", 0) or 0)
            tokens["total_tokens"] += int(usage.get("total_tokens", 0) or 0)
    return {
        "dispatches_total": len(dispatches),
        "dispatches_failed": failed,
        "files_modified": sorted(files),
        "duration_seconds": round(duration, 3),
        "tokens": tokens,
    }


def _run_stats(
    tasks: Sequence[dict[str, Any]], dispatches: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    by_status: dict[str, int] = {}
    for task in tasks:
        status = str(task.get("status") or "")
        if status:
            by_status[status] = by_status.get(status, 0) + 1
    aggregate = _dispatch_stats(dispatches)
    return {
        "tasks_total": len(tasks),
        "tasks_by_status": by_status,
        "dispatches_total": aggregate["dispatches_total"],
        "dispatches_failed": aggregate["dispatches_failed"],
        "files_changed": aggregate["files_modified"],
        "duration_seconds": aggregate["duration_seconds"],
        "tokens": aggregate["tokens"],
    }


class OrchestrationStore:
    """编排状态仓库（SQLite）。连接在首次访问时惰性建立；所有公开方法线程安全。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        clock: Callable[[], str] | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_delay: float = DEFAULT_RETRY_DELAY,
    ) -> None:
        self.path = Path(data_dir) / DB_FILE_NAME
        self._clock = clock or _now_iso
        self.max_attempts = max_attempts
        self.retry_delay = retry_delay
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    # —— 连接与迁移 ——

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # 事务全部由 `_tx()` 显式控制（BEGIN IMMEDIATE / COMMIT / ROLLBACK），
            # 关掉 Python 的隐式事务，避免 `executescript` / DML 自动开事务互相打架。
            conn = sqlite3.connect(
                self.path, check_same_thread=False, timeout=5.0, isolation_level=None
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._migrate(conn)
            self._conn = conn
        return self._conn

    def _migrate(self, conn: sqlite3.Connection) -> None:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version < 1:
            conn.executescript(_SCHEMA_V1)
            conn.execute("PRAGMA user_version = 1")
            version = 1
        while version < SCHEMA_VERSION:
            next_version = version + 1
            script = _MIGRATIONS.get(next_version)
            if script is None:  # pragma: no cover - 版本号与迁移表不一致时显式报错
                raise RuntimeError(f"缺少编排库迁移脚本：v{next_version}")
            conn.executescript(script)
            conn.execute(f"PRAGMA user_version = {next_version}")
            version = next_version
        conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """写事务：锁内 BEGIN IMMEDIATE，异常回滚。"""
        conn = self._db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    # —— 内部查询（须在锁内调用） ——

    def _run_by_id(self, conn: sqlite3.Connection, run_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM orch_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise OrchestrationError("RUN_NOT_FOUND", f"未知运行：{run_id}", status=404)
        return _run(row)

    def _task_by_id(self, conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM orch_tasks WHERE id = ?", (task_id,)).fetchone()
        return _task(row) if row is not None else None

    def _dispatch_by_id(self, conn: sqlite3.Connection, dispatch_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM orch_dispatches WHERE id = ?", (dispatch_id,)).fetchone()
        return _dispatch(row) if row is not None else None

    def _insert_message(
        self,
        conn: sqlite3.Connection,
        *,
        run: dict[str, Any],
        session_id: str,
        from_addr: str,
        to_addr: str,
        message_type: str,
        subject: str,
        body: str,
        payload: dict[str, Any] | None = None,
        reply_to: str | None = None,
        now: str,
    ) -> str:
        message_id = new_id("msg")
        conn.execute(
            "INSERT INTO orch_messages (id, run_id, session_id, from_addr, to_addr, type,"
            " subject, body, payload, reply_to, read, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (
                message_id,
                run["id"],
                session_id,
                from_addr,
                to_addr,
                message_type,
                subject[:200],
                body[:4000],
                json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                reply_to,
                now,
            ),
        )
        return message_id

    def _refresh_run_status(self, conn: sqlite3.Connection, run_id: str, now: str) -> None:
        rows = conn.execute("SELECT status FROM orch_tasks WHERE run_id = ?", (run_id,)).fetchall()
        status = run_status_for([str(row["status"]) for row in rows])
        finished_at = None if status == "active" else now
        conn.execute(
            "UPDATE orch_runs SET status = ?, finished_at = ? WHERE id = ?",
            (status, finished_at, run_id),
        )

    def _promote_tasks(self, conn: sqlite3.Connection, run_id: str) -> None:
        """依赖全部完成的 `pending` 任务推进到 `ready`。"""
        rows = conn.execute("SELECT * FROM orch_tasks WHERE run_id = ?", (run_id,)).fetchall()
        statuses = {str(row["id"]): str(row["status"]) for row in rows}
        for row in rows:
            if row["status"] != "pending":
                continue
            deps = _task(row)["deps"]
            if deps_satisfied(deps, statuses):
                conn.execute("UPDATE orch_tasks SET status = 'ready' WHERE id = ?", (row["id"],))
                statuses[str(row["id"])] = "ready"

    # —— Run ——

    def ensure_run(
        self,
        session_id: str,
        *,
        objective: str,
        coordinator: str = "user",
    ) -> dict[str, Any]:
        """取该会话最近一个 Run；没有则新建；已结案的 Run 重新激活。"""
        with self._lock:
            conn = self._db()
            row = conn.execute(
                "SELECT * FROM orch_runs WHERE session_id = ?"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            if row is not None:
                run = _run(row)
                if run["status"] != "active":
                    with self._tx() as tx:
                        tx.execute(
                            "UPDATE orch_runs SET status = 'active', finished_at = NULL"
                            " WHERE id = ?",
                            (run["id"],),
                        )
                    run["status"] = "active"
                    run["finished_at"] = None
                return run
            now = self._clock()
            run_id = new_id("run")
            with self._tx() as tx:
                tx.execute(
                    "INSERT INTO orch_runs (id, session_id, objective, coordinator, status,"
                    " created_at) VALUES (?, ?, ?, ?, 'active', ?)",
                    (run_id, session_id, objective[:500], coordinator[:60], now),
                )
            return self._run_by_id(conn, run_id)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db().execute("SELECT * FROM orch_runs WHERE id = ?", (run_id,)).fetchone()
            return _run(row) if row is not None else None

    def latest_run(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._db()
            row = conn.execute(
                "SELECT * FROM orch_runs WHERE session_id = ?"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            return _run(row) if row is not None else None

    # —— Task ——

    def create_task(
        self,
        run_id: str,
        spec: str,
        *,
        task_id: str | None = None,
        title: str | None = None,
        parent_id: str | None = None,
        deps: Sequence[str] = (),
        assignee: str | None = None,
    ) -> dict[str, Any]:
        """新建任务：无依赖（或依赖均已完成）为 `ready`，否则 `pending`。

        `assignee` 非空时任务由监督器在就绪（且退避到期）后自动派发给该参与者；
        为空则只等待人工派发。
        """
        with self._lock:
            conn = self._db()
            run = self._run_by_id(conn, run_id)
            identifier = task_id or new_id("task")
            if not valid_id(identifier):
                raise OrchestrationError(
                    "INVALID_TASK_ID",
                    "任务标识只能包含字母、数字、下划线与连字符（最长 48）",
                    status=400,
                )
            if self._task_by_id(conn, identifier) is not None:
                raise OrchestrationError("TASK_EXISTS", f"任务已存在：{identifier}", status=409)
            dep_list: list[str] = []
            for dep in deps:
                item = str(dep).strip()
                if item and item not in dep_list:
                    dep_list.append(item)
            status = "ready"
            if dep_list:
                rows = conn.execute(
                    "SELECT id, status FROM orch_tasks WHERE run_id = ?", (run_id,)
                ).fetchall()
                statuses = {str(row["id"]): str(row["status"]) for row in rows}
                status = "ready" if deps_satisfied(dep_list, statuses) else "pending"
            clean_assignee = (assignee or "").strip() or None
            now = self._clock()
            with self._tx() as tx:
                tx.execute(
                    "INSERT INTO orch_tasks (id, run_id, parent_id, title, spec, deps, status,"
                    " failure_count, assignee, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                    (
                        identifier,
                        run_id,
                        parent_id,
                        (title or "").strip() or None,
                        spec,
                        json.dumps(dep_list, ensure_ascii=False),
                        status,
                        clean_assignee,
                        now,
                    ),
                )
                self._refresh_run_status(tx, run["id"], now)
            created = self._task_by_id(conn, identifier)
            assert created is not None
            return created

    def ensure_claimed_task(
        self,
        run_id: str,
        task_id: str,
        *,
        spec: str,
        title: str | None = None,
    ) -> dict[str, Any]:
        """写任务（M3 claim）与编排 Task 的统一映射：同一 task_id 即同一个 Task。

        不存在则建一个 `ready` 任务；已存在但处于终态/阻塞（上一轮已结束或曾升级）时
        重置为 `ready` 并清零失败计数——新的领取代表新一轮工作。
        """
        with self._lock:
            conn = self._db()
            existing = self._task_by_id(conn, task_id)
            if existing is None:
                return self.create_task(run_id, spec, task_id=task_id, title=title)
            if existing["status"] != "ready":
                now = self._clock()
                with self._tx() as tx:
                    tx.execute(
                        "UPDATE orch_tasks SET status = 'ready', result = NULL,"
                        " failure_count = 0, retry_at = NULL, completed_at = NULL WHERE id = ?",
                        (task_id,),
                    )
                    self._refresh_run_status(tx, run_id, now)
                refreshed = self._task_by_id(conn, task_id)
                assert refreshed is not None
                return refreshed
            return existing

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._task_by_id(self._db(), task_id)

    def list_tasks(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = (
                self._db()
                .execute("SELECT * FROM orch_tasks WHERE run_id = ? ORDER BY rowid", (run_id,))
                .fetchall()
            )
            return [_task(row) for row in rows]

    # —— Dispatch ——

    def start_dispatch(
        self,
        run_id: str,
        task_id: str,
        *,
        session_id: str,
        participant: str,
        mode: str = "readonly",
        worktree: str | None = None,
    ) -> dict[str, Any]:
        """为 `ready` 任务开一次新的执行尝试；同一任务同时只能有一个在途 Dispatch。"""
        with self._lock:
            conn = self._db()
            run = self._run_by_id(conn, run_id)
            task = self._task_by_id(conn, task_id)
            if task is None:
                raise OrchestrationError("TASK_NOT_FOUND", f"未知任务：{task_id}", status=404)
            if task["status"] != "ready":
                raise OrchestrationError(
                    "TASK_NOT_READY",
                    f"任务当前状态为 {task['status']}，只有 ready 的任务可以派发",
                    status=409,
                )
            previous = conn.execute(
                "SELECT * FROM orch_dispatches WHERE task_id = ?"
                " ORDER BY created_at DESC, rowid DESC",
                (task_id,),
            ).fetchall()
            attempt = len(previous) + 1
            retry_of = next(
                (
                    str(row["id"])
                    for row in previous
                    if row["status"] in ("failed", "circuit_broken")
                ),
                None,
            )
            dispatch_id = new_id("dsp")
            now = self._clock()
            with self._tx() as tx:
                tx.execute(
                    "INSERT INTO orch_dispatches (id, run_id, task_id, session_id, participant,"
                    " attempt, mode, status, worktree, retry_of, last_heartbeat_at, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 'dispatched', ?, ?, ?, ?)",
                    (
                        dispatch_id,
                        run_id,
                        task_id,
                        session_id,
                        participant,
                        attempt,
                        mode,
                        worktree,
                        retry_of,
                        now,
                        now,
                    ),
                )
                tx.execute(
                    "UPDATE orch_tasks SET status = 'dispatched', retry_at = NULL WHERE id = ?",
                    (task_id,),
                )
                self._insert_message(
                    tx,
                    run=run,
                    session_id=session_id,
                    from_addr=run["coordinator"],
                    to_addr=participant,
                    message_type="dispatch",
                    subject=(task["title"] or task["spec"])[:120],
                    body=task["spec"],
                    payload={"dispatch_id": dispatch_id, "task_id": task_id, "attempt": attempt},
                    now=now,
                )
            created = self._dispatch_by_id(conn, dispatch_id)
            assert created is not None
            return created

    def get_dispatch(self, dispatch_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._dispatch_by_id(self._db(), dispatch_id)

    def list_dispatches(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = (
                self._db()
                .execute("SELECT * FROM orch_dispatches WHERE run_id = ? ORDER BY rowid", (run_id,))
                .fetchall()
            )
            return [_dispatch(row) for row in rows]

    def touch_dispatch(self, dispatch_id: str, *, now: str | None = None) -> bool:
        """记录在途派发的心跳（事件推进时间）；已结算/未知的派发不更新，返回是否命中。"""
        stamp = now or self._clock()
        with self._lock:
            with self._tx() as tx:
                cursor = tx.execute(
                    "UPDATE orch_dispatches SET last_heartbeat_at = ?"
                    " WHERE id = ? AND status = 'dispatched'",
                    (stamp, dispatch_id),
                )
                return int(cursor.rowcount or 0) > 0

    def watchdog_dispatches(
        self,
        *,
        now: str | None = None,
        timeout_s: float = DEFAULT_DISPATCH_TIMEOUT,
        stall_s: float = DEFAULT_STALL_SECONDS,
    ) -> list[dict[str, Any]]:
        """看护扫描：返回已超时（`timeout`）或长期无心跳（`stalled`）的在途派发。

        仅看时间信号；进程是否仍存活由调用方的活跃执行器表判断（失联走 `lost`）。
        """
        current = now or self._clock()
        with self._lock:
            rows = (
                self._db()
                .execute("SELECT * FROM orch_dispatches WHERE status = 'dispatched'")
                .fetchall()
            )
            flagged: list[dict[str, Any]] = []
            for row in rows:
                item = _dispatch(row)
                liveness = classify_liveness(
                    created_at=item["created_at"],
                    last_heartbeat_at=item["last_heartbeat_at"],
                    now=current,
                    timeout_s=timeout_s,
                    stall_s=stall_s,
                )
                if liveness != LIVENESS_OK:
                    item["liveness"] = liveness
                    flagged.append(item)
            return flagged

    def orphan_dispatches(
        self,
        *,
        active_ids: Iterable[str] = (),
        grace_s: float = DEFAULT_DEAD_GRACE_SECONDS,
        now: str | None = None,
    ) -> list[dict[str, Any]]:
        """失联扫描：状态仍在途、但不在活跃执行器集合里且超过宽限期的派发。

        与 `reconcile_lost` 的区别：那个只看重启对账（启动时一次性），这个在运行中
        周期调用，用来发现"记录还是 dispatched、但进程里已经没有任何执行器在跑"的孤儿
        （执行器提前退出、异常跳过收尾等）。
        """
        active = {str(item) for item in active_ids}
        current = now or self._clock()
        with self._lock:
            rows = (
                self._db()
                .execute("SELECT * FROM orch_dispatches WHERE status = 'dispatched'")
                .fetchall()
            )
            orphans: list[dict[str, Any]] = []
            for row in rows:
                item = _dispatch(row)
                if item["id"] in active:
                    continue
                reference = item["last_heartbeat_at"] or item["created_at"]
                if duration_seconds(reference, current) >= grace_s:
                    orphans.append(item)
            return orphans

    def in_flight_count(self) -> int:
        """当前在途（`dispatched`）的派发总数：监督器据此控制并发上限。"""
        with self._lock:
            row = (
                self._db()
                .execute(
                    "SELECT COUNT(*) AS total FROM orch_dispatches WHERE status = 'dispatched'"
                )
                .fetchone()
            )
            return int(row["total"]) if row is not None else 0

    def due_tasks(self, now: str | None = None) -> list[dict[str, Any]]:
        """监督器候选：`ready` 且指定了执行者、退避已到期的任务（按创建顺序）。

        返回的任务额外带 `session_id`（所属 Run 的会话），供监督器直接派发。
        """
        current = now or self._clock()
        with self._lock:
            rows = (
                self._db()
                .execute(
                    "SELECT t.*, r.session_id AS session_id FROM orch_tasks t"
                    " JOIN orch_runs r ON r.id = t.run_id"
                    " WHERE t.status = 'ready' AND t.assignee IS NOT NULL AND t.assignee != ''"
                    " ORDER BY t.rowid"
                )
                .fetchall()
            )
            result: list[dict[str, Any]] = []
            for row in rows:
                task = _task(row)
                if not retry_due(task["retry_at"], current):
                    continue
                task["session_id"] = str(row["session_id"])
                result.append(task)
            return result

    def settle_dispatch(
        self,
        dispatch_id: str,
        *,
        report: WorkerReport | None,
        turn_status: str = "completed",
        error: str | None = None,
        output_session: str | None = None,
        write_task: bool = False,
        usage: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """结算一次在途 Dispatch：写回结论、推进任务与 Run、投递汇报邮件。

        幂等且防迟到：只有 `dispatched` / `waiting`（等待答复中又直接收尾）状态可结算；
        重复/过期的汇报返回 `{"settled": False, "reason": "already_settled"}` 且不改任何状态。
        结算会顺带把该派发未决的提问标记为 `expired`。

        `write_task=True` 时（写任务回合）：worker 汇报成功只把 Dispatch 置
        `completed`，Task 回到 `ready` 等待评审——写任务以评审结论定稿
        （`record_review(approved=True)` → `completed`；`False` → `failed`）。
        """
        with self._lock:
            conn = self._db()
            dispatch = self._dispatch_by_id(conn, dispatch_id)
            if dispatch is None:
                raise OrchestrationError(
                    "DISPATCH_NOT_FOUND", f"未知派发：{dispatch_id}", status=404
                )
            if dispatch["status"] not in ("dispatched", "waiting"):
                return {
                    "settled": False,
                    "reason": "already_settled",
                    "dispatch": dispatch,
                    "task": self._task_by_id(conn, dispatch["task_id"]),
                }
            run = self._run_by_id(conn, dispatch["run_id"])
            task = self._task_by_id(conn, dispatch["task_id"])
            if task is None:
                raise OrchestrationError(
                    "TASK_NOT_FOUND", f"任务不存在：{dispatch['task_id']}", status=404
                )
            plan = plan_settlement(
                report,
                turn_status,
                failure_count=task["failure_count"],
                max_attempts=self.max_attempts,
                error=error,
            )
            now = self._clock()
            failure_count = task["failure_count"] + (1 if plan.failure_increment else 0)
            files = list(report.files) if report is not None else []
            summary = report.summary if report is not None else None
            waiting_review = write_task and plan.task_status == "completed"
            task_status = "ready" if waiting_review else plan.task_status
            result = None
            completed_at = None
            retry_at: str | None = None
            if plan.task_status == "completed":
                result = report.summary if report is not None else ""
                if not waiting_review:
                    completed_at = now
            elif plan.task_status == "failed":
                result = plan.message_body
                completed_at = now
            elif task_status == "ready" and task.get("assignee"):
                # 失败/中止回到 ready 且指定了执行者：退避后再由监督器自动重派，
                # 避免立即重试（或用户刚取消就被自动拉起）形成紧密循环。
                retry_at = iso_after(now, self.retry_delay)
            with self._tx() as tx:
                tx.execute(
                    "UPDATE orch_dispatches SET status = ?, outcome = ?, last_failure = ?,"
                    " summary = ?, files_modified = ?, error = ?,"
                    " output_session = COALESCE(?, output_session),"
                    " usage = COALESCE(?, usage), settled_at = ?"
                    " WHERE id = ?",
                    (
                        plan.dispatch_status,
                        plan.outcome,
                        plan.last_failure,
                        summary,
                        json.dumps(files, ensure_ascii=False),
                        (error or plan.message_body)[:1000] if error else None,
                        output_session,
                        json.dumps(usage, ensure_ascii=False) if usage is not None else None,
                        now,
                        dispatch_id,
                    ),
                )
                tx.execute(
                    "UPDATE orch_tasks SET status = ?, failure_count = ?, result = ?,"
                    " completed_at = ?, retry_at = ? WHERE id = ?",
                    (task_status, failure_count, result, completed_at, retry_at, task["id"]),
                )
                tx.execute(
                    "UPDATE orch_questions SET status = 'expired'"
                    " WHERE dispatch_id = ? AND status = 'pending'",
                    (dispatch_id,),
                )
                self._insert_message(
                    tx,
                    run=run,
                    session_id=dispatch["session_id"],
                    from_addr=dispatch["participant"],
                    to_addr=run["coordinator"],
                    message_type=plan.message_type,
                    subject=plan.message_subject,
                    body=plan.message_body,
                    payload={
                        "dispatch_id": dispatch_id,
                        "task_id": task["id"],
                        "outcome": plan.outcome,
                        "last_failure": plan.last_failure,
                        "files_modified": files,
                        "awaiting_review": waiting_review,
                        **({"usage": usage} if usage is not None else {}),
                    },
                    now=now,
                )
                if task_status == "completed":
                    self._promote_tasks(tx, run["id"])
                self._refresh_run_status(tx, run["id"], now)
            settled = self._dispatch_by_id(conn, dispatch_id)
            assert settled is not None
            return {
                "settled": True,
                "dispatch": settled,
                "task": self._task_by_id(conn, task["id"]),
            }

    def record_review(
        self,
        task_id: str,
        *,
        approved: bool,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        """写任务评审结论：`approved=True`（merge）→ Task `completed`；`False`（reject）→ `failed`。

        任务不存在返回 None（兼容未进入编排映射的历史任务）。结论幂等：同结论重复
        提交不改状态、不重复投递邮件；结论改变（先 merge 后 reject 已被上层拦截，
        此处仍会按最后一次结论落库，但只允许非争议路径调用）。
        """
        with self._lock:
            conn = self._db()
            task = self._task_by_id(conn, task_id)
            if task is None:
                return None
            target = "completed" if approved else "failed"
            if task["status"] == target:
                return task
            run = self._run_by_id(conn, task["run_id"])
            now = self._clock()
            clean_note = (note or "").strip()
            result = clean_note or ("merged" if approved else "rejected")
            subject = f"review: {'merged' if approved else 'rejected'}"
            with self._tx() as tx:
                tx.execute(
                    "UPDATE orch_tasks SET status = ?, result = ?, review_note = ?,"
                    " completed_at = ? WHERE id = ?",
                    (target, result, clean_note or None, now, task_id),
                )
                self._insert_message(
                    tx,
                    run=run,
                    session_id=run["session_id"],
                    from_addr=run["coordinator"],
                    to_addr=run["coordinator"],
                    message_type="status",
                    subject=subject,
                    body=clean_note or result,
                    payload={"task_id": task_id, "approved": approved},
                    now=now,
                )
                if clean_note:
                    # 评审意见同时投递给最近一次执行该任务的 worker 邮箱，并随下次
                    # 写派发的提示词回灌（`review_note`）。
                    worker = conn.execute(
                        "SELECT participant FROM orch_dispatches WHERE task_id = ?"
                        " ORDER BY rowid DESC LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    if worker is not None:
                        self._insert_message(
                            tx,
                            run=run,
                            session_id=run["session_id"],
                            from_addr=run["coordinator"],
                            to_addr=str(worker["participant"]),
                            message_type="status",
                            subject=subject,
                            body=clean_note,
                            payload={
                                "task_id": task_id,
                                "approved": approved,
                                "note": clean_note,
                            },
                            now=now,
                        )
                if approved:
                    self._promote_tasks(tx, run["id"])
                self._refresh_run_status(tx, run["id"], now)
            return self._task_by_id(conn, task_id)

    def reconcile_lost(
        self,
        *,
        session_id: str | None = None,
        active_dispatch_ids: Iterable[str] = (),
    ) -> list[dict[str, Any]]:
        """重启对账：把已不在本进程在途集合里的 `dispatched` 记为 `lost`。

        沉默/超时不算退出证明，但进程重启后这些尝试已无人收尾——必须落一个明确失败
        （`last_failure=lost`）并让任务回到可重试/可熔断轨道，而不是永远停在 `dispatched`。
        """
        active = {str(item) for item in active_dispatch_ids}
        with self._lock:
            conn = self._db()
            if session_id is None:
                rows = conn.execute(
                    "SELECT * FROM orch_dispatches WHERE status = 'dispatched'"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM orch_dispatches WHERE status = 'dispatched' AND session_id = ?",
                    (session_id,),
                ).fetchall()
            settled: list[dict[str, Any]] = []
            for row in rows:
                dispatch_id = str(row["id"])
                if dispatch_id in active:
                    continue
                result = self.settle_dispatch(
                    dispatch_id,
                    report=None,
                    turn_status="lost",
                    error="派发所在进程已结束（重启对账），无法确认结果",
                )
                if result.get("settled") is True:
                    settled.append(result)
            return settled

    def submit_report(self, dispatch_id: str, report: WorkerReport) -> dict[str, Any]:
        """worker 经 CLI/HTTP 通道上报收尾块：直接结算该次派发（先到者生效）。

        - 派发不存在 → `DISPATCH_NOT_FOUND`（404）；
        - 已被结算（包括通道抢先、或回合已正常收尾）→ `DISPATCH_ALREADY_SETTLED`（409），
          与幂等防迟到一致：迟到/重复的上报不能改写已落库的结论。
        写任务的结算语义与回合收尾一致（成功回到 `ready` 等待评审）。
        """
        with self._lock:
            dispatch = self._dispatch_by_id(self._db(), dispatch_id)
            if dispatch is None:
                raise OrchestrationError(
                    "DISPATCH_NOT_FOUND", f"未知派发：{dispatch_id}", status=404
                )
            if dispatch["status"] not in ("dispatched", "waiting"):
                raise OrchestrationError(
                    "DISPATCH_ALREADY_SETTLED",
                    f"派发已结算（{dispatch['status']}），上报不再生效",
                    status=409,
                )
            return self.settle_dispatch(
                dispatch_id,
                report=report,
                turn_status="completed",
                write_task=dispatch["mode"] == "write",
            )

    def report_token(self) -> str:
        """本地上报通道令牌：落库共享，服务端与 CLI 两侧读到同一个值（首次调用生成）。"""
        with self._lock:
            conn = self._db()
            row = conn.execute("SELECT value FROM orch_meta WHERE key = 'report_token'").fetchone()
            if row is not None:
                return str(row["value"])
            token = secrets.token_urlsafe(24)
            with self._tx() as tx:
                tx.execute(
                    "INSERT OR IGNORE INTO orch_meta (key, value) VALUES ('report_token', ?)",
                    (token,),
                )
            row = conn.execute("SELECT value FROM orch_meta WHERE key = 'report_token'").fetchone()
            return str(row["value"]) if row is not None else token

    # —— DecisionGate ——

    def create_gate(
        self,
        run_id: str,
        task_id: str,
        *,
        question: str,
        options: Sequence[str] = (),
    ) -> dict[str, Any]:
        """给任务加门禁：任务转为 `blocked`，直到门禁被决议（第一次决议生效）。"""
        with self._lock:
            conn = self._db()
            run = self._run_by_id(conn, run_id)
            task = self._task_by_id(conn, task_id)
            if task is None:
                raise OrchestrationError("TASK_NOT_FOUND", f"未知任务：{task_id}", status=404)
            if task["status"] not in ("pending", "ready"):
                raise OrchestrationError(
                    "TASK_BUSY",
                    f"任务当前状态为 {task['status']}，只有 pending/ready 任务可以加门禁",
                    status=409,
                )
            gate_id = new_id("gate")
            now = self._clock()
            option_list = [str(item) for item in options]
            with self._tx() as tx:
                tx.execute(
                    "INSERT INTO orch_gates (id, run_id, task_id, question, options, status,"
                    " created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                    (gate_id, run_id, task_id, question, json.dumps(option_list), now),
                )
                tx.execute("UPDATE orch_tasks SET status = 'blocked' WHERE id = ?", (task_id,))
                self._insert_message(
                    tx,
                    run=run,
                    session_id=run["session_id"],
                    from_addr=run["coordinator"],
                    to_addr=run["coordinator"],
                    message_type="decision_gate",
                    subject=question[:120],
                    body=question,
                    payload={"gate_id": gate_id, "task_id": task_id, "options": option_list},
                    now=now,
                )
                self._refresh_run_status(tx, run_id, now)
            row = conn.execute("SELECT * FROM orch_gates WHERE id = ?", (gate_id,)).fetchone()
            assert row is not None
            return _gate(row)

    def get_gate(self, gate_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db().execute("SELECT * FROM orch_gates WHERE id = ?", (gate_id,)).fetchone()
            return _gate(row) if row is not None else None

    def resolve_gate(self, gate_id: str, resolution: str) -> dict[str, Any]:
        """决议门禁：第一次决议生效；重复同答案幂等，不同答案报 `ANSWER_CONFLICT`。"""
        clean = (resolution or "").strip()
        if not clean:
            raise OrchestrationError("INVALID_RESOLUTION", "门禁决议不能为空", status=400)
        with self._lock:
            conn = self._db()
            row = conn.execute("SELECT * FROM orch_gates WHERE id = ?", (gate_id,)).fetchone()
            if row is None:
                raise OrchestrationError("GATE_NOT_FOUND", f"未知门禁：{gate_id}", status=404)
            gate = _gate(row)
            if gate["status"] == "resolved":
                if gate["resolution"] == clean:
                    return gate
                raise OrchestrationError(
                    "ANSWER_CONFLICT",
                    f"门禁已由「{gate['resolution']}」决议，不能改判为「{clean}」",
                    status=409,
                )
            now = self._clock()
            with self._tx() as tx:
                tx.execute(
                    "UPDATE orch_gates SET status = 'resolved', resolution = ?, resolved_at = ?"
                    " WHERE id = ?",
                    (clean, now, gate_id),
                )
                task = self._task_by_id(conn, gate["task_id"])
                if task is not None and task["status"] == "blocked":
                    tasks = conn.execute(
                        "SELECT * FROM orch_tasks WHERE run_id = ?", (gate["run_id"],)
                    ).fetchall()
                    statuses = {str(item["id"]): str(item["status"]) for item in tasks}
                    next_status = "ready" if deps_satisfied(task["deps"], statuses) else "pending"
                    tx.execute(
                        "UPDATE orch_tasks SET status = ?, retry_at = NULL WHERE id = ?",
                        (next_status, task["id"]),
                    )
                self._refresh_run_status(tx, gate["run_id"], now)
            resolved = self.get_gate(gate_id)
            assert resolved is not None
            return resolved

    def list_gates(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = (
                self._db()
                .execute("SELECT * FROM orch_gates WHERE run_id = ? ORDER BY rowid", (run_id,))
                .fetchall()
            )
            return [_gate(row) for row in rows]

    # —— Question（worker 中途提问与答复唤醒） ——

    def ask_question(
        self,
        dispatch_id: str,
        question: str,
        *,
        options: Sequence[str] = (),
        asked_by: str | None = None,
    ) -> dict[str, Any]:
        """worker 中途提问：派发转 `waiting`、登记未决提问并投递 `question` 邮件。

        只有仍在途（`dispatched` / 已因上一次提问 `waiting`）的派发可以提问；同一派发
        可先后提多个问题，未决以最新一条为准。登记后派发不参与超时/失联看护，直到
        协调者答复后唤醒或随结算作废。
        """
        clean = (question or "").strip()
        if not clean:
            raise OrchestrationError("INVALID_QUESTION", "提问内容不能为空", status=400)
        option_list: list[str] = []
        for item in options:
            text = str(item).strip()
            if text and text not in option_list:
                option_list.append(text[:120])
        with self._lock:
            conn = self._db()
            dispatch = self._dispatch_by_id(conn, dispatch_id)
            if dispatch is None:
                raise OrchestrationError(
                    "DISPATCH_NOT_FOUND", f"未知派发：{dispatch_id}", status=404
                )
            if dispatch["status"] not in ("dispatched", "waiting"):
                raise OrchestrationError(
                    "DISPATCH_NOT_ACTIVE",
                    f"派发已结算（{dispatch['status']}），不能再提问",
                    status=409,
                )
            run = self._run_by_id(conn, dispatch["run_id"])
            asker = (asked_by or "").strip() or str(dispatch["participant"])
            now = self._clock()
            question_id = new_id("q")
            with self._tx() as tx:
                message_id = self._insert_message(
                    tx,
                    run=run,
                    session_id=dispatch["session_id"],
                    from_addr=asker,
                    to_addr=run["coordinator"],
                    message_type="question",
                    subject=clean[:120],
                    body=clean,
                    payload={
                        "question_id": question_id,
                        "dispatch_id": dispatch_id,
                        "task_id": dispatch["task_id"],
                        "options": option_list,
                    },
                    now=now,
                )
                tx.execute(
                    "INSERT INTO orch_questions (id, run_id, session_id, dispatch_id, task_id,"
                    " question, options, status, asked_by, message_id, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                    (
                        question_id,
                        run["id"],
                        dispatch["session_id"],
                        dispatch_id,
                        dispatch["task_id"],
                        clean[:2000],
                        json.dumps(option_list, ensure_ascii=False),
                        asker[:60],
                        message_id,
                        now,
                    ),
                )
                tx.execute(
                    "UPDATE orch_dispatches SET status = 'waiting' WHERE id = ?", (dispatch_id,)
                )
            row = conn.execute(
                "SELECT * FROM orch_questions WHERE id = ?", (question_id,)
            ).fetchone()
            assert row is not None
            return _question(row)

    def answer_question(
        self,
        question_id: str,
        answer: str,
        *,
        answered_by: str | None = None,
    ) -> dict[str, Any]:
        """答复 worker 提问：`pending` → `answered` 并投递答复邮件；返回提问/派发/任务。

        重复提交同一答案幂等（不重复投递）；不同答案报 `ANSWER_CONFLICT`；已随结算
        作废（`expired`）报 `QUESTION_EXPIRED`。派发保持 `waiting`，由调用方/监督器
        唤醒同一 worker 续跑（把答复注入续跑回合）。
        """
        clean = (answer or "").strip()
        if not clean:
            raise OrchestrationError("INVALID_ANSWER", "答复内容不能为空", status=400)
        with self._lock:
            conn = self._db()
            row = conn.execute(
                "SELECT * FROM orch_questions WHERE id = ?", (question_id,)
            ).fetchone()
            if row is None:
                raise OrchestrationError(
                    "QUESTION_NOT_FOUND", f"未知提问：{question_id}", status=404
                )
            question = _question(row)
            dispatch = self._dispatch_by_id(conn, question["dispatch_id"])
            task = self._task_by_id(conn, question["task_id"])
            if question["status"] == "answered":
                if question["answer"] == clean:
                    message_row = None
                    if question["message_id"]:
                        message_row = conn.execute(
                            "SELECT * FROM orch_messages WHERE run_id = ? AND type = 'status'"
                            " AND reply_to = ? ORDER BY rowid DESC LIMIT 1",
                            (question["run_id"], question["message_id"]),
                        ).fetchone()
                    return {
                        "question": question,
                        "dispatch": dispatch,
                        "task": task,
                        "message": _message(message_row) if message_row is not None else None,
                    }
                raise OrchestrationError(
                    "ANSWER_CONFLICT",
                    f"提问已答复为「{question['answer']}」，不能改判为「{clean}」",
                    status=409,
                )
            if question["status"] != "pending":
                raise OrchestrationError(
                    "QUESTION_EXPIRED", "提问已随派发结算作废，不能再答复", status=409
                )
            if dispatch is None or dispatch["status"] not in ("dispatched", "waiting"):
                raise OrchestrationError(
                    "QUESTION_EXPIRED", "提问所属派发已不在途，不能再答复", status=409
                )
            run = self._run_by_id(conn, question["run_id"])
            responder = (answered_by or "").strip() or str(run["coordinator"])
            now = self._clock()
            with self._tx() as tx:
                cursor = tx.execute(
                    "UPDATE orch_questions SET status = 'answered', answer = ?, answered_by = ?,"
                    " answered_at = ? WHERE id = ? AND status = 'pending'",
                    (clean[:4000], responder[:60], now, question_id),
                )
                if int(cursor.rowcount or 0) == 0:
                    raise OrchestrationError("QUESTION_EXPIRED", "提问已不在待答状态", status=409)
                answer_message_id = self._insert_message(
                    tx,
                    run=run,
                    session_id=question["session_id"],
                    from_addr=responder,
                    to_addr=str(dispatch["participant"]),
                    message_type="status",
                    subject=f"答复：{question['question'][:100]}",
                    body=clean,
                    reply_to=question["message_id"],
                    payload={
                        "question_id": question_id,
                        "dispatch_id": dispatch["id"],
                        "task_id": question["task_id"],
                        "answered_by": responder,
                        "answer": clean,
                    },
                    now=now,
                )
            updated = conn.execute(
                "SELECT * FROM orch_questions WHERE id = ?", (question_id,)
            ).fetchone()
            answered_row = conn.execute(
                "SELECT * FROM orch_messages WHERE id = ?", (answer_message_id,)
            ).fetchone()
            assert updated is not None and answered_row is not None
            return {
                "question": _question(updated),
                "dispatch": self._dispatch_by_id(conn, question["dispatch_id"]),
                "task": self._task_by_id(conn, question["task_id"]),
                "message": _message(answered_row),
            }

    def get_question(self, question_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = (
                self._db()
                .execute("SELECT * FROM orch_questions WHERE id = ?", (question_id,))
                .fetchone()
            )
            return _question(row) if row is not None else None

    def list_questions(self, run_id: str, *, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._db()
            if status:
                rows = conn.execute(
                    "SELECT * FROM orch_questions WHERE run_id = ? AND status = ? ORDER BY rowid",
                    (run_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM orch_questions WHERE run_id = ? ORDER BY rowid", (run_id,)
                ).fetchall()
            return [_question(row) for row in rows]

    def latest_question_for_dispatch(self, dispatch_id: str) -> dict[str, Any] | None:
        """该派发最近一次提问（判断是否仍等待答复/已可唤醒）。"""
        with self._lock:
            row = (
                self._db()
                .execute(
                    "SELECT * FROM orch_questions WHERE dispatch_id = ? ORDER BY rowid DESC LIMIT 1",
                    (dispatch_id,),
                )
                .fetchone()
            )
            return _question(row) if row is not None else None

    def resumable_dispatches(self) -> list[dict[str, Any]]:
        """可唤醒的派发：`waiting` 且最新一条提问已 `answered`（答复已就绪）。"""
        with self._lock:
            rows = (
                self._db()
                .execute(
                    "SELECT d.* FROM orch_dispatches d WHERE d.status = 'waiting'"
                    " AND (SELECT q.status FROM orch_questions q WHERE q.dispatch_id = d.id"
                    " ORDER BY q.rowid DESC LIMIT 1) = 'answered'"
                    " ORDER BY d.rowid"
                )
                .fetchall()
            )
            return [_dispatch(row) for row in rows]

    # —— Message ——

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = (
                self._db()
                .execute("SELECT * FROM orch_messages WHERE id = ?", (message_id,))
                .fetchone()
            )
            return _message(row) if row is not None else None

    def send_message(
        self,
        session_id: str,
        *,
        subject: str,
        body: str = "",
        to_addr: str = "",
        message_type: str = "status",
        from_addr: str = "user",
        reply_to: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """记录一条编排邮件（收件箱事实）：不触发调度、不改变任务状态。

        归属该会话最近一个 Run（没有则新建，使消息落在 `run_view().messages` 里）；
        `to_addr` 留空表示发给整个 Run（`run:<run_id>`），发件人留空取 Run coordinator；
        `reply_to` 必须是同一 Run 内已存在的邮件（线程关联，缺失 404 `MESSAGE_NOT_FOUND`）。
        地址语义与收件箱匹配在 `core.parse_message_address` / `core.message_reaches`。
        """
        clean_subject = subject.strip()
        if not clean_subject:
            raise OrchestrationError("INVALID_MESSAGE", "消息主题不能为空", status=400)
        if message_type not in MESSAGE_TYPES:
            allowed = "、".join(sorted(MESSAGE_TYPES))
            raise OrchestrationError(
                "INVALID_MESSAGE_TYPE",
                f"未知消息类型：{message_type}（可选：{allowed}）",
                status=400,
            )
        clean_reply = (reply_to or "").strip() or None
        with self._lock:
            run = self.latest_run(session_id)
            if run is None:
                run = self.ensure_run(session_id, objective=clean_subject)
            if clean_reply is not None:
                parent = (
                    self._db()
                    .execute("SELECT * FROM orch_messages WHERE id = ?", (clean_reply,))
                    .fetchone()
                )
                if parent is None or str(parent["run_id"]) != str(run["id"]):
                    raise OrchestrationError(
                        "MESSAGE_NOT_FOUND",
                        f"被回复的消息不存在：{clean_reply}",
                        status=404,
                    )
            clean_from = from_addr.strip() or str(run["coordinator"])
            clean_to = to_addr.strip() or f"run:{run['id']}"
            now = self._clock()
            with self._tx() as tx:
                message_id = self._insert_message(
                    tx,
                    run=run,
                    session_id=session_id,
                    from_addr=clean_from,
                    to_addr=clean_to,
                    message_type=message_type,
                    subject=clean_subject,
                    body=body,
                    payload=payload,
                    reply_to=clean_reply,
                    now=now,
                )
            row = (
                self._db()
                .execute("SELECT * FROM orch_messages WHERE id = ?", (message_id,))
                .fetchone()
            )
            assert row is not None
            return _message(row)

    def list_messages(self, run_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = (
                self._db()
                .execute(
                    "SELECT * FROM orch_messages WHERE run_id = ? ORDER BY rowid DESC LIMIT ?",
                    (run_id, max(1, int(limit))),
                )
                .fetchall()
            )
            # 取最近 limit 条后按原时间顺序（rowid 升序）返回。
            return [_message(row) for row in reversed(rows)]

    def _mark_receipt(
        self,
        tx: sqlite3.Connection,
        message_id: str,
        reader: str,
        *,
        now: str,
        ack: bool,
    ) -> None:
        """写入/更新逐读者回执：已读首次时间保留，ack 首次时间保留（幂等）。"""
        tx.execute(
            "INSERT OR IGNORE INTO orch_message_receipts (message_id, reader, read_at, acked_at)"
            " VALUES (?, ?, ?, ?)",
            (message_id, reader, now, now if ack else None),
        )
        tx.execute(
            "UPDATE orch_message_receipts SET read_at = COALESCE(read_at, ?),"
            " acked_at = CASE WHEN ? THEN COALESCE(acked_at, ?) ELSE acked_at END"
            " WHERE message_id = ? AND reader = ?",
            (now, 1 if ack else 0, now, message_id, reader),
        )
        tx.execute("UPDATE orch_messages SET read = 1 WHERE id = ?", (message_id,))

    def mark_message_read(
        self, message_id: str, reader: str, *, ack: bool = False
    ) -> dict[str, Any]:
        """把一条邮件标记为某读者已读（`ack=True` 同时确认）；幂等，未知邮件 404。"""
        clean_reader = (reader or "").strip()
        if not clean_reader:
            raise OrchestrationError("INVALID_READER", "收件人标识不能为空", status=400)
        with self._lock:
            conn = self._db()
            row = conn.execute("SELECT * FROM orch_messages WHERE id = ?", (message_id,)).fetchone()
            if row is None:
                raise OrchestrationError("MESSAGE_NOT_FOUND", f"未知消息：{message_id}", status=404)
            now = self._clock()
            with self._tx() as tx:
                self._mark_receipt(tx, message_id, clean_reader, now=now, ack=ack)
            updated = conn.execute(
                "SELECT * FROM orch_messages WHERE id = ?", (message_id,)
            ).fetchone()
            assert updated is not None
            return _message(updated)

    def inbox(
        self,
        run_id: str,
        reader: str,
        *,
        participant: str | None = None,
        dispatch_id: str | None = None,
        aliases: Sequence[str] = (),
        unread_only: bool = True,
        mark_read: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """读取某读者的收件箱（时间顺序 FIFO）；默认把返回的邮件标为该读者已读。

        读者身份与参与者的对应关系由调用方解析后传入（`participant` / `dispatch_id` /
        `aliases`），本层只按 `core.message_reaches` 过滤并落回执；已读过的邮件
        在 `unread_only=True` 时不再返回。
        """
        clean_reader = (reader or "").strip()
        if not clean_reader:
            raise OrchestrationError("INVALID_READER", "收件人标识不能为空", status=400)
        cap = max(1, min(int(limit), 500))
        with self._lock:
            conn = self._db()
            run = self._run_by_id(conn, run_id)
            coordinator = str(run["coordinator"])
            read_ids = {
                str(row["message_id"])
                for row in conn.execute(
                    "SELECT message_id FROM orch_message_receipts"
                    " WHERE reader = ? AND read_at IS NOT NULL",
                    (clean_reader,),
                ).fetchall()
            }
            rows = conn.execute(
                "SELECT * FROM orch_messages WHERE run_id = ? ORDER BY rowid", (run_id,)
            ).fetchall()
            picked: list[dict[str, Any]] = []
            for row in rows:
                message = _message(row)
                if unread_only and message["id"] in read_ids:
                    continue
                if not message_reaches(
                    message,
                    reader=clean_reader,
                    run_id=run_id,
                    coordinator=coordinator,
                    participant=participant,
                    dispatch_id=dispatch_id,
                    aliases=aliases,
                ):
                    continue
                picked.append(message)
                if len(picked) >= cap:
                    break
            if mark_read and picked:
                now = self._clock()
                with self._tx() as tx:
                    for message in picked:
                        self._mark_receipt(tx, str(message["id"]), clean_reader, now=now, ack=False)
            return picked

    def message_receipts(self, message_id: str) -> list[dict[str, Any]]:
        """一条邮件的全部逐读者回执（按读者排序）。"""
        with self._lock:
            rows = (
                self._db()
                .execute(
                    "SELECT * FROM orch_message_receipts WHERE message_id = ? ORDER BY reader",
                    (message_id,),
                )
                .fetchall()
            )
            return [
                {
                    "message_id": row["message_id"],
                    "reader": row["reader"],
                    "read_at": row["read_at"],
                    "acked_at": row["acked_at"],
                }
                for row in rows
            ]

    # —— 视图 ——

    def run_view(self, session_id: str, *, message_limit: int = 100) -> dict[str, Any]:
        """给界面/接口的完整投影：Run + 任务（含各自 Dispatch 与统计）+ 门禁 + 最近邮件。"""
        run = self.latest_run(session_id)
        if run is None:
            return {
                "run": None,
                "tasks": [],
                "gates": [],
                "questions": [],
                "messages": [],
                "stats": _run_stats([], []),
            }
        tasks = self.list_tasks(run["id"])
        dispatches = self.list_dispatches(run["id"])
        by_task: dict[str, list[dict[str, Any]]] = {}
        for item in dispatches:
            by_task.setdefault(str(item["task_id"]), []).append(item)
        for task in tasks:
            task_dispatches = by_task.get(str(task["id"]), [])
            task["dispatches"] = task_dispatches
            task["stats"] = _dispatch_stats(task_dispatches)
        return {
            "run": run,
            "tasks": tasks,
            "gates": self.list_gates(run["id"]),
            "questions": self.list_questions(run["id"]),
            "messages": self.list_messages(run["id"], limit=message_limit),
            "stats": _run_stats(tasks, dispatches),
        }


__all__ = ["DB_FILE_NAME", "SCHEMA_VERSION", "OrchestrationStore"]
