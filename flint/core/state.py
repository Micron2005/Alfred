"""Structured state. Desktop only. Flint is the sole writer.

This is the *exact* half of memory. The fuzzy half — embedded conversation
chunks for "what did we say about torque?" — belongs in a separate store and
must never be consulted for authoritative facts, because retrieval returns
plausible text and plausible is not the same as true.

`decisions.superseded_by` is what makes Flint feel like he remembers you.
"You chose NEMA 17 over NEMA 23 in March on weight grounds, and that
constraint has not changed" is a row lookup, not a similarity search that
might surface the conversation where you were still undecided.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from flint.core.preview import preview

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, goal TEXT,
    status TEXT DEFAULT 'active', created_at REAL, updated_at REAL,
    root TEXT, machine TEXT);

CREATE TABLE IF NOT EXISTS project_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT DEFAULT 'open',
    task_ids TEXT,
    created_at REAL,
    closed_at REAL);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
    decision TEXT NOT NULL, rationale TEXT, made_at REAL,
    superseded_by INTEGER REFERENCES decisions(id));

CREATE TABLE IF NOT EXISTS open_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
    question TEXT NOT NULL, blocking INTEGER DEFAULT 0,
    asked_at REAL, answered_at REAL, answer TEXT);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, project_id TEXT, capability TEXT, prompt TEXT,
    status TEXT DEFAULT 'queued', assigned_to TEXT,
    lease_expires_at REAL, attempt INTEGER DEFAULT 0,
    summary TEXT, error TEXT, created_at REAL, finished_at REAL);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, task_id TEXT,
    uri TEXT NOT NULL, kind TEXT, created_at REAL);

CREATE TABLE IF NOT EXISTS notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, kind TEXT,
    body TEXT, created_at REAL, delivered_at REAL);

CREATE TABLE IF NOT EXISTS pending_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT,
    description TEXT NOT NULL, task_json TEXT NOT NULL,
    status TEXT DEFAULT 'pending',   -- pending | approved | declined | executed | failed
    created_at REAL, decided_at REAL, result TEXT);

CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL DEFAULT 'owner',   -- who/what the fact is about
    key TEXT NOT NULL,                        -- e.g. 'preferred_name', 'units'
    value TEXT NOT NULL,
    source TEXT,                              -- how he learned it (verbatim ask)
    confidence TEXT DEFAULT 'stated',         -- stated | inferred
    learned_at REAL, updated_at REAL,
    superseded_by INTEGER REFERENCES facts(id),
    UNIQUE(subject, key, superseded_by));

CREATE TABLE IF NOT EXISTS conversation (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT, role TEXT NOT NULL, body TEXT NOT NULL, at REAL, via TEXT);

CREATE TABLE IF NOT EXISTS nodes (
    node_id TEXT PRIMARY KEY, name TEXT, hostname TEXT, profile TEXT,
    capabilities TEXT, note TEXT, enrolled_at REAL, last_seen REAL);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL);

CREATE TABLE IF NOT EXISTS faces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL DEFAULT 'owner',
    embedding BLOB NOT NULL,
    created_at REAL);

CREATE TABLE IF NOT EXISTS experiences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT DEFAULT '',
    take TEXT DEFAULT '',
    owner_reaction TEXT DEFAULT '',
    lessons TEXT DEFAULT '[]',
    source TEXT DEFAULT '',
    project_id TEXT,
    created_at REAL,
    updated_at REAL);

CREATE TABLE IF NOT EXISTS procedures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT,
    problem TEXT NOT NULL,
    fix TEXT NOT NULL,
    verified_by TEXT DEFAULT '',
    created_at REAL);

CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    detail TEXT DEFAULT '',
    due_at REAL,
    mentioned_at REAL,
    asked_at REAL);

CREATE TABLE IF NOT EXISTS cat_handoffs (
    id TEXT PRIMARY KEY, project_id TEXT, question TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL,
    reply TEXT, sources TEXT NOT NULL DEFAULT '[]',
    created_at REAL, answered_at REAL, decision_id INTEGER);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_notices_undelivered ON notices(delivered_at);
"""

_EXPERIENCE_FIELDS = frozenset({
    "kind", "title", "summary", "take", "owner_reaction", "lessons",
    "source", "project_id",
})
_MEMORY_STOPWORDS = frozenset({
    "about", "after", "again", "been", "before", "being", "could", "from",
    "have", "into", "just", "that", "them", "there", "these", "they",
    "this", "those", "through", "together", "what", "when", "where",
    "which", "while", "with", "would", "your",
})


def _search_terms(query: str) -> list[str]:
    return [
        word for word in dict.fromkeys(re.findall(r"[a-z0-9]{4,}", query.lower()))
        if word not in _MEMORY_STOPWORDS
    ]


def _decode_experience(row: sqlite3.Row | dict) -> dict:
    item = dict(row)
    try:
        lessons = json.loads(item.get("lessons") or "[]")
    except (TypeError, json.JSONDecodeError):
        lessons = []
    item["lessons"] = lessons if isinstance(lessons, list) else []
    return item


