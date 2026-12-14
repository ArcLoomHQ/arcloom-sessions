from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from arcloom import Profile
from arcloom.contracts import Decision, Reply
from arcloom_sessions import Conflict, SessionStore
from arcloom_sessions.memory import MemoryBook


class Echo:
    name = "echo"

    def decide(self, view):
        return Decision(Reply("ok"))


class SummaryEdits(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sessions.db"
        self.owner = SessionStore(self.path, tenant_id="org", user_id="alice")
        self.peer = SessionStore(self.path, tenant_id="org", user_id="bob")
        for store in (self.owner, self.peer):
            session = store.open("desk")
            agent = session.bind(Profile("demo", Echo()))
            agent.send("one", request_id="a")
            agent.send("one", request_id="a")
            self.assertEqual(len(session.history()), 1)
            session.summarize(1, "preferred east", expected=0)

    def test_conflict_retained_and_explicit_resolution(self):
        session = self.owner.open("desk")
        result = session.summarize(1, "west", expected=0)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual([s["body"] for s in session.summaries()], ["preferred east", "west"])
        self.assertEqual(session.summarize(1, "merged", expected=1)["edit"], 3)

    def test_clear_forks_preserve_other_owner_and_reject_stale_summary(self):
        book = MemoryBook(self.owner)
        book.put("place", "east", consent=True)
        session = self.owner.open("desk")
        fork = session.fork("copy", through=1)
        session.summarize(1, "stale", expected=0)
        report = book.erase("place", expected=1, clear_summaries=True)
        self.assertEqual(report["sessions"], 2)
        self.assertIn("turns", report["retained"])
        self.assertIsNone(book.read("place"))
        self.assertTrue(all(r["body"] is None for r in session.summaries()))
        self.assertEqual(self.peer.open("desk").summaries()[0]["body"], "preferred east")
        for target in (fork, session):
            with self.assertRaises(Conflict):
                target.summarize(1, "old", expected=0)
            with self.assertRaises(Conflict):
                target.summarize(1, "old")
            self.assertEqual(target.summaries()[-1]["status"], "cleared")
            target.summarize(1, "new", expected=target.summaries()[-1]["edit"])
        with self.assertRaises(Conflict):
            book.put("place", "east", consent=True, expected=1)
