"""Tie one user turn to an idempotent ArcLoom durable event."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, replace
from typing import Optional
from uuid import uuid4

from arcloom import Profile
from arcloom.contracts import Message, Observation, Task
from arcloom.services import Extension
from arcloom_artifacts import ArtifactRef
from arcloom_durable import Event, Store, Worker, Workflow
from arcloom_durable.types import encode, identity, require_text

from .storage import Busy, Conflict, Session, Turn, Window, _turn, timestamp


START = "session.message"


class SessionAgent:
    """Bind a profile and context policy to an existing conversation."""

    def __init__(
        self, session: Session, profile: Profile, *, version: str = "1", instructions: str = "",
        window: Window = Window(), memory_keys=(), signals=(), checkpoint_types=(),
        repeatable_tools=(), observer=None,
    ):
        self.session = session
        self.profile = profile
        self.instructions = instructions
        self.window = window
        if isinstance(memory_keys, str) or isinstance(signals, str):
            raise TypeError("Use a sequence of names for memory_keys and signals")
        self.memory_keys = tuple(memory_keys)
        self.observer = observer
        self.workflow = Workflow(
            profile, version, START, self._task, tuple(signals),
            tuple(dict.fromkeys((ArtifactRef, *checkpoint_types))), tuple(repeatable_tools),
        )
        require_text(*self.memory_keys)
        host = profile.build()
        policy = host.context_policy
        check_session = getattr(policy, "validate_session", None)
        if check_session is not None:
            check_session(session)
        driver = host.strategy if host.strategy is not None else host.loop
        self.binding = identity(
            profile.name, version, instructions, self.workflow.signals, asdict(profile.limits),
            driver.name, host.model.name if host.model is not None else None,
            [(tool.spec.name, tool.version) for tool in profile.tools],
            [(item.name, item.version) for item in host.plugins],
            host.retry_policy.name, host.context_builder.name, host.executor.name, host.state_store.name,
            [item.name for item in host.extensions], [item.name for item in host.finish_checks],
            self.workflow.repeatable_tools, self.memory_keys, asdict(window),
            *([policy.name] if policy is not None else []),
            *([host.scope_key] if host.scope_key else []),
        )

    def _task(self, event):
        return Task(event.correlation_id, event.payload["text"], self.instructions)

    def _queue(self, task_id, profile=None):
        workflow = replace(self.workflow, profile=profile) if profile is not None else self.workflow
        source = identity("session", self.session.scope, task_id)
        store = self.session.store
        return Store(store.path, store.tenant_id, source, workflow)

    def send(
        self, text: str, *, request_id: Optional[str] = None, task_id: Optional[str] = None,
        attachments=(), expected_turn: Optional[int] = None,
    ) -> Turn:
        """Start a task. Reusing the same request ID and input returns the saved turn."""
        if request_id is None:
            request_id = uuid4().hex
        if task_id is None:
            task_id = request_id
        return self._submit(text, request_id, task_id, START, {}, attachments, expected_turn)

    def resume(
        self, task_id: str, kind: str, text: str, *, request_id: str, payload=None,
        attachments=(), expected_turn: Optional[int] = None,
    ) -> Turn:
        """Continue a local waiting task with a registered signal; preserve its budgets."""
        if kind not in self.workflow.signals:
            raise Conflict("Unregistered continuation")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict) or "text" in payload:
            raise ValueError("Use text for the message and payload for other signal data")
        return self._submit(text, request_id, task_id, kind, payload, attachments, expected_turn)

    def _submit(self, text, request_id, task_id, kind, payload, attachments, expected_turn):
        require_text(text, request_id, task_id)
        refs = tuple(attachments)
        envelope = {
            "binding": self.binding, "kind": kind, "payload": {**payload, "text": text},
            "attachments": [asdict(ref) for ref in refs],
        }
        if json.loads(encode(envelope)) != envelope:
            raise ValueError("Use JSON-compatible event data")
        signature = identity(task_id, envelope)
        scope = self.session.scope
        with self.session.store.transaction(write=True) as db:
            prior = db.execute("SELECT * FROM turns WHERE scope=? AND request_id=?", (scope, request_id)).fetchone()
            if prior:
                if prior["signature"] != signature or prior["origin"] != self.session.name:
                    raise Conflict("Request ID already used for another input")
                if prior["status"] != "pending":
                    return _turn(prior)
            else:
                head = db.execute(
                    "SELECT number,status FROM turns WHERE scope=? ORDER BY number DESC LIMIT 1", (scope,),
                ).fetchone()
                if head and head["status"] == "pending":
                    raise Busy("Finish or retry the pending turn first")
                number = head["number"] + 1 if head else 1
                if expected_turn is not None and expected_turn != number - 1:
                    raise Conflict("Conversation has advanced")
                last = db.execute(
                    "SELECT * FROM turns WHERE scope=? AND task_id=? ORDER BY number DESC LIMIT 1",
                    (scope, task_id),
                ).fetchone()
                if kind == START:
                    if last:
                        raise Conflict("Task ID already used; choose a new ID or resume the waiting task")
                elif (not last or last["origin"] != self.session.name or last["status"] != "waiting"
                      or last["wait_for"] != kind or last["profile"] != self.profile.name
                      or last["binding"] != self.binding):
                    raise Conflict("No matching waiting task in this session")
                messages, references = self.session.context(
                    self.window, memory_keys=self.memory_keys, attachments=refs,
                )
                envelope["messages"] = [asdict(message) for message in messages]
                envelope["references"] = references
                created = timestamp()
                if last is not None:
                    created = max(created, last["created_at"])
                db.execute(
                    """INSERT INTO turns(scope,number,request_id,task_id,profile,version,request,
                       status,artifacts,created_at,origin,signature,binding,envelope)
                       VALUES (?,?,?,?,?,?,?,'pending',?,?,?,?,?,?)""",
                    (scope, number, request_id, task_id, self.profile.name, self.workflow.version, text,
                     encode(envelope["attachments"]), created, self.session.name, signature, self.binding, encode(envelope)),
                )
        return self.retry(request_id)

    def _result(self, db, event, result):
        row = db.execute(
            "SELECT * FROM turns WHERE scope=? AND request_id=?", (self.session.scope, event.event_id),
        ).fetchone()
        if not row or row["status"] != "pending" or row["task_id"] != result.state.task.task_id:
            raise Conflict("Turn no longer owns this task")
        refs = list(_turn(row).artifacts)
        for entry in result.state.history:
            if isinstance(entry, Observation) and entry.tool == "save_markdown" and entry.result:
                refs.append(ArtifactRef(**entry.result))
        if result.checkpoint and isinstance(result.checkpoint.stage.data, ArtifactRef):
            refs.append(result.checkpoint.stage.data)
        unique = list(dict.fromkeys(refs))
        for ref in unique:
            if ref.tenant_id != self.session.store.tenant_id:
                raise PermissionError("Artifact tenant mismatch")
        wait_for = result.checkpoint.stage.wait_for if result.checkpoint else None
        db.execute(
            """UPDATE turns SET status=?, answer=?, run_id=?, wait_for=?, artifacts=?, steps=?,
               tool_calls=?, strategy_steps=?, envelope=NULL WHERE scope=? AND number=?""",
            (result.status, result.answer, result.run_id, wait_for, encode([asdict(ref) for ref in unique]),
             result.steps, result.tool_calls, result.strategy_steps, self.session.scope, row["number"]),
        )
        db.execute("UPDATE sessions SET updated_at=? WHERE scope=?", (timestamp(), self.session.scope))

    def retry(self, request_id: str, *, redrive: bool = False) -> Turn:
        """Recover a reserved request after interruption. Busy means a lease or backoff is active."""
        scope = self.session.scope
        with self.session.store.transaction() as db:
            row = db.execute("SELECT * FROM turns WHERE scope=? AND request_id=?", (scope, request_id)).fetchone()
        if not row or row["origin"] != self.session.name:
            raise KeyError(request_id)
        if row["status"] != "pending":
            return _turn(row)
        envelope = json.loads(row["envelope"])
        if envelope["binding"] != self.binding:
            raise Conflict("The pending request belongs to a different configuration")
        messages = tuple(Message(**item) for item in envelope["messages"])
        references = envelope["references"]
        if envelope["kind"] != START:
            references["continuation"] = {"kind": envelope["kind"], "text": row["request"]}
        for item in references.get("artifacts", ()):
            self.session.store.validate_ref(ArtifactRef(**item))

        def enrich(context):
            return replace(
                context, messages=messages + context.messages,
                references={**context.references, "session": deepcopy(references)} if references else context.references,
            )

        extension = Extension("session-context@1", before_model=enrich)
        profile = replace(self.profile, extensions=(extension,) + self.profile.extensions)
        queue = self._queue(row["task_id"], profile)
        queue.submit(Event(
            queue.tenant, queue.source, request_id, envelope["kind"],
            row["created_at"], row["task_id"], envelope["payload"],
        ))
        if redrive:
            for item in queue.status(row["task_id"])["inbox"]:
                if item["event_id"] == request_id and item["status"] == "dead":
                    queue.redrive("inbox", item["id"])
        Worker(queue, observer=self.observer, result_sink=self._result).run_once(event_id=request_id)
        with self.session.store.transaction() as db:
            saved = db.execute("SELECT * FROM turns WHERE scope=? AND request_id=?", (scope, request_id)).fetchone()
        if saved["status"] == "pending":
            raise Busy("Turn is leased, delayed or awaiting dead-letter recovery")
        return _turn(saved)

    def replay(self, task_id: str, observer, *, after: int = 0) -> int:
        """Read this session's durable task trace across all attempts and resumes."""
        return self._queue(task_id).replay(observer, after=after)