def _decode_cat_handoff(row: sqlite3.Row | dict) -> dict:
    item = dict(row)
    for key in ("context", "sources"):
        try:
            value = json.loads(item.get(key) or "[]")
        except (TypeError, json.JSONDecodeError):
            value = []
        item[key] = value if isinstance(value, list) else []
    return item


class State:
    def __init__(self, path: str) -> None:
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        project_columns = {
            row["name"] for row in self.db.execute("PRAGMA table_info(projects)")
        }
        if "root" not in project_columns:
            self.db.execute("ALTER TABLE projects ADD COLUMN root TEXT")
        if "machine" not in project_columns:
            self.db.execute("ALTER TABLE projects ADD COLUMN machine TEXT")
        conversation_columns = {
            row["name"] for row in self.db.execute("PRAGMA table_info(conversation)")
        }
        if "via" not in conversation_columns:
            self.db.execute("ALTER TABLE conversation ADD COLUMN via TEXT")
        # His name before December 2026: his own past replies keep counting as his.
        self.db.execute("UPDATE conversation SET role='Flint' WHERE role='Alfred'")
        self.db.commit()

    def _write(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        cur = self.db.execute(sql, params)
        self.db.commit()
        return cur

    # ---- projects --------------------------------------------------------

    def create_project(self, name: str, goal: str = "",
                       root: str | None = None,
                       machine: str | None = None) -> str:
        pid = f"proj_{uuid.uuid4().hex[:8]}"
        now = time.time()
        self._write(
            "INSERT INTO projects "
            "(id,name,goal,created_at,updated_at,root,machine) "
            "VALUES (?,?,?,?,?,?,?)",
            (pid, name, goal, now, now, root, machine),
        )
        return pid

    def set_project_root(self, pid: str, root: str | None) -> None:
        self._write("UPDATE projects SET root=? WHERE id=?", (root, pid))

    def set_project_machine(self, pid: str, machine: str | None) -> None:
        self._write("UPDATE projects SET machine=? WHERE id=?", (machine, pid))

    def project(self, project_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return dict(row) if row else None

    def find_project(self, name_or_id: str) -> dict | None:
        exact_id = self.db.execute(
            "SELECT * FROM projects WHERE id=?", (name_or_id,)).fetchone()
        if exact_id:
            return dict(exact_id)

        active = self.active_projects()
        query = name_or_id.casefold()
        exact_names = [p for p in active if p["name"].casefold() == query]
        if len(exact_names) == 1:
            return exact_names[0]
        if len(exact_names) > 1:
            return None

        matches = [
            p for p in active
            if query in p["name"].casefold()
        ]
        return matches[0] if len(matches) == 1 else None

    def active_projects(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM projects WHERE status='active' ORDER BY updated_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def touch(self, project_id: str) -> None:
        self._write("UPDATE projects SET updated_at=? WHERE id=?", (time.time(), project_id))

    def log_step(self, pid: str, kind: str, body: str,
                 task_ids: list[str] | None = None) -> int:
        if kind not in {"next", "done", "problem", "note"}:
            raise ValueError(f"unsupported project log kind: {kind}")
        cur = self._write(
            "INSERT INTO project_log "
            "(project_id,kind,body,task_ids,created_at) VALUES (?,?,?,?,?)",
            (pid, kind, body, json.dumps(task_ids or []), time.time()),
        )
        self.touch(pid)
        return int(cur.lastrowid)

    def close_step(self, step_id: int, closed_by_kind: str | None = None) -> None:
        self._write(
            "UPDATE project_log SET status='closed',closed_at=? WHERE id=?",
            (time.time(), step_id),
        )

    def steps(self, pid: str, kind: str, open_only: bool = True,
              limit: int = 20) -> list[dict]:
        where = "project_id=? AND kind=?"
        params: list[Any] = [pid, kind]
        if open_only:
            where += " AND status='open'"
        order = "DESC" if kind == "done" else "ASC"
        params.append(limit)
        rows = self.db.execute(
            f"SELECT * FROM project_log WHERE {where} "
            f"ORDER BY created_at {order}, id {order} LIMIT ?",
            tuple(params),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["task_ids"] = json.loads(item["task_ids"] or "[]")
            result.append(item)
        return result

    def project_steps(self, pid: str, limit: int = 10) -> list[dict]:
        rows = self.db.execute(
            "SELECT id,kind,body,status,created_at FROM project_log "
            "WHERE project_id=? ORDER BY created_at DESC LIMIT ?",
            (pid, limit),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["body"] = item["body"][:500]
            result.append(item)
        return result

    def project_files(self, pid: str, limit: int = 20) -> list[str]:
        project = self.project(pid)
        if not project or not project.get("root"):
            return []
        root = Path(project["root"]).expanduser()
        if not root.is_dir():
            return []

        ignored = {".git", "node_modules", "__pycache__", ".venv", "venv"}
        files: list[tuple[float, str]] = []
        pending = [root]
        scanned = 0
        while pending and scanned < 2000:
            directory = pending.pop()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if scanned >= 2000:
                            break
                        scanned += 1
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if (entry.name not in ignored
                                        and not entry.name.startswith(".")):
                                    pending.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                mtime = entry.stat(follow_symlinks=False).st_mtime
                                relative = Path(entry.path).relative_to(root).as_posix()
                                files.append((mtime, relative))
                        except OSError:
                            continue
            except OSError:
                continue
        files.sort(key=lambda item: (-item[0], item[1]))
        return [path for _, path in files[:limit]]

    # ---- decisions and questions ----------------------------------------

    def record_decision(self, project_id: str, decision: str, rationale: str,
                        supersedes: int | None = None) -> int:
        cur = self._write(
            "INSERT INTO decisions (project_id,decision,rationale,made_at) VALUES (?,?,?,?)",
            (project_id, decision, rationale, time.time()),
        )
        new_id = int(cur.lastrowid)
        if supersedes:
            self._write("UPDATE decisions SET superseded_by=? WHERE id=?", (new_id, supersedes))
        return new_id

    def standing_decisions(self, project_id: str) -> list[dict]:
        """Only decisions still in force. Superseded ones stay for history."""
        rows = self.db.execute(
            "SELECT * FROM decisions WHERE project_id=? AND superseded_by IS NULL "
            "ORDER BY made_at", (project_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def ask(self, project_id: str, question: str, blocking: bool = False) -> int:
        cur = self._write(
            "INSERT INTO open_questions (project_id,question,blocking,asked_at) VALUES (?,?,?,?)",
            (project_id, question, int(blocking), time.time()),
        )
        return int(cur.lastrowid)

    def open_questions(self, project_id: str | None = None) -> list[dict]:
        sql = "SELECT * FROM open_questions WHERE answered_at IS NULL"
        params: tuple = ()
        if project_id:
            sql += " AND project_id=?"
            params = (project_id,)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY blocking DESC, asked_at", params)]

    # ---- C.A.T. handoffs -------------------------------------------------

    def create_cat_handoff(self, handoff_id: str, project_id: str | None,
                           question: str, context: list[dict]) -> dict:
        created_at = time.time()
        self._write(
            "INSERT INTO cat_handoffs "
            "(id,project_id,question,context,status,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (handoff_id, project_id, question, json.dumps(context),
             "pending", created_at),
        )
        return self.cat_handoff(handoff_id)

    def cat_handoff(self, handoff_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM cat_handoffs WHERE id=?", (handoff_id,),
        ).fetchone()
        return _decode_cat_handoff(row) if row else None

    def cat_handoffs(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM cat_handoffs ORDER BY created_at DESC",
        ).fetchall()
        return [_decode_cat_handoff(row) for row in rows]

    def update_cat_handoff(self, handoff_id: str, **fields) -> bool:
        columns = {
            "question", "context", "status", "reply", "sources",
            "answered_at", "decision_id",
        }
        if not fields or fields.keys() - columns:
            raise ValueError("unsupported C.A.T. handoff fields")
        values = {
            key: json.dumps(value) if key in {"context", "sources"} else value
            for key, value in fields.items()
        }
        assignments = ", ".join(f"{key}=?" for key in values)
        cur = self._write(
            f"UPDATE cat_handoffs SET {assignments} WHERE id=?",
            (*values.values(), handoff_id),
        )
        return cur.rowcount > 0

    def answer(self, question_id: int, answer: str) -> None:
        self._write(
            "UPDATE open_questions SET answered_at=?, answer=? WHERE id=?",
            (time.time(), answer, question_id),
        )

    # ---- task ledger -----------------------------------------------------

    def enqueue(self, task: Any) -> None:
        self._write(
            "INSERT OR REPLACE INTO tasks (id,project_id,capability,prompt,status,"
            "attempt,created_at) VALUES (?,?,?,?,'queued',?,?)",
            (task.id, task.project_id, task.capability, task.prompt, task.attempt, time.time()),
        )

    def lease(self, task_id: str, worker_id: str, seconds: float) -> None:
        self._write(
            "UPDATE tasks SET status='running', assigned_to=?, lease_expires_at=? WHERE id=?",
            (worker_id, time.time() + seconds, task_id),
        )

    def finish(self, task_id: str, status: str, summary: str = "", error: str = "") -> None:
        self._write(
            "UPDATE tasks SET status=?, summary=?, error=?, finished_at=? WHERE id=?",
            (status, summary, error, time.time(), task_id),
        )

    def latest_code_uri(self, project_id: str | None) -> str | None:
        """The file his newest successful code.write in this project made."""
        row = self.db.execute(
            "SELECT a.uri FROM artifacts a JOIN tasks t ON t.id = a.task_id "
            "WHERE t.capability='code.write' AND t.status='ok' "
            "AND t.project_id IS ? AND a.uri LIKE 'file:%' "
            "ORDER BY a.id DESC LIMIT 1", (project_id,)).fetchone()
        return row["uri"] if row else None

    def recent_tasks(self, project_id: str | None = None,
                     limit: int = 20) -> list[dict]:
        columns = (
            "id,project_id,capability,status,summary,error,created_at,finished_at"
        )
        if project_id is None:
            rows = self.db.execute(
                f"SELECT {columns} FROM tasks ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = self.db.execute(
                f"SELECT {columns} FROM tasks WHERE project_id=? "
                "ORDER BY created_at DESC LIMIT ?",
                (project_id, limit),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for field in ("summary", "error"):
                if item[field] is not None:
                    item[field] = item[field][:300]
            result.append(item)
        return result

    def expired_leases(self) -> list[dict]:
        """Tasks whose worker went quiet. A closed laptop lid looks exactly
        like a crash from here, and both want the same response: requeue."""
        rows = self.db.execute(
            "SELECT * FROM tasks WHERE status='running' AND lease_expires_at < ?",
            (time.time(),),
        ).fetchall()
        return [dict(r) for r in rows]

    def add_artifact(self, project_id: str, task_id: str, uri: str, kind: str = "") -> None:
        self._write(
            "INSERT INTO artifacts (project_id,task_id,uri,kind,created_at) VALUES (?,?,?,?,?)",
            (project_id, task_id, uri, kind, time.time()),
        )

    # ---- facts: the exact half of knowing the owner ---------------------

    def learn(self, key: str, value: str, source: str = "",
              subject: str = "owner", confidence: str = "stated") -> int:
        """Record a durable fact. Re-learning a key supersedes the old value
        rather than overwriting it — so "you told me metric in March, then
        imperial in June" is a history, not a lie. The current value is the
        one row per (subject,key) with superseded_by IS NULL."""
        now = time.time()
        with self._lock, self.db:
            prior = self.db.execute(
                "SELECT id FROM facts WHERE subject=? AND key=? "
                "AND superseded_by IS NULL",
                (subject, key)).fetchone()
            cur = self.db.execute(
                "INSERT INTO facts "
                "(subject,key,value,source,confidence,learned_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (subject, key, value, source, confidence, now, now))
            new_id = int(cur.lastrowid)
            if prior:
                self.db.execute(
                    "UPDATE facts SET superseded_by=? WHERE id=?",
                    (new_id, prior["id"]))
            return new_id

    def forget(self, key: str, subject: str = "owner") -> bool:
        """Owner asked him to forget something. Supersede with a tombstone so
        it stops surfacing but the history is not silently rewritten."""
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT id FROM facts WHERE subject=? AND key=? "
                "AND superseded_by IS NULL",
                (subject, key)).fetchone()
            if not row:
                return False
            now = time.time()
            cur = self.db.execute(
                "INSERT INTO facts "
                "(subject,key,value,source,confidence,learned_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (subject, key, "(forgotten at owner's request)", "forget",
                 "stated", now, now))
            self.db.execute(
                "UPDATE facts SET superseded_by=? WHERE id=?",
                (int(cur.lastrowid), row["id"]))
            self.db.execute(
                "UPDATE facts SET superseded_by=-1 WHERE id=?",
                (int(cur.lastrowid),))
            return True

    def known_facts(self, subject: str = "owner") -> list[dict]:
        """Current facts only — superseded and tombstoned rows excluded."""
        return [dict(r) for r in self.db.execute(
            "SELECT key, value, confidence FROM facts "
            "WHERE subject=? AND superseded_by IS NULL AND value NOT LIKE '(forgotten%' "
            "ORDER BY key", (subject,))]

    def recall_fact(self, key: str, subject: str = "owner") -> str | None:
        row = self.db.execute(
            "SELECT value FROM facts WHERE subject=? AND key=? AND superseded_by IS NULL "
            "AND value NOT LIKE '(forgotten%'", (subject, key)).fetchone()
        return row["value"] if row else None

    def facts_detail(self, subject: str = "owner") -> list[dict]:
        return [dict(row) for row in self.db.execute(
            "SELECT id,key,value,confidence,source,learned_at FROM facts "
            "WHERE subject=? AND superseded_by IS NULL "
            "AND value NOT LIKE '(forgotten%' ORDER BY key",
            (subject,),
        )]

    def confirm_fact(self, key: str, subject: str = "owner") -> int | None:
        value = self.recall_fact(key, subject=subject)
        if value is None:
            return None
        return self.learn(
            key, value, source="confirmed", subject=subject,
            confidence="stated",
        )

    def add_followup(self, topic: str, detail: str = "",
                     due_at: float | None = None) -> int:
        topic = " ".join(str(topic or "").split())
        if not topic:
            raise ValueError("follow-up topic is required")
        now = time.time()
        with self._lock, self.db:
            existing = self.db.execute(
                "SELECT id, topic FROM followups WHERE asked_at IS NULL"
            ).fetchall()
            prior = next(
                (row for row in existing
                 if row["topic"].casefold() == topic.casefold()),
                None,
            )
            if prior:
                self.db.execute(
                    "UPDATE followups SET detail=?,due_at=?,mentioned_at=? "
                    "WHERE id=?",
                    (detail, due_at, now, prior["id"]),
                )
                return int(prior["id"])
            cur = self.db.execute(
                "INSERT INTO followups (topic,detail,due_at,mentioned_at) "
                "VALUES (?,?,?,?)",
                (topic, detail, due_at, now),
            )
            return int(cur.lastrowid)

    def open_followups(self, now: float, limit: int = 2) -> list[dict]:
        limit = max(0, int(limit))
        if not limit:
            return []
        rows = self.db.execute(
            "SELECT * FROM followups WHERE asked_at IS NULL "
            "AND mentioned_at >= ? "
            "AND ((due_at IS NOT NULL AND due_at <= ?) "
            "OR (due_at IS NULL AND mentioned_at <= ?)) "
            "ORDER BY COALESCE(due_at,mentioned_at),id LIMIT ?",
            (now - 14 * 24 * 60 * 60, now + 12 * 60 * 60,
             now - 6 * 60 * 60, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_followup_asked(self, followup_id: int, now: float) -> bool:
        cur = self._write(
            "UPDATE followups SET asked_at=? WHERE id=? AND asked_at IS NULL",
            (now, followup_id),
        )
        return cur.rowcount > 0

    def followups(self, limit: int = 50) -> list[dict]:
        limit = max(0, int(limit))
        if not limit:
            return []
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM followups ORDER BY mentioned_at DESC,id DESC LIMIT ?",
            (limit,),
        )]

    def delete_followup(self, followup_id: int) -> bool:
        cur = self._write("DELETE FROM followups WHERE id=?", (followup_id,))
        return cur.rowcount > 0

    # ---- shared experiences and tested procedures -----------------------

    def add_experience(
        self, kind: str, title: str, *, summary: str = "", take: str = "",
        owner_reaction: str = "", lessons=(), source: str = "",
        project_id: str | None = None,
    ) -> int:
        now = time.time()
        lessons = [
            str(x).strip() for x in lessons
            if isinstance(x, (str, int, float)) and str(x).strip()
        ][:5]
        cur = self._write(
            "INSERT INTO experiences "
            "(kind,title,summary,take,owner_reaction,lessons,source,project_id,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (kind, title, summary, take, owner_reaction,
             json.dumps(lessons, ensure_ascii=False), source, project_id,
             now, now),
        )
        return int(cur.lastrowid)

    def update_experience(self, experience_id: int, **fields) -> bool:
        append = fields.pop("append", False)
        unknown = set(fields) - _EXPERIENCE_FIELDS
        if unknown:
            raise ValueError(f"unsupported experience fields: {', '.join(sorted(unknown))}")
        if not fields:
            return False
        current = self.experience(experience_id)
        if current is None:
            return False

        if "lessons" in fields:
            lessons = fields["lessons"]
            if not isinstance(lessons, (list, tuple)):
                raise ValueError("lessons must be a list")
            lessons = [
                str(x).strip() for x in lessons
                if isinstance(x, (str, int, float)) and str(x).strip()
            ][:5]
            if append:
                combined = list(current["lessons"])
                seen = {str(item).casefold() for item in combined}
                for lesson in lessons:
                    value = str(lesson)
                    if value.casefold() not in seen:
                        combined.append(value)
                        seen.add(value.casefold())
                lessons = combined[:5]
            fields["lessons"] = json.dumps(lessons, ensure_ascii=False)

        if append and "owner_reaction" in fields:
            reaction = str(fields["owner_reaction"] or "").strip()
            prior = current["owner_reaction"]
            fields["owner_reaction"] = (
                f"{prior} / {reaction}" if prior and reaction
                else reaction or prior
            )

        assignments = [f"{name}=?" for name in fields]
        params = list(fields.values())
        assignments.append("updated_at=?")
        params.extend((time.time(), experience_id))
        cur = self._write(
            f"UPDATE experiences SET {', '.join(assignments)} WHERE id=?",
            tuple(params),
        )
        return cur.rowcount > 0

    def experience(self, experience_id: int) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM experiences WHERE id=?", (experience_id,)
        ).fetchone()
        return _decode_experience(row) if row else None

    def experiences(self, kind: str | None = None,
                    limit: int = 20) -> list[dict]:
        limit = max(0, int(limit))
        if not limit:
            return []
        if kind is None:
            rows = self.db.execute(
                "SELECT * FROM experiences ORDER BY created_at DESC,id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM experiences WHERE kind=? "
                "ORDER BY created_at DESC,id DESC LIMIT ?",
                (kind, limit),
            ).fetchall()
        return [_decode_experience(row) for row in rows]

    def find_experiences(self, query: str, limit: int = 3) -> list[dict]:
        terms = _search_terms(query)
        limit = max(0, int(limit))
        if not terms or not limit:
            return []
        clauses = " OR ".join(
            "(lower(title) LIKE ? OR lower(summary) LIKE ? OR lower(lessons) LIKE ?)"
            for _ in terms
        )
        params = tuple(f"%{term}%" for term in terms for _ in range(3))
        rows = self.db.execute(
            f"SELECT * FROM experiences WHERE {clauses}", params
        ).fetchall()
        ranked = []
        for row in rows:
            item = _decode_experience(row)
            fields = (
                str(item.get("title") or "").lower(),
                str(item.get("summary") or "").lower(),
                " ".join(str(lesson) for lesson in item["lessons"]).lower(),
            )
            score = sum(
                1 for term in terms
                if any(term in value for value in fields)
            )
            if score:
                ranked.append((score, item))
        ranked.sort(key=lambda pair: (
            -pair[0], -(pair[1].get("created_at") or 0), -pair[1]["id"]))
        return [item for _, item in ranked[:limit]]

    def delete_experience(self, experience_id: int) -> bool:
        cur = self._write("DELETE FROM experiences WHERE id=?", (experience_id,))
        return cur.rowcount > 0

    def add_procedure(
        self, project_id: str | None, problem: str, fix: str,
        verified_by: str = "",
    ) -> int:
        row = self.db.execute(
            "SELECT id FROM procedures WHERE project_id IS ? AND problem=? AND fix=?",
            (project_id, problem, fix),
        ).fetchone()
        if row:
            return int(row["id"])
        cur = self._write(
            "INSERT INTO procedures "
            "(project_id,problem,fix,verified_by,created_at) VALUES (?,?,?,?,?)",
            (project_id, problem, fix, verified_by, time.time()),
        )
        return int(cur.lastrowid)

    def procedures(
        self, project_id: str | None = None, query: str | None = None,
        limit: int = 5,
    ) -> list[dict]:
        limit = max(0, int(limit))
        if not limit:
            return []
        sql = "SELECT * FROM procedures"
        params: list = []
        if project_id is not None:
            sql += " WHERE project_id=?"
            params.append(project_id)
        rows = self.db.execute(
            sql + " ORDER BY created_at DESC,id DESC", tuple(params)
        ).fetchall()
        if not query:
            return [dict(row) for row in rows[:limit]]
        terms = _search_terms(query)
        if not terms:
            return []
        ranked = []
        for row in rows:
            item = dict(row)
            fields = tuple(
                str(item.get(name) or "").lower()
                for name in ("problem", "fix")
            )
            score = sum(
                1 for term in terms
                if any(term in value for value in fields)
            )
            if score:
                ranked.append((score, item))
        ranked.sort(key=lambda pair: (
            -pair[0], -(pair[1].get("created_at") or 0), -pair[1]["id"]))
        return [item for _, item in ranked[:limit]]

    def delete_procedure(self, procedure_id: int) -> bool:
        cur = self._write("DELETE FROM procedures WHERE id=?", (procedure_id,))
        return cur.rowcount > 0

    # ---- persisted conversation -----------------------------------------

    def log_turn(self, role: str, body: str, project_id: str | None = None,
                 at: float | None = None, via: str | None = None) -> None:
        self._write(
            "INSERT INTO conversation (project_id,role,body,at,via) VALUES (?,?,?,?,?)",
            (project_id, role, body[:4000], at or time.time(), via),
        )

    def recent_turns(self, project_id: str | None, limit: int = 6) -> list[tuple[str, str]]:
        rows = self.db.execute(
            "SELECT role, body FROM conversation WHERE project_id IS ? "
            "AND (via IS NULL OR via != 'guest') "
            "ORDER BY id DESC LIMIT ?", (project_id, limit)).fetchall()
        return [(r["role"], r["body"]) for r in reversed(rows)]

    def recent_turns_at(self, project_id: str | None,
                        limit: int = 40, *,
                        include_guests: bool = True) -> list[tuple[str, str, float, str | None]]:
        guest_filter = (
            "" if include_guests
            else "AND (via IS NULL OR via != 'guest') "
        )
        rows = self.db.execute(
            "SELECT role, body, at, via FROM conversation WHERE project_id IS ? "
            f"{guest_filter}ORDER BY id DESC LIMIT ?", (project_id, limit)).fetchall()
        return [(r["role"], r["body"], r["at"], r["via"]) for r in reversed(rows)]

    def count_turns(self, role: str) -> int:
        row = self.db.execute(
            "SELECT COUNT(*) AS count FROM conversation WHERE role=? "
            "AND (via IS NULL OR via != 'guest')", (role,)
        ).fetchone()
        return int(row["count"])

    def recent_user_messages(self, limit: int = 20) -> list[str]:
        limit = max(0, int(limit))
        if not limit:
            return []
        rows = self.db.execute(
            "SELECT body FROM conversation WHERE role='User' "
            "AND (via IS NULL OR via != 'guest') "
            "ORDER BY id DESC LIMIT ?", (limit,),
        ).fetchall()
        return [row["body"] for row in reversed(rows)]

    # ---- pending actions (owner approval gate for os.apply) --------------

    def park_action(self, project_id: str | None, description: str, task_json: str) -> int:
        cur = self._write(
            "INSERT INTO pending_actions (project_id,description,task_json,created_at) "
            "VALUES (?,?,?,?)",
            (project_id, description, task_json, time.time()),
        )
        return int(cur.lastrowid)

    def pending_actions(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT id,project_id,description,status,created_at,task_json "
            "FROM pending_actions WHERE status='pending' ORDER BY created_at").fetchall()
        return [
            {**{k: r[k] for k in r.keys() if k != "task_json"},
             "preview": preview(r["task_json"])}
            for r in rows
        ]

    def take_action(self, action_id: int) -> dict | None:
        """Atomically claim a pending action for execution. Returns the row
        or None if it was not pending — a double-click on Approve must not
        run an apt install twice."""
        cur = self._write(
            "UPDATE pending_actions SET status='approved', decided_at=? "
            "WHERE id=? AND status='pending'", (time.time(), action_id))
        if cur.rowcount == 0:
            return None
        row = self.db.execute(
            "SELECT * FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        return dict(row) if row else None

    def decline_action(self, action_id: int) -> bool:
        cur = self._write(
            "UPDATE pending_actions SET status='declined', decided_at=? "
            "WHERE id=? AND status='pending'", (time.time(), action_id))
        return cur.rowcount > 0

    def settle_action(self, action_id: int, ok: bool, result: str) -> None:
        self._write(
            "UPDATE pending_actions SET status=?, result=? WHERE id=?",
            ("executed" if ok else "failed", result[:2000], action_id))

    # ---- nodes -----------------------------------------------------------

    def record_node(self, assignment, profile) -> None:
        self._write(
            "INSERT OR REPLACE INTO nodes (node_id,name,hostname,profile,"
            "capabilities,note,enrolled_at,last_seen) VALUES (?,?,?,?,?,?,?,?)",
            (assignment.node_id, assignment.name, profile.hostname,
             profile.to_json(), json.dumps(assignment.capabilities),
             assignment.note, time.time(), time.time()),
        )

    def all_nodes(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT node_id,name,capabilities,last_seen FROM nodes").fetchall()]

    def in_flight_tasks(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT capability,assigned_to,status FROM tasks "
            "WHERE status IN ('queued','claimed','running') "
            "ORDER BY created_at DESC LIMIT 20"
        ).fetchall()
        return [dict(r) for r in rows]

    def known_node(self, node_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM nodes WHERE node_id=?", (node_id,)).fetchone()
        return dict(row) if row else None

    def nodes(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM nodes ORDER BY enrolled_at")]

    def coverage(self) -> dict[str, list[str]]:
        """Which machine covers which capabilities, for proposing a sensible
        role to a newcomer rather than duplicating what is already handled."""
        return {r["name"]: json.loads(r["capabilities"] or "[]") for r in self.nodes()}

    # ---- settings (owner switches that must survive a restart) ---------

    def setting(self, key: str, default: str = "") -> str:
        row = self.db.execute(
            "SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self._write(
            "INSERT INTO settings (key,value,updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, value, time.time()),
        )

    def add_face(self, subject: str, blob: bytes) -> None:
        self._write(
            "INSERT INTO faces (subject,embedding,created_at) VALUES (?,?,?)",
            (subject, blob, time.time()),
        )

    def face_embeddings(self, subject: str) -> list[bytes]:
        rows = self.db.execute(
            "SELECT embedding FROM faces WHERE subject=? ORDER BY id",
            (subject,),
        ).fetchall()
        return [bytes(row["embedding"]) for row in rows]

    def replace_faces(self, subject: str, blobs: list[bytes]) -> None:
        with self.db:
            self.db.execute("DELETE FROM faces WHERE subject=?", (subject,))
            self.db.executemany(
                "INSERT INTO faces (subject,embedding,created_at) "
                "VALUES (?,?,?)",
                ((subject, blob, time.time()) for blob in blobs),
            )

    def forget_faces(self, subject: str) -> int:
        cur = self._write("DELETE FROM faces WHERE subject=?", (subject,))
        return cur.rowcount

    # ---- notices (supervisor -> conversation) ---------------------------

    def notice(self, kind: str, body: str, project_id: str | None = None) -> None:
        """The supervisor loop never speaks to you. It leaves a note here and
        the conversation loop picks it up on your next turn."""
        self._write(
            "INSERT INTO notices (project_id,kind,body,created_at) VALUES (?,?,?,?)",
            (project_id, kind, body, time.time()),
        )

    def undelivered(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM notices WHERE delivered_at IS NULL ORDER BY created_at")]

    def recent_notices(self, limit: int = 8) -> list[dict]:
        """Delivered or not, the last few, oldest first: a panel that only
        showed undelivered ones would go blank the moment Flint speaks."""
        rows = self.db.execute(
            "SELECT * FROM notices ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def mark_delivered(self, ids: list[int]) -> None:
        if ids:
            self.db.executemany(
                "UPDATE notices SET delivered_at=? WHERE id=?",
                [(time.time(), i) for i in ids],
            )
            self.db.commit()

    # ---- context assembly -----------------------------------------------

    def briefing(self, project_id: str, recent_work: bool = True) -> str:
        """The compact project view injected into Flint's prompt each turn.

        Structured, not retrieved. Small on purpose — his context window is
        the scarcest resource in the system. `recent_work=False` leaves out
        the list of past jobs: for "hello" or "thanks" it only slows him down
        and tempts him to bring up old jobs.
        """
        proj = self.project(project_id)
        if not proj:
            return ""
        parts = [f"Project: {proj['name']} — {proj['goal']}"]
        decisions = self.standing_decisions(project_id)
        if decisions:
            parts.append("Standing decisions:\n" + "\n".join(
                f"  - {d['decision']} ({d['rationale']})" for d in decisions))
        questions = self.open_questions(project_id)
        if questions:
            parts.append("Open questions:\n" + "\n".join(
                f"  - {q['question']}" + (" [blocking]" if q["blocking"] else "")
                for q in questions))
        rows = self.db.execute(
            "SELECT capability, status, summary, error FROM tasks WHERE project_id=? "
            "ORDER BY created_at DESC LIMIT 8", (project_id,)).fetchall()
        if rows and recent_work:
            parts.append(
                "Recent work (already reported to the owner at the time; context "
                "only, do not bring it up unless asked):\n" + "\n".join(
                    f"  - [{r['status']}] {r['capability']}: "
                    f"{(r['summary'] or r['error'] or '')[:120]}"
                    for r in rows))
        next_steps = self.steps(project_id, "next", limit=5)
        if next_steps:
            parts.append("Open next steps:\n" + "\n".join(
                f"  {index}. {step['body']}"
                for index, step in enumerate(next_steps, 1)))
        problems = self.steps(project_id, "problem", limit=5)
        if problems:
            parts.append("Open problems:\n" + "\n".join(
                f"  - {problem['body']}" for problem in problems))
        return "\n\n".join(parts)

    def resume_brief(self, pid: str) -> str:
        project = self.project(pid)
        if not project:
            return ""

        project_section = f"Project: {project['name']}"
        if project.get("goal"):
            project_section += f"\nGoal: {project['goal']}"
        if len(project_section) > 300:
            project_section = project_section[:297].rstrip() + "..."
        parts = [project_section]

        def add_section(title: str, lines: list[str], budget: int) -> None:
            if not lines:
                return
            section = f"{title}:\n"
            for line in lines:
                rendered = f"  - {line}\n"
                available = budget - len(section)
                if available <= 0:
                    break
                if len(rendered) > available:
                    section += (
                        rendered[:available - 3].rstrip() + "..."
                        if available > 3 else "." * available
                    )
                    break
                section += rendered
            parts.append(section.rstrip())

        if project.get("root"):
            root = f"Root: {project['root']}"
            parts.append(root if len(root) <= 250 else root[:247].rstrip() + "...")
        files = self.project_files(pid)
        add_section("Relevant files", files, 350)
        decisions = self.standing_decisions(pid)
        add_section("Standing decisions", [
            f"{item['decision']} ({item['rationale']})" for item in decisions
        ], 400)
        done = self.steps(pid, "done", open_only=False, limit=5)
        add_section("Completed work", [item["body"] for item in done], 450)
        problems = self.steps(pid, "problem", limit=20)
        add_section("Unresolved problems", [item["body"] for item in problems], 300)
        next_steps = self.steps(pid, "next", limit=20)
        add_section("Next steps", [
            f"{index}. {item['body']}"
            for index, item in enumerate(next_steps, 1)
        ], 350)
        questions = self.open_questions(pid)
        add_section("Open questions", [
            f"{item['question']}" + (
                " [blocking]" if item["blocking"] else "")
            for item in questions
        ], 250)
        rows = self.db.execute(
            "SELECT capability, status, summary, error FROM tasks WHERE project_id=? "
            "ORDER BY created_at DESC LIMIT 8", (pid,)).fetchall()
        add_section("Recent task outcomes", [
            f"[{row['status']}] {row['capability']}: "
            f"{(row['summary'] or row['error'] or '')[:120]}"
            for row in rows
        ], 300)
        brief = "\n\n".join(parts)
        return brief if len(brief) <= 3000 else brief[:2997].rstrip() + "..."

    def export(self, project_id: str) -> str:
        return json.dumps({
            "project": self.project(project_id),
            "decisions": self.standing_decisions(project_id),
            "open_questions": self.open_questions(project_id),
        }, indent=2)
