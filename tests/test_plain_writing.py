"""The plain-writing rules every bot text follows, and the local check that enforces them."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runner.poster import plain  # noqa: E402

PLAIN = ("Our queue retried every failed message at once. The broker fell over twice in a week. "
         "We added a backoff with jitter and the alerts stopped. What does your retry policy look like?")


class TellTest(unittest.TestCase):
    def test_plain_text_passes(self):
        self.assertEqual(plain.tell(PLAIN), "")

    def test_dashes_and_semicolons_are_caught(self):
        for text in ("The cache helps — until it does not.", "Fast – and cheap.",
                     "It works -- mostly.", "It works; mostly.", "3–5 retries."):
            self.assertTrue(plain.tell(text), text)

    def test_a_hyphen_inside_a_word_or_a_range_is_fine(self):
        self.assertEqual(plain.tell("A long-running job ran from 2019 - 2023 on a self-hosted runner."), "")

    def test_stock_words_and_staged_phrases_are_caught(self):
        for text in ("We leverage Kafka.", "A robust design.", "Let's delve into it.", "A seamless setup.",
                     "It's not just a cache, but a contract.", "It's not a bug, it's a feature.",
                     "Here's the thing: retries hurt.", "Let that sink in.", "I hope this helps.",
                     "This is a game-changer.", "It’s not a bug, it’s a feature.",
                     "Here’s the thing: retries hurt.", "Let’s dive in.",
                     "This is not a cache problem, but a contract problem.", "It is not the cache, it is the TTL.",
                     "Not because it is slow, but because it lies.", "It isn’t about speed. It’s about trust.",
                     "We utilize queues.", "At its core, it is a queue."):
            self.assertIn("stock phrase", plain.tell(text), text)

    def test_ordinary_uses_of_not_and_but_pass(self):
        self.assertEqual(plain.tell("It did not crash. But the latency doubled."), "")

    def test_the_rules_ban_what_the_check_catches(self):
        for word in ("leverage", "utilize", "delve", "robust", "seamless", "groundbreaking", "world-class",
                     "at its core", "to be clear", "en dashes", "number ranges", "semicolons", "not X but Y"):
            self.assertIn(word, plain.RULES)


class UseTest(unittest.TestCase):
    """Posts, comments and letters all go through the same check."""

    @classmethod
    def setUpClass(cls):
        import importlib
        import importlib.util
        import types
        from unittest.mock import patch
        stubs = {}
        if importlib.util.find_spec("requests") is None:
            requests = types.ModuleType("requests")
            requests.RequestException = type("RequestException", (OSError,), {})
            stubs["requests"] = requests
        cls.modules = patch.dict(sys.modules, stubs)
        cls.modules.start()
        for name in ("runner.poster.content", "runner.apply.match"):
            sys.modules.pop(name, None)
        cls.content = importlib.import_module("runner.poster.content")
        cls.match = importlib.import_module("runner.apply.match")

    @classmethod
    def tearDownClass(cls):
        for name in ("runner.poster.content", "runner.apply.match"):
            sys.modules.pop(name, None)
        cls.modules.stop()

    def test_a_post_draft_with_a_tell_is_rejected(self):
        from unittest.mock import patch
        text = PLAIN.replace("The broker", "Retries are crucial. The broker") * 3
        answer = '{"text": "%s", "image_query": "retry backoff diagram"}' % text
        with patch.object(self.content, "complete", return_value=answer):
            with self.assertRaisesRegex(self.content.LLMError, "machine-written"):
                self.content._draft("key", "prompt", "story")

    def test_a_comment_with_a_tell_is_not_posted(self):
        self.assertTrue(self.content.acceptable_text("The jitter detail matters here, how big was your window?"))
        self.assertFalse(self.content.acceptable_text("The jitter detail is crucial here, how big was your window?"))

    def test_a_letter_with_a_tell_is_rejected(self):
        letter = ("I lead .NET work on a logistics platform on Azure. I leverage Azure Functions and Service Bus "
                  "every day. Your role asks for the same stack and the same kind of event-driven services, "
                  "so I would like to bring that experience to your team and your product.")
        self.assertIn("machine-written", self.match.letter_problem(letter))

    def test_a_reworked_post_with_a_tell_is_rejected(self):
        import importlib
        inspire = importlib.import_module("runner.poster.inspire")
        text = PLAIN.replace("The broker", "Retries are crucial. The broker") * 2
        self.assertIn("machine-written", inspire.local_problem(text, "an unrelated original text"))

    def test_a_machine_like_reply_is_not_recorded_so_the_next_run_writes_it_again(self):
        import contextlib
        import importlib
        import io
        from unittest.mock import patch
        sys.modules.pop("runner.poster.engage", None)
        engage = importlib.import_module("runner.poster.engage")

        class Log:
            def count_today(self, kind):
                return 0
        comment = {"urn": "c1", "author": "Ann", "post_text": "post", "text": "How big was the window?",
                   "post_url": "https://example.invalid/p"}
        reply = {"action": "reply", "text": "A crucial detail: the window was ten seconds."}
        with patch.object(engage.content, "decide_reply", return_value=reply), \
                patch.object(engage.content, "check_engage_text", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            steps = engage.plan([comment], [], Log(), "key", "style")
        self.assertEqual(steps, [])
        sys.modules.pop("runner.poster.engage", None)

    def test_every_prompt_carries_the_rules(self):
        self.assertIn(plain.RULES, self.content.RULES)
        self.assertIn(plain.RULES, self.content.ENGAGE_RULES)
        self.assertIn("not X but Y", self.match.JUDGE_PROMPT.format(
            profile="", resume="", answers="", vacancy="", letter_max=900, plain_rules=plain.RULES))


if __name__ == "__main__":
    unittest.main()
