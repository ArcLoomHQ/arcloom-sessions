import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from arcloom import Profile, Stage
from arcloom.contracts import Reply, ToolCall
from arcloom_artifacts import ArtifactRef, ArtifactStore, store_plugin, writer
from arcloom_sessions import SessionStore


class Draft:
    name = "doc@1"

    def step(self, session, stage):
        if stage.name == "start":
            saved = session.call_tool(ToolCall("save_markdown", {
                "artifact_id": "report", "base_version": 0, "content": "original draft",
            }))
            return Stage("review", ArtifactRef(**saved.result), wait_for="approve")
        return Reply(f"approved v{stage.data.version}")


class ResumeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def store(self, actor="alice"):
        docs = ArtifactStore(self.root / "docs.sqlite", tenant_id="shop", actor=actor)
        return SessionStore(self.root / "chat.sqlite", tenant_id="shop", user_id=actor, artifacts=docs)

    def test_document_reopens_at_the_pinned_version_after_other_edits(self):
        store = self.store()
        profile = Profile("doc", strategy=Draft(), plugins=(store_plugin(store.artifacts), writer))
        chat = store.open("draft")
        original = chat.bind(profile, signals=("approve",)).send("write", request_id="one")
        ref, = original.artifacts
        self.assertEqual(ref.version, 1)
        store.artifacts.update(ref, "manual v2")
        reopened = self.store().open("draft")
        self.assertEqual(reopened.artifacts(), (ref,))
        self.assertEqual(reopened.store.artifacts.read_text(ref), "original draft")
        _, refs = reopened.context()
        self.assertEqual(refs["waiting"], [{"task_id": "one", "wait_for": "approve"}])
        self.assertEqual(refs["artifacts"][0]["version"], 1)
        self.assertNotIn("original draft", repr(refs))
        final = reopened.bind(profile, signals=("approve",)).resume("one", "approve", "OK", request_id="two")
        self.assertEqual((final.answer, final.tool_calls), ("approved v1", 1))
        self.assertEqual(reopened.pending(), [])
        self.assertEqual(reopened.artifacts(), (ref,))

    def test_revoked_reference_disappears_from_new_model_contexts(self):
        owner = self.store().artifacts
        first = owner.create("private", "data")
        owner.grant("private", "guest", "read")
        guest = self.store("guest").open("chat")

        class Text:
            name = "text"

            def step(self, session, stage):
                return Reply("ok")

        agent = guest.bind(Profile("p", strategy=Text()))
        agent.send("see attachment", attachments=(first,))
        self.assertEqual(guest.artifacts(), (first,))
        owner.revoke("private", "guest")
        self.assertEqual(guest.artifacts(), ())
        self.assertNotIn("artifacts", guest.context()[1])
        with self.assertRaises(PermissionError):
            agent.send("again", attachments=(first,))
        self.assertEqual(len(guest.history()), 1)

    def test_date_gap_process_restart_and_independent_new_session(self):
        program = """
import sys
from unittest.mock import patch
from arcloom import Profile
from arcloom.contracts import Decision, Reply
from arcloom_sessions import SessionStore

class Echo:
    name = "echo"

    def decide(self, context):
        previous = context.messages[-2].content if context.messages else "empty"
        return Decision(Reply(previous))

chat = SessionStore(sys.argv[1], tenant_id="org", user_id="user").open(sys.argv[2])
with patch("arcloom_sessions.agent.timestamp", return_value=sys.argv[3]):
    result = chat.bind(Profile("test", Echo())).send(sys.argv[4])
print(result.answer)
"""
        for name, date, request, expected in (
            ("old", "2026-02-01", "draft", "empty"),
            ("old", "2026-12-01", "continue", "draft"),
            ("new", "2026-12-01", "continue", "empty"),
        ):
            result = subprocess.run(
                [sys.executable, "-B", "-c", program, str(self.root / "time.sqlite"), name,
                 date + "T00:00:00+00:00", request],
                env=dict(os.environ, PYTHONUTF8="1"), text=True, capture_output=True,
                encoding="utf8", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), expected)
