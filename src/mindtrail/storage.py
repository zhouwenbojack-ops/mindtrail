"""SQLite (WAL) + JSONL event log storage layer for MindTrail."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from mindtrail.models import (
    Artifact,
    ArtifactKind,
    Edge,
    EdgeRelation,
    Event,
    Node,
    NodeStatus,
    NodeType,
    Session,
    SessionStatus,
    Task,
    TaskSnapshot,
    TaskStatus,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def resolve_data_dir(data_dir: Optional[str | Path] = None) -> Path:
    """Resolve storage directory: explicit arg > MINDTRAIL_DIR > ~/.mindtrail."""
    if data_dir is not None:
        return Path(data_dir).expanduser().resolve()
    env_dir = os.environ.get("MINDTRAIL_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".mindtrail").resolve()


SESSION_MARKER_FILENAME = ".mindtrail-session"


def find_local_session_file(cwd: Optional[str | Path] = None) -> Optional[Path]:
    """Walk upward from cwd looking for a .mindtrail-session marker file."""
    start = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    for directory in (start, *start.parents):
        candidate = directory / SESSION_MARKER_FILENAME
        if candidate.is_file():
            return candidate
    return None


def _read_session_marker(path: Path) -> Optional[str]:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            sid = data.get("session_id")
            return str(sid).strip() if sid else None
        except Exception:
            return None
    return raw.splitlines()[0].strip() or None


def resolve_default_session(
    store: "MindTrailStore",
    task_id: Optional[str] = None,
    cwd: Optional[str | Path] = None,
) -> tuple[Optional[str], str]:
    """Infer default session ID: MINDTRAIL_SESSION > .mindtrail-session > unique active session in matching workspace."""

    def _validate(sid: str) -> Optional[str]:
        try:
            sess = store.get_session(sid)
        except MindTrailError:
            return None
        if task_id is not None and sess.task_id != task_id:
            return None
        return sess.id

    # 1. Environment variable
    env_sid = os.environ.get("MINDTRAIL_SESSION", "").strip()
    if env_sid:
        valid = _validate(env_sid)
        if valid:
            return valid, "env:MINDTRAIL_SESSION"

    # 2. Directory-level .mindtrail-session file
    marker = find_local_session_file(cwd=cwd)
    if marker is not None:
        file_sid = _read_session_marker(marker)
        if file_sid:
            valid = _validate(file_sid)
            if valid:
                return valid, f"file:{marker}"

    # 3. Unique active session when cwd is inside the task's workspace
    resolved_cwd = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    if task_id is not None:
        try:
            task = store.get_task(task_id)
        except MindTrailError:
            return None, ""
        active = store.list_sessions(task_id=task_id, status=SessionStatus.active)
        if len(active) == 1:
            if not task.workspace:
                return active[0].id, "active:single"
            try:
                ws = Path(task.workspace).expanduser().resolve()
                if resolved_cwd == ws or ws in resolved_cwd.parents:
                    return active[0].id, f"workspace:{ws}"
            except OSError:
                pass
    else:
        # No task_id given: match active sessions whose task workspace contains cwd
        candidates: list[tuple[int, str, str]] = []
        for task in store.list_tasks(status=TaskStatus.active):
            if not task.workspace:
                continue
            try:
                ws = Path(task.workspace).expanduser().resolve()
            except OSError:
                continue
            if resolved_cwd == ws or ws in resolved_cwd.parents:
                active = store.list_sessions(task_id=task.id, status=SessionStatus.active)
                if len(active) == 1:
                    candidates.append((len(str(ws)), active[0].id, f"workspace:{ws}"))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            _, sid, src = candidates[0]
            return sid, src

    return None, ""


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS detached_conversations (
    external_id TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    workspace TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    tags TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    focus_node_id TEXT,
    parent_session_id TEXT,
    agent_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    handoff_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    parent_id TEXT,
    type TEXT NOT NULL DEFAULT 'explore',
    status TEXT NOT NULL DEFAULT 'todo',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    session_id TEXT,
    tags TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
    FOREIGN KEY (parent_id) REFERENCES nodes(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS edges (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    from_node TEXT NOT NULL,
    to_node TEXT NOT NULL,
    relation TEXT NOT NULL DEFAULT 'relates_to',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
    FOREIGN KEY (from_node) REFERENCES nodes(id) ON DELETE CASCADE,
    FOREIGN KEY (to_node) REFERENCES nodes(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'file',
    uri TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    content_preview TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
    FOREIGN KEY (node_id) REFERENCES nodes(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_nodes_task ON nodes(task_id);
CREATE INDEX IF NOT EXISTS idx_nodes_parent ON nodes(parent_id);
CREATE INDEX IF NOT EXISTS idx_edges_task ON edges(task_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_node ON artifacts(node_id);
CREATE INDEX IF NOT EXISTS idx_sessions_task ON sessions(task_id);
"""


