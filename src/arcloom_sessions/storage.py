"""User-scoped SQLite conversation storage and read-only context selection."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from arcloom.contracts import Message
from arcloom_artifacts import ArtifactRef, ArtifactStore
from arcloom_durable.types import encode, identity, require_text


class Conflict(ValueError):
    """A stale client, conflicting request or invalid continuation."""


class Busy(RuntimeError):
    """A reserved turn has not yet committed. Retry its original request ID."""


@dataclass(frozen=True)
class Window:
    """Limit whole transcript pairs and additional JSON references in characters."""

    max_turns: int = 8
    max_chars: int = 6000
    max_reference_chars: int = 3000
    max_artifacts: int = 4

    def __post_init__(self):
        for value in (self.max_turns, self.max_chars, self.max_reference_chars, self.max_artifacts):
            if type(value) is not int or value < 0:
                raise ValueError("Window limits must be nonnegative integers")


@dataclass(frozen=True)
class Turn:
    number: int
    request_id: str
    task_id: str
    profile: str
    request: str
    status: str
    answer: Optional[str]
    run_id: Optional[str]
    wait_for: Optional[str]
    artifacts: tuple[ArtifactRef, ...]
    created_at: str
    origin: str
    steps: int
    tool_calls: int
    strategy_steps: int


def _turn(row):
    return Turn(
        row["number"], row["request_id"], row["task_id"], row["profile"], row["request"],
        row["status"], row["answer"], row["run_id"], row["wait_for"],
        tuple(ArtifactRef(**item) for item in json.loads(row["artifacts"])),
        row["created_at"], row["origin"], row["steps"], row["tool_calls"], row["strategy_steps"],
    )


def timestamp():
    return datetime.now(timezone.utc).isoformat()


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    scope TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL,
    parent TEXT, fork_at INTEGER, updated_at TEXT NOT NULL,
    summary TEXT, through_turn INTEGER NOT NULL DEFAULT 0, UNIQUE(owner,name)
);
CREATE TABLE IF NOT EXISTS summary_edits (
    scope TEXT NOT NULL, edit INTEGER NOT NULL, base INTEGER NOT NULL, through_turn INTEGER NOT NULL,
    body TEXT, status TEXT NOT NULL, PRIMARY KEY(scope,edit)
);
CREATE TABLE IF NOT EXISTS turns (
    scope TEXT NOT NULL, number INTEGER NOT NULL, request_id TEXT NOT NULL,
    task_id TEXT NOT NULL, profile TEXT NOT NULL, version TEXT NOT NULL, request TEXT NOT NULL,
    status TEXT NOT NULL, answer TEXT, run_id TEXT, wait_for TEXT, artifacts TEXT NOT NULL,
    created_at TEXT NOT NULL, origin TEXT NOT NULL, signature TEXT NOT NULL, binding TEXT NOT NULL, envelope TEXT,
    steps INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0,
    strategy_steps INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(scope,number), UNIQUE(scope,request_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS active_turn ON turns(scope) WHERE status='pending';
CREATE INDEX IF NOT EXISTS task_order ON turns(scope,task_id,number);
CREATE TABLE IF NOT EXISTS preferences (
    owner TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(owner,name)
);
"""


class SessionStore:
    """Bind the database to a trusted tenant/user pair. Never take identity from a model."""

    def __init__(self, path: Path, *, tenant_id: str, user_id: str, artifacts: Optional[ArtifactStore] = None):
        require_text(tenant_id, user_id)
        if artifacts is not None and (artifacts.tenant_id, artifacts.actor) != (tenant_id, user_id):
            raise PermissionError("Artifact store identity must match the session owner")
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.owner = identity(tenant_id, user_id)
        self.artifacts = artifacts
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=10, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()

    def open(self, name: str) -> Session:
        """Create on first use. Reopening returns the same owner's session."""
        session = Session(self, name)
        with self.transaction(write=True) as db:
            db.execute("INSERT OR IGNORE INTO sessions(scope,owner,name,updated_at) VALUES (?,?,?,?)",
                       (session.scope, self.owner, name, timestamp()))
        return session

    def list_sessions(self) -> list[dict]:
        with self.transaction() as db:
            rows = db.execute(
                """SELECT name,parent,fork_at,updated_at,through_turn,
                   (SELECT MAX(number) FROM turns t WHERE t.scope=s.scope) AS last_turn
                   FROM sessions s WHERE owner=? ORDER BY updated_at DESC,name""", (self.owner,),
            )
            return [dict(row) for row in rows]

    def remember(self, key: str, value: str) -> None:
        """Explicitly save a preference for this user, available to their other sessions."""
        require_text(key, value)
        with self.transaction(write=True) as db:
            db.execute("INSERT OR REPLACE INTO preferences VALUES (?,?,?,?)",
                       (self.owner, key, value, timestamp()))

    def forget(self, key: str) -> bool:
        with self.transaction(write=True) as db:
            return bool(db.execute("DELETE FROM preferences WHERE owner=? AND name=?",
                                   (self.owner, key)).rowcount)

    def validate_ref(self, ref: ArtifactRef) -> None:
        if self.artifacts is None or ref.tenant_id != self.tenant_id:
            raise PermissionError("No matching artifact store")
        if self.artifacts.ref(ref.artifact_id, ref.version) != ref:
            raise Conflict("Artifact digest mismatch")


