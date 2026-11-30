"""The engage job: replies under own posts, likes and comments in the feed, limits, dedupe, dry run."""

import importlib
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runner.browser import linkedin_engage  # noqa: E402

POSTER_MODULES = ("runner.poster.engage", "runner.poster.poster", "runner.poster.images", "runner.poster.content",
                  "runner.poster.store")
_modules_patch = None
content = engage = store_module = None


def setUpModule():
    global _modules_patch, content, engage, store_module
    stubs = {}
    if importlib.util.find_spec("requests") is None:
        requests = types.ModuleType("requests")
        requests.RequestException = type("RequestException", (OSError,), {})
        stubs["requests"] = requests
    if importlib.util.find_spec("PIL") is None:
        pil = types.ModuleType("PIL")
        pil.Image = types.ModuleType("PIL.Image")
        stubs.update({"PIL": pil, "PIL.Image": pil.Image})
    _modules_patch = patch.dict(sys.modules, stubs)
    _modules_patch.start()
    for name in POSTER_MODULES:
        sys.modules.pop(name, None)
    content = importlib.import_module("runner.poster.content")
    store_module = importlib.import_module("runner.poster.store")
    engage = importlib.import_module("runner.poster.engage")


def tearDownModule():
    for name in POSTER_MODULES:
        sys.modules.pop(name, None)
    _modules_patch.stop()


SPECIFIC = "You mention a shared retry budget: do you size it per service or per downstream dependency?"


def comment(index, author="Dana Reed", reply=False):
    return {"urn": f"urn:li:comment:(activity:1,{index})", "author": author, "text": f"Question {index} about budgets",
            "reply": reply}


def feed_item(index, author=None, promoted=False, liked=False):
    author = author or f"Author {index}"
    text = f"Post {index} about idempotent consumers and retries"
    return {"author": author, "text": text, "promoted": promoted, "liked": liked, "commentable": True,
            "key": linkedin_engage.fingerprint(author, text)}


class FakeRecorder:
    def __init__(self):
        self.reasons = []

    def capture(self, session, reason):
        self.reasons.append(reason)


class EngageJobTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = store_module.Store(Path(directory.name) / "posts.sqlite3")
        post_id = self.store.save_draft({"topic": "Retries", "format": "story", "text": "My post about retry budgets"})
        self.store.mark_published(post_id, "https://example.invalid/post/1")
        self.log = store_module.EngagementLog(self.store)
        self.recorder = FakeRecorder()
        self.comments = [comment(1), comment(2, author="Owner Name"), comment(3, reply=True)]
        self.items = [feed_item(1), feed_item(2, promoted=True), feed_item(3, liked=True), feed_item(4, author="Owner Name")]
        self.actions = []
        self.reply_decision = {"action": "reply", "text": SPECIFIC}
        self.post_decision = {"action": "comment", "text": SPECIFIC}
        self.check = True
        for target, name, value in (
            (engage.linkedin_engage, "read_comments", lambda session, url: ("Owner Name", list(self.comments))),
            (engage.linkedin_engage, "feed_items", lambda session, limit: list(self.items)[:limit]),
            (engage.linkedin_engage, "reply", self.fake_reply),
            (engage.linkedin_engage, "comment", self.fake_comment),
            (engage.linkedin_engage, "like", self.fake_like),
            (engage.linkedin_engage, "back_to_feed", lambda session: self.actions.append(("back",))),
            (engage.content, "decide_reply", lambda *a: dict(self.reply_decision)),
            (engage.content, "decide_post", lambda *a: dict(self.post_decision)),
            (engage.content, "check_engage_text", lambda *a: self.check),
            (engage, "pause", lambda enabled: None),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_reply(self, session, urn, text, *, dry_run=False):
        self.actions.append(("reply", urn, dry_run))
        return True

    def fake_comment(self, session, author, head, text, *, dry_run=False):
        self.actions.append(("comment", author, dry_run))
        return True

    def fake_like(self, session, author, head, *, dry_run=False):
        self.actions.append(("like", author, dry_run))
        return True

    def replies(self, dry_run=False):
        return engage.answer_comments(object(), self.store, self.log, "key", "", dry_run, self.recorder, False)

    def feed(self, dry_run=False):
        return engage.engage_feed(object(), self.log, "key", "", "Owner Name", dry_run, self.recorder, False)

    def test_only_new_top_level_comments_by_others_are_answered_once(self):
        done = self.replies()
        self.assertEqual([action for action in self.actions], [("reply", comment(1)["urn"], False)])
        self.assertEqual(done[0]["text"], SPECIFIC)
        self.assertTrue(self.log.seen(comment(1)["urn"]))
        self.actions.clear()
        self.replies()
        self.assertEqual(self.actions, [])

    def test_replies_stop_at_the_daily_limit(self):
        self.comments = [comment(index) for index in range(10)]
        self.replies()
        self.assertEqual(len(self.actions), engage.MAX_REPLIES_PER_DAY)
        self.actions.clear()
        self.comments = [comment(index) for index in range(10, 20)]
        self.replies()
        self.assertEqual(self.actions, [])

    def test_a_skipped_or_rejected_reply_is_remembered_and_not_sent(self):
        self.check = False
        done = self.replies()
        self.assertEqual(self.actions, [])
        self.assertEqual(done, [{"kind": "skip", "author": "Dana Reed"}])
        self.assertTrue(self.log.seen(comment(1)["urn"]))

    def test_a_dry_run_records_nothing(self):
        self.replies(dry_run=True)
        self.feed(dry_run=True)
        self.assertEqual(self.actions, [("reply", comment(1)["urn"], True), ("comment", "Author 1", True), ("back",)])
        self.assertFalse(self.log.seen(comment(1)["urn"]))
        self.assertFalse(self.log.seen(feed_item(1)["key"]))

    def test_ads_liked_posts_and_own_posts_are_skipped_and_a_specific_comment_is_sent(self):
        done = self.feed()
        self.assertEqual(self.actions, [("comment", "Author 1", False), ("back",)])
        self.assertEqual(done[0]["kind"], "comment")
        self.assertTrue(self.log.seen(feed_item(1)["key"]))
        self.assertEqual(self.log.count_today("comment"), 1)

    def test_a_comment_that_fails_the_check_becomes_a_like(self):
        self.check = False
        self.feed()
        self.assertEqual(self.actions, [("like", "Author 1", False)])
        self.assertEqual(self.log.count_today("like"), 1)

    def test_comments_and_likes_stop_at_their_daily_limits(self):
        self.items = [feed_item(index) for index in range(30)]
        with patch.object(engage, "FEED_ITEMS", 30):
            self.feed()
        kinds = [action[0] for action in self.actions if action[0] != "back"]
        self.assertEqual(kinds.count("comment"), engage.MAX_COMMENTS_PER_DAY)
        self.assertEqual(kinds.count("like"), engage.MAX_LIKES_PER_DAY)
        self.actions.clear()
        self.items = [feed_item(index) for index in range(30, 40)]
        with patch.object(engage, "FEED_ITEMS", 30):
            self.feed()
        self.assertEqual(self.actions, [])

    def test_a_failed_comment_is_saved_on_the_post_page_then_the_feed_is_reopened(self):
        order = []
        self.recorder.capture = lambda session, reason: order.append(("capture", reason))
        with patch.object(engage.linkedin_engage, "comment", side_effect=linkedin_engage.EngageError("no editor")),                 patch.object(engage.linkedin_engage, "back_to_feed", lambda session: order.append(("back",))):
            done = self.feed()
        self.assertEqual(order, [("capture", "comment-failed"), ("back",)])
        self.assertEqual(done, [])
        self.assertFalse(self.log.seen(feed_item(1)["key"]))

    def test_a_browser_step_that_fails_is_captured_and_the_run_goes_on(self):
        def broken(*args, **kwargs):
            raise linkedin_engage.EngageError("post by Author 1 is no longer in the feed")
        self.items = [feed_item(1), feed_item(5)]
        self.post_decision = {"action": "like", "text": ""}
        with patch.object(engage.linkedin_engage, "like", side_effect=[linkedin_engage.EngageError("gone"), True]):
            done = self.feed()
        self.assertEqual(self.recorder.reasons, ["like-failed"])
        self.assertEqual([item["author"] for item in done], ["Author 5"])
        self.assertIsNotNone(broken)


class ApiStub:
    def __init__(self, answers):
        self.answers = list(answers)
        self.payloads = []

    def __call__(self, api_key, payload):
        self.payloads.append(payload)
        return {"choices": [{"message": {"content": json.dumps(self.answers.pop(0))}, "finish_reason": "stop"}]}


class EngageTextTest(unittest.TestCase):
    def test_generic_praise_links_tags_emoji_and_length_are_refused_locally(self):
        for text in ("Great post!", "I agree, that is useful", "Interesting, thanks for sharing",
                     "See https://example.invalid for more on budgets", "Retry budgets matter #SRE #Azure",
                     "Love the retry budget idea \U0001F680 how big is yours?", "Too short", "x" * 281):
            with self.subTest(text=text):
                self.assertFalse(content.acceptable_text(text))
        self.assertTrue(content.acceptable_text(SPECIFIC))

    def test_the_check_needs_seven_and_uses_only_deepseek_flash(self):
        api = ApiStub([{"score": 8}, {"score": 6}])
        with patch.object(content, "_post", side_effect=api):
            self.assertTrue(content.check_engage_text("key", "context", SPECIFIC))
            self.assertFalse(content.check_engage_text("key", "context", SPECIFIC))
        self.assertEqual({payload["model"] for payload in api.payloads}, {"deepseek-flash"})

    def test_unknown_actions_become_skips(self):
        api = ApiStub([{"action": "repost", "text": "x"}, {"action": "comment", "text": SPECIFIC}])
        with patch.object(content, "_post", side_effect=api):
            self.assertEqual(content.decide_reply("key", "", "post", "Dana", "question")["action"], "skip")
            self.assertEqual(content.decide_post("key", "", "Dana", "post"),
                             {"action": "comment", "text": SPECIFIC})
        self.assertIn("Never generic praise", api.payloads[0]["messages"][0]["content"])


class EngageUnitTest(unittest.TestCase):
    def test_the_engage_unit_wants_the_browser_and_runs_daily_at_a_random_time(self):
        unit = (ROOT / "deploy/systemd/server-runner-engage.service").read_text(encoding="utf-8")
        timer = (ROOT / "deploy/systemd/server-runner-engage.timer").read_text(encoding="utf-8")
        self.assertIn("Wants=network-online.target scout-browser.service", unit)
        self.assertIn("server_runner.py post engage", unit)
        self.assertNotIn("flock", unit)
        self.assertIn("RandomizedDelaySec=7h", timer)
        self.assertIn("Persistent=true", timer)

    def test_the_cli_offers_engage_with_a_dry_run(self):
        poster = importlib.import_module("runner.poster.poster")
        calls = []
        with patch.object(engage, "run", side_effect=lambda args, **kwargs: calls.append(args)),                 patch.object(poster, "Store"), patch.object(poster.content, "read_api_key", return_value="key"),                 patch.object(poster, "load_style", return_value=""):
            poster.main(["engage", "--dry-run"])
        self.assertTrue(calls[0].dry_run)


if __name__ == "__main__":
    unittest.main()
