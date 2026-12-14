from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from arcloom_sessions import Conflict, SessionStore
from arcloom_sessions.memory import MemoryBook


class BookTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "chat.db"
        self.alice = SessionStore(self.path, tenant_id="t", user_id="a")
        self.bob = SessionStore(self.path, tenant_id="t", user_id="b")

    def test_consent_withhold_conflict_and_clear(self):
        book = MemoryBook(self.alice)
        self.assertIsNone(book.put("place", "east"))
        self.assertEqual(book.audit("place"), [])
        book.put("place", "east", consent=True)
        self.assertIsNone(book.read("place", withhold=True))
        self.assertEqual(book.read("place").value, "east")
        book.put("place", "west", consent=True, expected=1)
        with self.assertRaises(Conflict):
            book.forget("place", expected=1)
        book.forget("place", expected=2)
        self.assertIsNone(book.read("place"))
        self.assertNotIn("east", str(book.audit("place")))
        self.assertEqual(len(book.audit("place")), 3)
        with self.assertRaises(PermissionError):
            book.share("b")

    def test_project_revocation_and_tenant(self):
        owner = MemoryBook(self.alice, project="team")
        owner.put("place","east", consent=True)
        peer = MemoryBook(self.bob, project="team", owner="a")
        owner.share("b")
        self.assertEqual(peer.read("place").value, "east")
        with self.assertRaises(PermissionError):
            peer.put("place", "west", expected=1, consent=True)
        foreign = SessionStore(self.path, tenant_id="other", user_id="b")
        with self.assertRaises(PermissionError):
            MemoryBook(foreign, project="team", owner="a").read("place")
        owner.share("b", enabled=False)
        with self.assertRaises(PermissionError):
            peer.read("place")

    def test_expiry_purge_is_idempotent(self):
        now = [0]
        book = MemoryBook(self.alice, clock=lambda: now[0])
        book.put("place", "east", lifetime=2, consent=True)
        now[0] = 2
        self.assertIsNone(book.read("place"))
        self.assertEqual((book.expire(), book.expire()), (1, 0))