class Session:
    def __init__(self, store: SessionStore, name: str):
        require_text(name)
        self.store = store
        self.name = name
        self.scope = identity(store.owner, name)

    def history(self, *, after: int = 0, limit: int = 100, contains: str = "") -> list[Turn]:
        """Page through stored turns, optionally matching literal text in either role."""
        if type(after) is not int or after < 0 or type(limit) is not int or limit < 1:
            raise ValueError("Invalid history range")
        with self.store.transaction() as db:
            rows = db.execute(
                """SELECT * FROM turns WHERE scope=? AND number>?
                   AND (instr(request,?)>0 OR instr(answer,?)>0) ORDER BY number LIMIT ?""",
                (self.scope, after, contains, contains, limit),
            )
            return [_turn(row) for row in rows]

    def pending(self) -> list[Turn]:
        """Return the most recent pending or waiting turn of each local task."""
        with self.store.transaction() as db:
            rows = db.execute(
                """SELECT * FROM turns t WHERE scope=? AND origin=? AND status IN ('pending','waiting')
                   AND NOT EXISTS (SELECT 1 FROM turns n WHERE n.scope=t.scope AND n.task_id=t.task_id
                                   AND n.number>t.number) ORDER BY number""",
                (self.scope, self.name),
            )
            return [_turn(row) for row in rows]

    def summaries(self):
        """Return this session's accepted edits and stale proposals, including source turn numbers."""
        with self.store.transaction() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM summary_edits WHERE scope=? ORDER BY edit", (self.scope,))]

    def summarize(self, through: int, text: str, *, expected=None):
        """Specify the accepted edit ID to keep concurrent proposals without replacing the winner."""
        require_text(text)
        if expected is not None and (type(expected) is not int or expected < 0):
            raise ValueError("Expected a nonnegative summary revision")
        with self.store.transaction(write=True) as db:
            if type(through) is not int or not db.execute(
                "SELECT 1 FROM turns WHERE scope=? AND number=? AND status!='pending'", (self.scope, through),
            ).fetchone():
                raise ValueError("Summary needs a committed turn")
            last, head, cleared = db.execute(
                """SELECT coalesce(max(edit),0),
                          coalesce(max(CASE WHEN status!='conflict' THEN edit END),0),
                          coalesce(max(CASE WHEN status='cleared' THEN edit END),0)
                   FROM summary_edits WHERE scope=?""", (self.scope,)).fetchone()
            if cleared and (expected is None or expected < cleared):
                raise Conflict("Reload the cleared summary before writing")
            if expected is not None and expected > head:
                raise Conflict("Unknown summary revision")
            base = head if expected is None else expected
            status = "accepted" if base == head else "conflict"
            db.execute("INSERT INTO summary_edits VALUES(?,?,?,?,?,?)",
                       (self.scope, last + 1, base, through, text, status))
            if status == "accepted":
                db.execute("UPDATE sessions SET summary=?,through_turn=?,updated_at=? WHERE scope=?",
                           (text, through, timestamp(), self.scope))
        if expected is not None:
            return {"edit": last + 1, "status": status, "through": through}

    def fork(self, name: str, *, through: int) -> Session:
        """Copy a committed prefix and its references, leaving live tasks in the parent."""
        child = Session(self.store, name)
        with self.store.transaction(write=True) as db:
            if type(through) is not int or not db.execute(
                "SELECT 1 FROM turns WHERE scope=? AND number=? AND status!='pending'", (self.scope, through),
            ).fetchone():
                raise ValueError("Fork needs a committed turn")
            if db.execute("SELECT 1 FROM sessions WHERE scope=?", (child.scope,)).fetchone():
                raise Conflict("Session already exists")
            db.execute(
                """INSERT INTO sessions(scope,owner,name,parent,fork_at,updated_at,summary,through_turn)
                   SELECT ?,owner,?,name,?,?,CASE WHEN through_turn<=? THEN summary END,
                          CASE WHEN through_turn<=? THEN through_turn ELSE 0 END
                   FROM sessions WHERE scope=?""",
                (child.scope, name, through, timestamp(), through, through, self.scope),
            )
            db.execute(
                """INSERT INTO turns
                   SELECT ?,number,request_id,task_id,profile,version,request,status,answer,run_id,
                          wait_for,artifacts,created_at,origin,signature,binding,NULL,steps,tool_calls,strategy_steps
                   FROM turns WHERE scope=? AND number<=?""",
                (child.scope, self.scope, through),
            )
        return child

    def artifacts(self, limit: int = 4) -> tuple[ArtifactRef, ...]:
        """Return the latest accessible, explicitly pinned version of each recent document."""
        if type(limit) is not int or limit < 0:
            raise ValueError("Expected a nonnegative artifact limit")
        if self.store.artifacts is None or limit == 0:
            return ()
        selected = {}
        with self.store.transaction() as db:
            rows = db.execute(
                """SELECT artifacts FROM turns WHERE scope=? AND status IN ('completed','waiting','needs_input')
                   AND artifacts!='[]' ORDER BY number DESC""", (self.scope,),
            )
            for row in rows:
                for item in reversed(json.loads(row["artifacts"])):
                    ref = ArtifactRef(**item)
                    if ref.artifact_id in selected:
                        continue
                    try:
                        self.store.validate_ref(ref)
                    except (PermissionError, KeyError):
                        continue
                    selected[ref.artifact_id] = ref
                    if len(selected) == limit:
                        return tuple(selected.values())
        return tuple(selected.values())

    def context(self, window: Window = Window(), *, memory_keys=(), attachments=()):
        """Select recent complete pairs, a summary, approved preference keys and exact artifact refs."""
        with self.store.transaction() as db:
            record = db.execute("SELECT summary,through_turn FROM sessions WHERE scope=?", (self.scope,)).fetchone()
            references = {}
            if record["summary"]:
                summary = {"through": record["through_turn"], "text": record["summary"]}
                if len(encode({"summary": summary})) <= window.max_reference_chars:
                    references["summary"] = summary
            through = record["through_turn"] if "summary" in references else 0
            pairs = []
            remaining = window.max_chars
            for row in db.execute(
                """SELECT request,answer FROM turns WHERE scope=? AND number>?
                   AND status IN ('completed','needs_input') AND answer IS NOT NULL
                   ORDER BY number DESC LIMIT ?""", (self.scope, through, window.max_turns),
            ):
                remaining -= len(row["request"]) + len(row["answer"])
                if remaining < 0:
                    break
                pairs.append((Message("user", row["request"]), Message("assistant", row["answer"])))

            preferences = {}
            for key in memory_keys:
                row = db.execute("SELECT value FROM preferences WHERE owner=? AND name=?",
                                 (self.store.owner, key)).fetchone()
                if row:
                    candidate = {**preferences, key: row["value"]}
                    if len(encode({**references, "memory": candidate})) <= window.max_reference_chars:
                        preferences = candidate
            if preferences:
                references["memory"] = preferences
            attached = []
            for ref in attachments:
                self.store.validate_ref(ref)
                attached.append(asdict(ref))
            if len(attached) > window.max_artifacts:
                raise ValueError("Too many selected artifacts")
            if attached and len(encode({**references, "artifacts": attached})) > window.max_reference_chars:
                raise ValueError("Selected references exceed the context budget")
            for ref in self.artifacts(window.max_artifacts):
                if len(attached) >= window.max_artifacts:
                    break
                if any(item["artifact_id"] == ref.artifact_id for item in attached):
                    continue
                candidate = [*attached, asdict(ref)]
                if len(encode({**references, "artifacts": candidate})) <= window.max_reference_chars:
                    attached = candidate
            if attached:
                references["artifacts"] = attached
            waiting = []
            for turn in reversed(self.pending()):
                if turn.status != "waiting":
                    continue
                candidate = [*waiting, {"task_id": turn.task_id, "wait_for": turn.wait_for}]
                if len(encode({**references, "waiting": candidate})) > window.max_reference_chars:
                    break
                waiting = candidate
            if waiting:
                references["waiting"] = waiting
        messages = tuple(message for pair in reversed(pairs) for message in pair)
        return messages, references

    def bind(self, profile, **options):
        """Create a turn runner for this session and a specific ArcLoom profile."""
        from .agent import SessionAgent
        return SessionAgent(self, profile, **options)
