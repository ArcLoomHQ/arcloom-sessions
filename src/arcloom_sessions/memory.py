"""Explicit memory with compare-and-swap revisions and revocable project sharing."""

import math
import time
from typing import Optional
from dataclasses import dataclass

from arcloom_durable.types import identity, require_text
from .storage import Conflict


@dataclass(frozen=True)
class Memory:
    key: str
    version: int
    value: str
    expires: Optional[float]


class MemoryBook:
    """Identity comes from an authenticated SessionStore. Write access stays with the owner."""

    def __init__(self, store, *, project=None, owner=None, clock=time.time):
        if owner is not None and not project:
            raise ValueError("Sharing requires a project")
        if project is not None:
            require_text(project)
        self.store = store
        self.actor = store.owner
        self.owner = store.owner if owner is None else identity(store.tenant_id, owner)
        self.scope = identity(self.owner, project or "")
        self.clock = clock
        with store.transaction(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS memory_items(
                scope TEXT, key TEXT, version INTEGER, value TEXT, expires REAL, PRIMARY KEY(scope,key))""")
            db.execute("""CREATE TABLE IF NOT EXISTS memory_shares(
                scope TEXT, reader TEXT, PRIMARY KEY(scope,reader))""")
            db.execute("""CREATE TABLE IF NOT EXISTS memory_actions(
                scope TEXT, key TEXT, version INTEGER, action TEXT, changed REAL,
                UNIQUE(scope,key,version))""")
        self.project = project

    def _write_access(self):
        if self.actor != self.owner:
            raise PermissionError("Only the owner may update memory")

    def _access(self, db):
        if self.actor == self.owner:
            return
        if not db.execute("SELECT 1 FROM memory_shares WHERE scope=? AND reader=?",
                          (self.scope, self.actor)).fetchone():
            raise PermissionError("Project access is not active")

    def share(self, reader, *, enabled=True):
        self._write_access()
        require_text(reader)
        if not self.project:
            raise PermissionError("Personal memory is private")
        actor = identity(self.store.tenant_id, reader)
        with self.store.transaction(write=True) as db:
            if enabled:
                db.execute("INSERT OR IGNORE INTO memory_shares VALUES(?,?)", (self.scope, actor))
            else:
                db.execute("DELETE FROM memory_shares WHERE scope=? AND reader=?", (self.scope, actor))

    def _change(self, key, value, expected, action, lifetime):
        self._write_access()
        require_text(key)
        if type(expected) is not int or expected < 0:
            raise ValueError("Provide the expected version")
        if lifetime is not None and (not math.isfinite(lifetime) or lifetime <= 0):
            raise ValueError("Expiry must be positive")
        now = self.clock()
        with self.store.transaction(write=True) as db:
            row = db.execute("SELECT version FROM memory_items WHERE scope=? AND key=?",
                             (self.scope, key)).fetchone()
            if (row[0] if row else 0) != expected:
                raise Conflict("Memory revision changed")
            version = expected + 1
            db.execute("INSERT OR REPLACE INTO memory_items VALUES(?,?,?,?,?)",
                       (self.scope, key, version, value, now + lifetime if lifetime else None))
            db.execute("INSERT INTO memory_actions VALUES(?,?,?,?,?)",
                       (self.scope, key, version, action, now))
            return version

    def put(self, key, value, *, expected=0, consent=False, lifetime=None):
        """Only an explicit True permits storage, including corrections."""
        self._write_access()
        if consent is not True:
            return None
        require_text(value)
        return self._change(key, value, expected, "saved" if not expected else "corrected", lifetime)

    def forget(self, key, *, expected):
        return self._change(key, None, expected, "forgotten", None)

    def erase(self, key, *, expected, clear_summaries=False):
        """Atomically forget one value and optionally clear all summaries owned by this user."""
        self._write_access()
        require_text(key)
        if type(clear_summaries) is not bool or type(expected) is not int or expected < 1:
            raise ValueError("Expected an explicit scope and existing revision")
        with self.store.transaction(write=True) as db:
            changed = db.execute("""UPDATE memory_items SET value=NULL,expires=NULL,version=version+1
                                    WHERE scope=? AND key=? AND version=?""",
                                 (self.scope, key, expected))
            if not changed.rowcount:
                raise Conflict("Memory revision changed")
            db.execute("INSERT INTO memory_actions VALUES(?,?,?,?,?)",
                       (self.scope, key, expected + 1, "forgotten", self.clock()))
            scopes = []
            if clear_summaries:
                # A free-form summary may combine several keys, including in a fork.
                scopes = list(db.execute("SELECT scope FROM sessions WHERE owner=?", (self.owner,)))
                for (scope,) in scopes:
                    db.execute("UPDATE summary_edits SET body=NULL WHERE scope=?", (scope,))
                    db.execute("""INSERT INTO summary_edits
                                  SELECT ?,coalesce(max(edit),0)+1,0,0,NULL,'cleared'
                                  FROM summary_edits WHERE scope=?""", (scope, scope))
                db.execute("UPDATE sessions SET summary=NULL,through_turn=0 WHERE owner=?", (self.owner,))
        retained = {"turns": "conversation history", "audit": "version and action only",
                    "external": "separate stores and backups"}
        if not clear_summaries:
            retained["summaries"] = "not requested"
        return {"version": expected + 1, "status": "cleared", "sessions": len(scopes), "retained": retained}

    def read(self, key, *, withhold=False):
        with self.store.transaction() as db:
            self._access(db)
            row = db.execute("SELECT * FROM memory_items WHERE scope=? AND key=?",
                             (self.scope, key)).fetchone()
            if (withhold or not row or row["value"] is None or
                    (row["expires"] is not None and self.clock() >= row["expires"])):
                return None
            return Memory(key, row["version"], row["value"], row["expires"])

    def audit(self, key):
        self._write_access()
        with self.store.transaction() as db:
            return [tuple(row) for row in db.execute(
                "SELECT version,action,changed FROM memory_actions WHERE scope=? AND key=? ORDER BY version",
                (self.scope, key))]

    def expire(self):
        self._write_access()
        with self.store.transaction(write=True) as db:
            return db.execute("""UPDATE memory_items SET value=NULL WHERE scope=? AND expires<=?
                              AND value IS NOT NULL""", (self.scope, self.clock())).rowcount

    def provider(self, keys, *, withheld=()):
        from arcloom_context import ContextItem
        book = self
        selected = tuple(key for key in keys if key not in withheld)

        class Source:
            name = "book@1/" + identity(book.scope, book.actor, selected)

            def validate_session(self, session):
                if session.store.owner != book.actor or session.store.path != book.store.path:
                    raise PermissionError("Mismatched memory binding")

            def revalidate(self, batch):
                for item in batch:
                    entry = book.read(item.key.split(":", 1)[1])
                    if entry is None or entry.version != item.metadata["version"]:
                        return False
                return True

            def __call__(self, context):
                for key in selected:
                    entry = book.read(key)
                    if entry:
                        yield ContextItem("memory:" + key, entry.value, "memory",
                                          metadata={"version": entry.version, "tenant_id": book.store.tenant_id,
                                                    "user_id": book.store.user_id})

        return Source()
