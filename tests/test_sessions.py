import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from arcloom import Profile, Stage
from arcloom.contracts import Decision, Limits, Reply
from arcloom_sessions import Busy, Conflict, SessionStore, Window


class Echo:
    name = "echo@1"

    def __init__(self):
        self.seen = []

    def decide(self, context):
        self.seen.append(context)
        return Decision(Reply("ack " + context.task.request))


class Wait:
    name = "wait@1"

    def step(self, session, stage):
        if stage.name == "start":
            return Stage("finish", session.task.request, wait_for="confirm")
        return Reply(stage.data + "/" + session.event["payload"]["text"])


class SessionTests(unittest.TestCase):
    def test_policy_scope_and_retry_identity(self):
        from dataclasses import replace
        from arcloom.contracts import ContextPlan

        class Scoped:
            name = "scope-v1"

            def validate_session(self, session):
                if session.name != "desk":
                    raise PermissionError("different session")

            def prepare(self, context, *, model, run_id):
                return ContextPlan(context, {})

        profile = replace(self.profile, context_policy=Scoped())
        with self.assertRaises(PermissionError):
            self.store.open("other").bind(profile)
        self.chat.bind(profile).send("hello", request_id="test")
        with self.assertRaises(Conflict):
            self.agent.send("hello", request_id="test")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "sessions.sqlite"
        self.store = self.connect()
        self.chat = self.store.open("desk")
        self.model = Echo()
        self.profile = Profile("chat", self.model)
        self.agent = self.chat.bind(self.profile)

    def connect(self, tenant="lab", user="alice"):
        return SessionStore(self.path, tenant_id=tenant, user_id=user)

    def test_reopen_preserves_pairs_but_model_calls_use_fresh_task_history(self):
        first = self.agent.send("one", request_id="a")
        reopened = self.connect().open("desk")
        second = reopened.bind(self.profile).send("two", request_id="b")
        self.assertNotEqual(first.run_id, second.run_id)
        self.assertEqual(self.model.seen[-1].history, ())
        self.assertEqual([(m.role, m.content) for m in self.model.seen[-1].messages],
                         [("user", "one"), ("assistant", "ack one")])
        self.assertEqual(self.chat.history(after=1), [second])
        self.assertEqual(self.chat.history(limit=1), [first])
        self.assertEqual(self.store.list_sessions()[0]["last_turn"], 2)
        events = []
        self.agent.replay("b", events.append)
        self.assertEqual({e.run_id for e in events}, {second.run_id})
        self.assertFalse(any("ack one" in str(e.details) for e in events))

    def test_summary_and_window_keep_only_complete_pairs(self):
        for index in range(5):
            self.agent.send(str(index))
        self.chat.summarize(2, "first two")
        messages, refs = self.chat.context(Window(max_turns=2))
        self.assertEqual([message.content for message in messages], ["3", "ack 3", "4", "ack 4"])
        self.assertEqual(refs["summary"]["through"], 2)
        self.assertEqual(len(self.chat.context(Window(max_chars=5))[0]), 0)
        self.assertEqual(len(self.chat.context(Window(max_chars=6))[0]), 2)
        self.assertEqual(len(self.chat.context()[0]), 6)
        self.assertEqual(len(self.chat.history()), 5)
        messages, refs = self.chat.context(Window(max_reference_chars=0))
        self.assertEqual((len(messages), refs), (10, {}))

    def test_memory_is_explicit_and_scoped_to_owner_not_thread(self):
        self.store.remember("branch", "East")
        self.store.remember("other", "private")
        self.agent.send("hello")
        self.assertEqual(self.model.seen[-1].references, {})
        other = self.connect().open("another").bind(self.profile, memory_keys=("branch",))
        other.send("hello")
        self.assertEqual(self.model.seen[-1].references, {"session": {"memory": {"branch": "East"}}})
        self.assertEqual(self.model.seen[-1].messages, ())
        for store in (self.connect(user="bob"), self.connect(tenant="other")):
            peer = store.open("desk")
            self.assertEqual(peer.history(), [])
            self.assertEqual(peer.context(memory_keys=("branch",)), ((), {}))
        self.store.remember("branch", "West")
        other.send("again")
        self.assertEqual(self.model.seen[-1].references["session"]["memory"]["branch"], "West")
        self.assertTrue(self.store.forget("branch"))
        other.send("again")
        self.assertEqual(self.model.seen[-1].references, {})

    def test_fork_only_copies_prefix_and_never_owns_the_parent_wait(self):
        self.agent.send("first")
        waiting = self.chat.bind(Profile("review", strategy=Wait()), signals=("confirm",))
        waiting.send("pending", task_id="job")
        self.agent.send("later")
        self.chat.summarize(3, "later summary")
        child = self.chat.fork("idea", through=2)
        self.assertEqual(len(child.history()), 2)
        self.assertEqual(child.context()[1], {})
        self.assertEqual(child.pending(), [])
        with self.assertRaises(Conflict):
            child.bind(waiting.profile, signals=("confirm",)).resume("job", "confirm", "yes", request_id="four")
        child.bind(self.profile).send("branch reply")
        self.assertEqual(self.chat.history()[-1].request, "later")
        self.assertEqual(child.history()[-1].request, "branch reply")
        self.assertEqual(self.chat.pending()[0].task_id, "job")

    def test_multiple_pending_tasks_have_independent_wakeups_and_budgets(self):
        profile = Profile("review", strategy=Wait(), limits=Limits(strategy_steps=2))
        agent = self.chat.bind(profile, signals=("confirm", "other"))
        first = agent.send("one", task_id="task-1")
        agent.send("two", task_id="task-2")
        self.agent.send("unrelated")
        chat = self.connect().open("desk")
        self.assertEqual([turn.task_id for turn in chat.pending()], ["task-1", "task-2"])
        agent = chat.bind(profile, signals=("confirm", "other"))
        with self.assertRaises(Conflict):
            agent.resume("task-1", "other", "bad", request_id="invalid")
        done = agent.resume("task-1", "confirm", "ok", request_id="next")
        self.assertEqual((done.answer, done.strategy_steps), ("one/ok", 2))
        self.assertEqual(agent.resume("task-1", "confirm", "ok", request_id="next"), done)
        self.assertEqual([turn.task_id for turn in chat.pending()], ["task-2"])
        trace = []
        agent.replay("task-1", trace.append)
        self.assertEqual({e.run_id for e in trace}, {first.run_id, done.run_id})

    def test_repeated_request_and_outdated_client(self):
        first = self.agent.send("one", request_id="id", expected_turn=0)
        self.assertEqual(self.agent.send("one", request_id="id", expected_turn=0), first)
        with self.assertRaises(Conflict):
            self.agent.send("changed", request_id="id")
        with self.assertRaises(Conflict):
            self.agent.send("two", expected_turn=0)
        self.assertEqual(len(self.model.seen), 1)

    def test_concurrent_writer_cannot_overtake_an_unfinished_request(self):
        started, release = Event(), Event()

        class Slow:
            name = "slow"

            def decide(self, context):
                started.set()
                release.wait(10)
                return Decision(Reply("ready"))

        agent = self.chat.bind(Profile("slow", Slow()))
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(agent.send, "one", request_id="a")
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaises(Busy):
                    self.agent.send("two")
                with self.assertRaises(Busy):
                    agent.send("one", request_id="a")
            finally:
                release.set()
            self.assertEqual(pending.result().answer, "ready")
        self.assertEqual(len(self.chat.history()), 1)

    def test_reservation_survives_a_restart_before_enqueue(self):
        with patch("arcloom_sessions.agent.Store.submit", side_effect=RuntimeError("interrupt")):
            with self.assertRaises(RuntimeError):
                self.agent.send("one", request_id="id")
        reopened = self.connect().open("desk")
        self.assertEqual(reopened.pending()[0].request_id, "id")
        self.assertEqual(reopened.bind(self.profile).retry("id").answer, "ack one")
        self.assertEqual(len(self.chat.history()), 1)

    def test_search_and_recover_with_the_original_selection(self):
        self.store.remember("pickup", "East")
        agent = self.chat.bind(self.profile, memory_keys=("pickup",))
        with patch("arcloom_sessions.agent.Store.submit", side_effect=RuntimeError("disconnect")):
            with self.assertRaises(RuntimeError):
                agent.send("original", request_id="one")
        self.store.remember("pickup", "West")
        result = agent.retry("one")
        self.assertEqual(self.model.seen[-1].references["session"]["memory"]["pickup"], "East")
        agent.send("other", request_id="two")
        self.assertEqual(self.chat.history(contains="original"), [result])
        self.assertEqual(self.model.seen[-1].references["session"]["memory"]["pickup"], "West")

    def test_incompatible_resume_does_not_block_other_turns(self):
        profile = Profile("review", strategy=Wait())
        agent = self.chat.bind(profile, signals=("confirm",))
        agent.send("one", task_id="job")
        changed = self.chat.bind(profile, signals=("confirm",), version="2")
        with self.assertRaises(Conflict):
            changed.resume("job", "confirm", "yes", request_id="bad")
        self.assertEqual(self.agent.send("two").number, 2)
        self.assertEqual(agent.resume("job", "confirm", "yes", request_id="good").status, "completed")

    def test_resuming_model_sees_the_new_reply_and_the_original_task(self):
        class Confirm:
            name = "confirm"

            def step(self, session, stage):
                if stage.name == "start":
                    return Stage("reply", wait_for="confirm")
                return session.decide()

        agent = self.chat.bind(Profile("confirm", self.model, strategy=Confirm()), signals=("confirm",))
        agent.send("original request", task_id="one")
        agent.resume("one", "confirm", "new decision", request_id="two")
        context = self.model.seen[0]
        self.assertEqual(context.task.request, "original request")
        self.assertEqual(context.references["session"]["continuation"],
                         {"kind": "confirm", "text": "new decision"})
        self.assertEqual(context.history, ())
