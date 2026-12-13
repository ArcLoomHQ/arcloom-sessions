from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from arcloom import Profile, ToolAccess, TreeLimits
from arcloom.contracts import Decision, Reply
from arcloom_sessions import Conflict, SessionStore


class Echo:
    name = "echo"

    def decide(self, context):
        return Decision(Reply("ok"))


class ScopeTests(unittest.TestCase):
    def test_request_identity_includes_permissions_and_tree_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory) / "db", tenant_id="lab", user_id="alice")
            chat = store.open("desk")
            profile = Profile("demo", Echo())
            chat.bind(profile).send("hello", request_id="id")
            for changed in (replace(profile, access=ToolAccess(allow=[])), replace(profile, tree_limits=TreeLimits())):
                with self.assertRaises(Conflict):
                    chat.bind(changed).send("hello", request_id="id")