class MindTrailError(Exception):
    """Domain or storage error in MindTrail."""


class MindTrailStore:
    """Thread- and multi-process-safe SQLite (WAL) store with JSONL event log."""

    def __init__(self, data_dir: Optional[str | Path] = None) -> None:
        self.data_dir = resolve_data_dir(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "mindtrail.db"
        self.events_path = self.data_dir / "events.jsonl"
        self._tx = threading.local()
        self._init_db()

    @contextmanager
    def _conn(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        if getattr(self._tx, "conn", None) is not None:
            yield self._tx.conn
            return
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=10000;")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")
        except Exception:
            if write and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        """Group related bridge writes. Publish events only after a successful commit."""
        if getattr(self._tx, "conn", None) is not None:
            yield
            return
        pending = []
        with self._conn(write=True) as conn:
            self._tx.conn, self._tx.pending = conn, pending
            try:
                yield
            finally:
                del self._tx.conn, self._tx.pending
        if pending:
            with self.events_path.open("a", encoding="utf-8") as f:
                f.write("".join(pending))

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.executescript(SCHEMA_SQL)
            # Lightweight forward-compatible migrations for existing databases
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "title" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''")
            if "external_id" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN external_id TEXT NOT NULL DEFAULT ''")

            conn.execute("CREATE INDEX IF NOT EXISTS sessions_external ON sessions(external_id)")

    @staticmethod
    def _external_row(conn: sqlite3.Connection, key: str) -> Optional[sqlite3.Row]:
        rows = conn.execute("SELECT * FROM sessions WHERE external_id = ? LIMIT 2", (key,)).fetchall()
        if len(rows) > 1:
            raise MindTrailError("Ambiguous conversation ID. Resolve duplicate session bindings first.")
        return rows[0] if rows else None

    def session_by_external(self, external_id: str) -> Optional[Session]:
        """Keys should include the client name, e.g. dsh:<id> or codex:<id>."""
        if not external_id.strip():
            return None
        with self._conn() as conn:
            row = self._external_row(conn, external_id.strip())
        return self._row_to_session(row) if row else None

    def _next_id(self, conn: sqlite3.Connection, counter_name: str, prefix: str) -> str:
        row = conn.execute(
            """
            INSERT INTO counters (name, value) VALUES (?, 1)
            ON CONFLICT(name) DO UPDATE SET value = value + 1
            RETURNING value
            """,
            (counter_name,),
        ).fetchone()
        next_val = int(row["value"])
        return f"{prefix}-{next_val:02d}"

    def _next_scoped_id(
        self,
        conn: sqlite3.Connection,
        entity: str,
        task_id: str,
        short_prefix: str,
    ) -> str:
        """Generate a globally unique, task-scoped ID such as T02-s01 or T02-n01."""
        counter_name = f"{entity}:{task_id}"
        row = conn.execute(
            """
            INSERT INTO counters (name, value) VALUES (?, 1)
            ON CONFLICT(name) DO UPDATE SET value = value + 1
            RETURNING value
            """,
            (counter_name,),
        ).fetchone()
        next_val = int(row["value"])
        task_prefix = task_id.replace("-", "")
        return f"{task_prefix}-{short_prefix}{next_val:02d}"

    def _append_event(
        self,
        event: str,
        task_id: str,
        payload: dict[str, Any],
        session_id: Optional[str] = None,
    ) -> None:
        ev = Event(
            ts=utc_now_iso(),
            event=event,
            task_id=task_id,
            session_id=session_id,
            payload=payload,
        )
        line = ev.model_dump_json() + "\n"
        if getattr(self._tx, "pending", None) is not None:
            self._tx.pending.append(line)
            return
        with open(self.events_path, "a", encoding="utf-8") as f:
            f.write(line)

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------
    def create_task(
        self,
        title: str,
        goal: str = "",
        workspace: str = "",
        tags: Optional[list[str]] = None,
    ) -> Task:
        now = utc_now_iso()
        tags = tags or []
        with self._conn(write=True) as conn:
            task_id = self._next_id(conn, "task", "T")
            conn.execute(
                """
                INSERT INTO tasks (id, title, goal, workspace, status, tags, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    title,
                    goal,
                    workspace,
                    TaskStatus.active.value,
                    json.dumps(tags, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        task = Task(
            id=task_id,
            title=title,
            goal=goal,
            workspace=workspace,
            status=TaskStatus.active,
            tags=tags,
            created_at=now,
            updated_at=now,
        )
        self._append_event("task.created", task_id, task.model_dump(mode="json"))
        return task

    def get_task(self, task_id: str) -> Task:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise MindTrailError(f"Task '{task_id}' not found.")
        return self._row_to_task(row)

    def list_tasks(
        self,
        status: Optional[TaskStatus] = None,
        workspace: Optional[str] = None,
    ) -> list[Task]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if workspace is not None:
            clauses.append("workspace = ?")
            params.append(workspace)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY created_at DESC", params
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def delete_task(self, task_id: str) -> None:
        """Delete one task and its graph. Keep the global ID counter and append-only log."""
        with self._conn(write=True) as conn:
            # Preserve explicit unbinding semantics for delayed DSH inheritance.
            conn.execute(
                "INSERT OR IGNORE INTO detached_conversations (external_id) "
                "SELECT external_id FROM sessions WHERE task_id = ? AND external_id != ''",
                (task_id,),
            )
            # Foreign keys cascade to sessions, nodes, edges and artifact references.
            if conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,)).rowcount != 1:
                raise MindTrailError(f"Task '{task_id}' not found.")
            conn.executemany(
                "DELETE FROM counters WHERE name = ?",
                [(f"{kind}:{task_id}",) for kind in ("session", "node", "edge", "artifact")],
            )
        self._append_event("task.deleted", task_id, {})

    def update_task(
        self,
        task_id: str,
        title: Optional[str] = None,
        goal: Optional[str] = None,
        status: Optional[TaskStatus] = None,
        workspace: Optional[str] = None,
        tags: Optional[list[str]] = None,
    ) -> Task:
        task = self.get_task(task_id)
        now = utc_now_iso()
        new_title = title if title is not None else task.title
        new_goal = goal if goal is not None else task.goal
        new_status = status if status is not None else task.status
        new_workspace = workspace if workspace is not None else task.workspace
        new_tags = tags if tags is not None else task.tags
        with self._conn(write=True) as conn:
            conn.execute(
                """
                UPDATE tasks
                SET title = ?, goal = ?, status = ?, workspace = ?, tags = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_goal,
                    new_status.value,
                    new_workspace,
                    json.dumps(new_tags, ensure_ascii=False),
                    now,
                    task_id,
                ),
            )
        updated = self.get_task(task_id)
        self._append_event("task.updated", task_id, updated.model_dump(mode="json"))
        return updated

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def start_session(
        self,
        task_id: str,
        focus_node_id: Optional[str] = None,
        parent_session_id: Optional[str] = None,
        agent_name: str = "",
        title: str = "",
        external_id: str = "",
        handoff_note: str = "",
        *,
        inherited: bool = False,
    ) -> Session:
        self.get_task(task_id)
        if focus_node_id is not None:
            node = self.get_node(focus_node_id)
            if node.task_id != task_id:
                raise MindTrailError(
                    f"Node '{focus_node_id}' belongs to task '{node.task_id}', not '{task_id}'."
                )
        if parent_session_id is not None:
            if self.get_session(parent_session_id).task_id != task_id:
                raise MindTrailError("Parent session belongs to a different task.")
        external_id = external_id.strip()
        now = utc_now_iso()
        with self._conn(write=True) as conn:
            # BEGIN IMMEDIATE serializes competing clients, including simultaneous first binds.
            if external_id:
                existing = self._external_row(conn, external_id)
                if existing:
                    if existing["task_id"] != task_id:
                        raise MindTrailError("Conversation already belongs to another task.")
                    return self._row_to_session(existing)
                detached = conn.execute(
                    "SELECT 1 FROM detached_conversations WHERE external_id = ?", (external_id,)
                ).fetchone()
                if inherited and detached:
                    raise MindTrailError("Conversation was explicitly unlinked.")
                conn.execute("DELETE FROM detached_conversations WHERE external_id = ?", (external_id,))
            session_id = self._next_scoped_id(conn, "session", task_id, "s")
            conn.execute(
                """
                INSERT INTO sessions
                (id, task_id, focus_node_id, parent_session_id, agent_name, title, external_id, status, handoff_note, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    task_id,
                    focus_node_id,
                    parent_session_id,
                    agent_name,
                    title,
                    external_id,
                    SessionStatus.active.value,
                    handoff_note,
                    now,
                    now,
                ),
            )
        session = Session(
            id=session_id,
            task_id=task_id,
            focus_node_id=focus_node_id,
            parent_session_id=parent_session_id,
            agent_name=agent_name,
            title=title,
            external_id=external_id,
            status=SessionStatus.active,
            handoff_note=handoff_note,
            created_at=now,
            updated_at=now,
        )
        self._append_event("session.started", task_id, session.model_dump(mode="json"), session_id=session_id)
        return session

    def get_session(self, session_id: str) -> Session:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise MindTrailError(f"Session '{session_id}' not found.")
        return self._row_to_session(row)

    def list_sessions(
        self,
        task_id: Optional[str] = None,
        status: Optional[SessionStatus] = None,
    ) -> list[Session]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM sessions {where} ORDER BY updated_at DESC", params
            ).fetchall()
        return [self._row_to_session(r) for r in rows]

    def focus_session(self, session_id: str, node_id: str) -> Session:
        session = self.get_session(session_id)
        node = self.get_node(node_id)
        if node.task_id != session.task_id:
            raise MindTrailError(
                f"Node '{node_id}' belongs to task '{node.task_id}', not session task '{session.task_id}'."
            )
        now = utc_now_iso()
        with self._conn(write=True) as conn:
            conn.execute(
                "UPDATE sessions SET focus_node_id = ?, updated_at = ? WHERE id = ?",
                (node_id, now, session_id),
            )
        updated = self.get_session(session_id)
        self._append_event(
            "session.focused",
            session.task_id,
            {"session_id": session_id, "focus_node_id": node_id},
            session_id=session_id,
        )
        return updated

    def update_session(
        self,
        session_id: str,
        title: Optional[str] = None,
        external_id: Optional[str] = None,
        status: Optional[SessionStatus] = None,
        handoff_note: Optional[str] = None,
    ) -> Session:
        now = utc_now_iso()
        with self._conn(write=True) as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                raise MindTrailError(f"Session '{session_id}' not found.")
            session = self._row_to_session(row)
            new_title = title if title is not None else session.title
            new_ext = external_id if external_id is not None else session.external_id
            new_status = status if status is not None else session.status
            new_note = handoff_note if handoff_note is not None else session.handoff_note
            new_ext = new_ext.strip()
            if session.external_id and new_ext != session.external_id:
                conn.execute("INSERT OR IGNORE INTO detached_conversations VALUES (?)", (session.external_id,))
            if new_ext and conn.execute(
                "SELECT 1 FROM sessions WHERE external_id = ? AND id != ?", (new_ext, session_id)
            ).fetchone():
                raise MindTrailError("Conversation already bound to another session.")
            conn.execute(
                """
                UPDATE sessions
                SET title = ?, external_id = ?, status = ?, handoff_note = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_title, new_ext, new_status.value, new_note, now, session_id),
            )
        updated = self.get_session(session_id)
        self._append_event(
            "session.updated",
            session.task_id,
            updated.model_dump(mode="json"),
            session_id=session_id,
        )
        return updated

    def handoff_session(
        self,
        session_id: str,
        summary: str,
        status: SessionStatus = SessionStatus.closed,
    ) -> Session:
        session = self.get_session(session_id)
        now = utc_now_iso()
        with self._conn(write=True) as conn:
            conn.execute(
                "UPDATE sessions SET handoff_note = ?, status = ?, updated_at = ? WHERE id = ?",
                (summary, status.value, now, session_id),
            )
        updated = self.get_session(session_id)
        self._append_event(
            "session.handoff",
            session.task_id,
            updated.model_dump(mode="json"),
            session_id=session_id,
        )
        return updated

    # ------------------------------------------------------------------
    # Nodes
    # ------------------------------------------------------------------
    def _infer_session_id(
        self, task_id: str, parent_id: Optional[str] = None
    ) -> Optional[str]:
        """Infer session_id: MINDTRAIL_SESSION -> .mindtrail-session -> active session -> parent's session."""
        inferred, _ = resolve_default_session(self, task_id=task_id)
        if inferred is not None:
            return inferred
        active_sessions = self.list_sessions(task_id=task_id, status=SessionStatus.active)
        if active_sessions:
            return active_sessions[0].id
        if parent_id is not None:
            parent = self.get_node(parent_id)
            if parent.session_id:
                return parent.session_id
        return None

    def add_node(
        self,
        task_id: str,
        title: str,
        parent_id: Optional[str] = None,
        node_type: NodeType = NodeType.explore,
        status: NodeStatus = NodeStatus.todo,
        summary: str = "",
        session_id: Optional[str] = None,
        tags: Optional[list[str]] = None,
    ) -> Node:
        self.get_task(task_id)
        if parent_id is not None:
            parent = self.get_node(parent_id)
            if parent.task_id != task_id:
                raise MindTrailError(
                    f"Parent node '{parent_id}' belongs to task '{parent.task_id}', not '{task_id}'."
                )
        if session_id is None:
            session_id = self._infer_session_id(task_id, parent_id=parent_id)
        if session_id is not None:
            sess = self.get_session(session_id)
            if sess.task_id != task_id:
                raise MindTrailError(
                    f"Session '{session_id}' belongs to task '{sess.task_id}', not '{task_id}'."
                )
        now = utc_now_iso()
        tags = tags or []
        with self._conn(write=True) as conn:
            node_id = self._next_scoped_id(conn, "node", task_id, "n")
            conn.execute(
                """
                INSERT INTO nodes
                (id, task_id, parent_id, type, status, title, summary, session_id, tags, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    node_id,
                    task_id,
                    parent_id,
                    node_type.value,
                    status.value,
                    title,
                    summary,
                    session_id,
                    json.dumps(tags, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            if session_id is not None:
                conn.execute(
                    "UPDATE sessions SET focus_node_id = ?, updated_at = ? WHERE id = ?",
                    (node_id, now, session_id),
                )
            conn.execute(
                "UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task_id)
            )
        node = Node(
            id=node_id,
            task_id=task_id,
            parent_id=parent_id,
            type=node_type,
            status=status,
            title=title,
            summary=summary,
            session_id=session_id,
            tags=tags,
            created_at=now,
            updated_at=now,
        )
        self._append_event("node.created", task_id, node.model_dump(mode="json"), session_id=session_id)
        return node

    def branch_node(
        self,
        parent_node_id: str,
        title: str,
        node_type: NodeType = NodeType.explore,
        status: NodeStatus = NodeStatus.active,
        summary: str = "",
        session_id: Optional[str] = None,
        tags: Optional[list[str]] = None,
    ) -> Node:
        parent = self.get_node(parent_node_id)
        return self.add_node(
            task_id=parent.task_id,
            title=title,
            parent_id=parent.id,
            node_type=node_type,
            status=status,
            summary=summary,
            session_id=session_id,
            tags=tags,
        )

    def get_node(self, node_id: str) -> Node:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if row is None:
            raise MindTrailError(f"Node '{node_id}' not found.")
        return self._row_to_node(row)

    def list_nodes(
        self,
        task_id: str,
        status: Optional[NodeStatus] = None,
    ) -> list[Node]:
        clauses = ["task_id = ?"]
        params: list[Any] = [task_id]
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        where = " AND ".join(clauses)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM nodes WHERE {where} ORDER BY created_at ASC, id ASC",
                params,
            ).fetchall()
        return [self._row_to_node(r) for r in rows]

    def move_node(self, node_id: str, parent_id: Optional[str], session_id: str) -> None:
        """Re-parent an existing milestone while preserving all other references."""
        with self.transaction():
            node = self.get_node(node_id)
            task_id = self.get_session(session_id).task_id
            if node.task_id != task_id or (parent_id and self.get_node(parent_id).task_id != task_id):
                raise MindTrailError("不能跨任务移动节点")
            parents = {n.id: [n.parent_id] for n in self.list_nodes(task_id)}
            for edge in self.list_edges(task_id):
                if edge.relation == EdgeRelation.depends_on:
                    parents[edge.from_node].append(edge.to_node)
            stack, seen = [parent_id], set()
            while stack:
                cur = stack.pop()
                if cur == node_id:
                    raise MindTrailError("移动会导致循环依赖")
                if cur and cur not in seen:
                    seen.add(cur)
                    stack.extend(parents[cur])
            with self._conn(write=True) as conn:
                conn.execute("UPDATE nodes SET parent_id=?, updated_at=? WHERE id=?",
                             (parent_id, utc_now_iso(), node_id))
            self._append_event("node.moved", task_id, {"id": node_id, "parent_id": parent_id}, session_id)

    def update_node(
        self,
        node_id: str,
        title: Optional[str] = None,
        node_type: Optional[NodeType] = None,
        status: Optional[NodeStatus] = None,
        summary: Optional[str] = None,
        append_summary: Optional[str] = None,
        session_id: Optional[str] = None,
        tags: Optional[list[str]] = None,
    ) -> Node:
        node = self.get_node(node_id)
        now = utc_now_iso()
        if session_id is not None:
            sess = self.get_session(session_id)
            if sess.task_id != node.task_id:
                raise MindTrailError(
                    f"Session '{session_id}' belongs to task '{sess.task_id}', not '{node.task_id}'."
                )
        with self._conn(write=True) as conn:
            # Read inside the same write transaction so concurrent appends are preserved.
            node = self._row_to_node(conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone())
            new_tags = tags if tags is not None else node.tags
            new_title = title if title is not None else node.title
            new_type = node_type if node_type is not None else node.type
            new_status = status if status is not None else node.status
            if summary is not None:
                new_summary = summary
            elif append_summary is not None:
                new_summary = f"{node.summary}\n{append_summary}".strip() if node.summary else append_summary
            else:
                new_summary = node.summary
            new_session = session_id if session_id is not None else node.session_id
            conn.execute(
                """
                UPDATE nodes
                SET title = ?, type = ?, status = ?, summary = ?, session_id = ?, tags = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_type.value,
                    new_status.value,
                    new_summary,
                    new_session,
                    json.dumps(new_tags, ensure_ascii=False),
                    now,
                    node_id,
                ),
            )
            conn.execute(
                "UPDATE tasks SET updated_at = ? WHERE id = ?", (now, node.task_id)
            )
        updated = self.get_node(node_id)
        self._append_event(
            "node.updated",
            node.task_id,
            updated.model_dump(mode="json"),
            session_id=new_session,
        )
        return updated

    # ------------------------------------------------------------------
    # Edges (cross-links)
    # ------------------------------------------------------------------
    def link_nodes(
        self,
        from_node: str,
        to_node: str,
        relation: EdgeRelation = EdgeRelation.relates_to,
        note: str = "",
        session_id: Optional[str] = None,
    ) -> Edge:
        if from_node == to_node:
            raise MindTrailError("Cannot link a node to itself.")
        src = self.get_node(from_node)
        dst = self.get_node(to_node)
        if src.task_id != dst.task_id:
            raise MindTrailError(
                f"Cannot link nodes across different tasks ('{src.task_id}' vs '{dst.task_id}')."
            )
        now = utc_now_iso()
        with self._conn(write=True) as conn:
            edge_id = self._next_scoped_id(conn, "edge", src.task_id, "e")
            conn.execute(
                """
                INSERT INTO edges (id, task_id, from_node, to_node, relation, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (edge_id, src.task_id, from_node, to_node, relation.value, note, now),
            )
        edge = Edge(
            id=edge_id,
            task_id=src.task_id,
            from_node=from_node,
            to_node=to_node,
            relation=relation,
            note=note,
            created_at=now,
        )
        self._append_event(
            "edge.created", src.task_id, edge.model_dump(mode="json"), session_id=session_id
        )
        return edge

    def list_edges(self, task_id: str) -> list[Edge]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM edges WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
        return [self._row_to_edge(r) for r in rows]

    # ------------------------------------------------------------------
    # Artifacts
    # ------------------------------------------------------------------
    def add_artifact(
        self,
        node_id: str,
        uri: str,
        kind: ArtifactKind = ArtifactKind.file,
        description: str = "",
        content_preview: str = "",
        session_id: Optional[str] = None,
    ) -> Artifact:
        node = self.get_node(node_id)
        now = utc_now_iso()
        with self._conn(write=True) as conn:
            art_id = self._next_scoped_id(conn, "artifact", node.task_id, "a")
            conn.execute(
                """
                INSERT INTO artifacts
                (id, task_id, node_id, kind, uri, description, content_preview, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    art_id,
                    node.task_id,
                    node_id,
                    kind.value,
                    uri,
                    description,
                    content_preview,
                    now,
                ),
            )
        artifact = Artifact(
            id=art_id,
            task_id=node.task_id,
            node_id=node_id,
            kind=kind,
            uri=uri,
            description=description,
            content_preview=content_preview,
            created_at=now,
        )
        self._append_event(
            "artifact.added",
            node.task_id,
            artifact.model_dump(mode="json"),
            session_id=session_id or node.session_id,
        )
        return artifact

    def revise_artifact(self, artifact_id: str, node_id: str, session_id: str,
                        kind: ArtifactKind, uri: str, description: str) -> Artifact:
        """Revise a reference in place. Never mutate the file it refers to."""
        with self.transaction():
            old = self.get_artifact(artifact_id)
            if old.node_id != node_id or old.task_id != self.get_session(session_id).task_id:
                raise MindTrailError("产物不属于指定节点")
            with self._conn(write=True) as conn:
                conn.execute(
                    "UPDATE artifacts SET kind=?, uri=?, description=?, content_preview='' WHERE id=?",
                    (kind.value, uri, description, artifact_id),
                )
            updated = self.get_artifact(artifact_id)
            self._append_event("artifact.updated", old.task_id, updated.model_dump(mode="json"), session_id)
            return updated

    def get_artifact(self, artifact_id: str) -> Artifact:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE id = ?", (artifact_id,)
            ).fetchone()
        if row is None:
            raise MindTrailError(f"Artifact '{artifact_id}' not found.")
        return self._row_to_artifact(row)

    def list_artifacts(
        self,
        node_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> list[Artifact]:
        clauses: list[str] = []
        params: list[Any] = []
        if node_id is not None:
            clauses.append("node_id = ?")
            params.append(node_id)
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM artifacts {where} ORDER BY created_at ASC", params
            ).fetchall()
        return [self._row_to_artifact(r) for r in rows]

    # ------------------------------------------------------------------
    # Events & Snapshots
    # ------------------------------------------------------------------
    def list_events(self, task_id: Optional[str] = None) -> list[Event]:
        if not self.events_path.exists():
            return []
        events: list[Event] = []
        with open(self.events_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = Event.model_validate_json(line)
                except Exception:
                    continue
                if task_id is None or ev.task_id == task_id:
                    events.append(ev)
        return events

    def get_task_snapshot(self, task_id: str, *, include_events: bool = True) -> TaskSnapshot:
        task = self.get_task(task_id)
        return TaskSnapshot(
            task=task,
            nodes=self.list_nodes(task_id),
            edges=self.list_edges(task_id),
            artifacts=self.list_artifacts(task_id=task_id),
            sessions=self.list_sessions(task_id=task_id),
            events=self.list_events(task_id=task_id) if include_events else [],
        )

    def get_all_snapshots(self) -> list[TaskSnapshot]:
        # Keep the list and its graphs consistent if another client deletes a task mid-poll.
        def collect():
            return [self.get_task_snapshot(t.id) for t in self.list_tasks()]

        if getattr(self._tx, "conn", None) is not None:
            return collect()
        with self._conn() as conn:
            conn.execute("BEGIN")
            self._tx.conn = conn
            try:
                return collect()
            finally:
                del self._tx.conn

    # ------------------------------------------------------------------
    # Row mappers
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> Task:
        return Task(
            id=row["id"],
            title=row["title"],
            goal=row["goal"],
            workspace=row["workspace"],
            status=TaskStatus(row["status"]),
            tags=json.loads(row["tags"] or "[]"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_node(row: sqlite3.Row) -> Node:
        return Node(
            id=row["id"],
            task_id=row["task_id"],
            parent_id=row["parent_id"],
            type=NodeType(row["type"]),
            status=NodeStatus(row["status"]),
            title=row["title"],
            summary=row["summary"],
            session_id=row["session_id"],
            tags=json.loads(row["tags"] or "[]"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_edge(row: sqlite3.Row) -> Edge:
        return Edge(
            id=row["id"],
            task_id=row["task_id"],
            from_node=row["from_node"],
            to_node=row["to_node"],
            relation=EdgeRelation(row["relation"]),
            note=row["note"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_artifact(row: sqlite3.Row) -> Artifact:
        return Artifact(
            id=row["id"],
            task_id=row["task_id"],
            node_id=row["node_id"],
            kind=ArtifactKind(row["kind"]),
            uri=row["uri"],
            description=row["description"],
            content_preview=row["content_preview"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> Session:
        keys = row.keys()
        return Session(
            id=row["id"],
            task_id=row["task_id"],
            focus_node_id=row["focus_node_id"],
            parent_session_id=row["parent_session_id"],
            agent_name=row["agent_name"],
            title=row["title"] if "title" in keys else "",
            external_id=row["external_id"] if "external_id" in keys else "",
            status=SessionStatus(row["status"]),
            handoff_note=row["handoff_note"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
