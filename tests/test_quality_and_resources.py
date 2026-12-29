"""Post drafts and the critic, choice posts, English-only images, the on-demand browser and lighter invitations."""

import argparse
import contextlib
import importlib
import importlib.util
import io
import json
import random
import re
import shlex
import sys
import tempfile
import types
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runner.browser import linkedin_page, tidy_tabs  # noqa: E402
from runner.scout import scout_linkedin  # noqa: E402
from runner.scout.invite_store import InviteStore  # noqa: E402

POSTER_MODULES = ("runner.poster.poster", "runner.poster.images", "runner.poster.content", "runner.poster.store")
UNITS = ROOT / "deploy" / "systemd"
DESKTOP = ROOT / "deploy" / "scout-browser" / "desktop-session.sh"
JOBS = ("apply-companies", "apply-dou", "collect", "engage", "invite", "metrics", "post", "scout")
_modules_patch = None
content = images = poster = None


def setUpModule():
    global _modules_patch, content, images, poster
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
    images = importlib.import_module("runner.poster.images")
    poster = importlib.import_module("runner.poster.poster")


def tearDownModule():
    for name in POSTER_MODULES:
        sys.modules.pop(name, None)
    _modules_patch.stop()


def answer(text, finish="stop"):
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}]}


def draft(text, queries=("osi model diagram",)):
    return answer(json.dumps({"topic_title": "T", "text": text, "image_query": queries[0], "image_queries": list(queries)}))


POST = ("Most outages I have seen started as a retry storm, not as a crash.\n\n"
        "A client with three retries and no jitter turns one slow dependency into four times the load "
        "exactly when it can least take it. The fix is a retry budget shared by the whole service.\n\n"
        "Where does your team keep the retry policy: in each client, or in one place?")
CHOICE = ("Your service retries a failed call three times. What should it do first?\n\n"
          "A) Retry at once to keep latency low\nB) Add jittered exponential backoff\n"
          "C) Raise the timeout to a minute\nD) Retry forever until it works\n\n"
          "Answer with a letter in the comments, and say why. One of these is what I would ship, "
          "and two of them have taken down a checkout page I know well.")


class ScriptedApi:
    """_post stand-in: drafts in order, then the critic's verdict; records every payload."""

    def __init__(self, drafts, verdict):
        self.queue = list(drafts) + [answer(json.dumps(verdict))]
        self.payloads = []

    def __call__(self, api_key, payload):
        self.payloads.append(payload)
        return self.queue.pop(0)


class DraftAndCriticTest(unittest.TestCase):
    def generate(self, api, fmt="story"):
        with patch.object(content, "_post", side_effect=api):
            return content.generate("key", "dry voice", "Retries", fmt, [], [], "")

    def test_the_critic_picks_the_best_draft_and_only_deepseek_flash_is_used(self):
        api = ScriptedApi([draft(POST + " one"), draft(POST + " two"), draft(POST + " three")],
                          {"scores": [{"draft": 1, "score": 6}, {"draft": 2, "score": 9}, {"draft": 3, "score": 8}], "best": 2})
        result = self.generate(api)
        self.assertTrue(result["text"].endswith("two"))
        self.assertEqual(len(api.payloads), content.DRAFTS + 1)
        self.assertEqual({payload["model"] for payload in api.payloads}, {"deepseek-flash"})
        self.assertTrue(all(payload["reasoning_effort"] == "max" for payload in api.payloads))
        self.assertTrue(all(payload["max_tokens"] >= 12000 for payload in api.payloads))
        critic_prompt = api.payloads[-1]["messages"][0]["content"]
        self.assertIn("Draft 3:", critic_prompt)
        self.assertIn("dry voice", critic_prompt)

    def test_all_drafts_below_the_bar_are_rejected(self):
        api = ScriptedApi([draft(POST)] * 3, {"scores": [{"draft": 1, "score": 5}, {"draft": 2, "score": 6},
                                                           {"draft": 3, "score": 4}]})
        with self.assertRaisesRegex(content.LLMError, "no draft reached 7/10"):
            self.generate(api)

    def test_broken_drafts_are_dropped_and_the_rest_judged(self):
        api = ScriptedApi([answer(""), answer("", finish="length"), draft("too short"), draft(POST)],
                          {"scores": [{"draft": 1, "score": 8}]})
        # The first draft: empty with finish 'stop' gets one retry, which is the second (also empty) answer.
        result = self.generate(api)
        self.assertEqual(result["text"], POST)

    def test_an_empty_answer_is_retried_once_with_a_double_budget(self):
        api = ScriptedApi([answer("", finish="length"), answer("ok")], {})
        with patch.object(content, "_post", side_effect=api):
            self.assertEqual(content.complete("key", {"model": content.MODEL, "max_tokens": 1000}), "ok")
        self.assertEqual([payload["max_tokens"] for payload in api.payloads], [1000, 2000])

    def test_backticks_are_taken_out(self):
        api = ScriptedApi([draft("`" + POST + "`")] * 3, {"scores": [{"draft": 1, "score": 9}]})
        self.assertEqual(self.generate(api)["text"], POST)

    def test_a_choice_post_needs_four_options_on_their_own_lines(self):
        api = ScriptedApi([draft(CHOICE), draft(POST), draft(CHOICE.replace("D) ", "- "))],
                          {"scores": [{"draft": 1, "score": 9}]})
        result = self.generate(api, fmt="choice")
        self.assertEqual(result["text"], CHOICE)
        self.assertEqual(len(api.payloads), 4)

    def test_the_rules_describe_choice_posts_and_english_images(self):
        api = ScriptedApi([draft(CHOICE)] * 3, {"scores": [{"draft": 1, "score": 9}]})
        self.generate(api, fmt="choice")
        self.assertIn(content.FORMAT_RULES["choice"], api.payloads[0]["messages"][1]["content"])
        critic = api.payloads[-1]["messages"][0]["content"]
        self.assertIn(content.FORMAT_RULES["choice"], critic)
        self.assertIn(content.FORMAT_CHECKS, critic)
        self.assertIn("must be English", content.VISION_PROMPT)


class EmptyAnswerElsewhereTest(unittest.TestCase):
    """The image check and the insight note retry an empty answer like the post text does."""

    def vision(self, api):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "image.jpg"
            image.write_bytes(b"\xff\xd8\xff\xd9")
            with patch.object(content, "_post", side_effect=api):
                return content.vision_check("key", image, "OSI model")

    def test_an_empty_vision_answer_is_retried_and_its_verdict_read(self):
        api = ScriptedApi([answer("", finish="length")], {"kind": "explains", "score": 8, "what": "OSI model diagram"})
        self.assertEqual(self.vision(api), (True, "OSI model diagram"))
        self.assertEqual([payload["max_tokens"] for payload in api.payloads],
                         [content.TEXT_MAX_TOKENS, 2 * content.TEXT_MAX_TOKENS])
        self.assertEqual({payload["model"] for payload in api.payloads}, {"deepseek-flash"})

    def test_only_explaining_images_that_score_seven_pass_and_a_meme_never_does(self):
        cases = [
            ({"kind": "explains", "score": 7, "what": "B-tree node split"}, True),
            ({"kind": "meme", "score": 9, "what": "It works on my machine meme"}, False),
            ({"kind": "explains", "score": 6, "what": "Vague flowchart"}, False),
            ({"kind": "decorative", "score": 9, "what": "Aerial view of data center roof"}, False),
            ({"kind": "unrelated", "score": 8, "what": "Arabic OSI diagram"}, False),
            ({"kind": "EXPLAINS", "score": "8", "what": "Upper-case kind and string score"}, True),
            ({"kind": "explains", "what": "No score given"}, False),
            ({"relevant": True, "what": "Old verdict shape"}, False),
        ]
        for verdict, expected in cases:
            with self.subTest(verdict=verdict):
                self.assertEqual(self.vision(ScriptedApi([], verdict))[0], expected)

    def test_the_prompts_ask_for_explaining_images_and_reject_memes_and_server_photos(self):
        for phrase in ('"explains"', '(a meme, cartoon', "data structure", "riddle", "servers", "data centers", "decorative"):
            self.assertIn(phrase, content.VISION_PROMPT)
        self.assertIn("never a meme or a generic photo of servers", content.POST_SCHEMA)

    def test_a_vision_answer_that_stays_empty_rejects_the_image(self):
        api = ScriptedApi([answer(""), answer("")], {})
        self.assertEqual(self.vision(api), (False, "no verdict"))
        self.assertEqual(len(api.payloads), 2)

    def test_an_empty_insight_answer_is_retried(self):
        api = ScriptedApi([answer("", finish="length"), answer("- choice posts get comments")], {})
        posts = [{"format": "story", "topic": f"T{index}", "text": "x",
                  "metrics": {"reactions": 1, "comments": 0}} for index in range(3)]
        with patch.object(content, "_post", side_effect=api):
            self.assertEqual(content.learn("key", posts), "- choice posts get comments")
        self.assertEqual([payload["max_tokens"] for payload in api.payloads], [900, 1800])


class ChoiceShareTest(unittest.TestCase):
    def test_about_a_quarter_of_posts_become_choice_questions_and_a_forced_format_wins(self):
        rng = random.Random(3)
        formats = [poster.vary_format("story", None, rng) for _ in range(2000)]
        share = formats.count("choice") / len(formats)
        self.assertGreater(share, 0.18)
        self.assertLess(share, 0.32)
        self.assertEqual(set(formats), {"story", "choice"})
        self.assertEqual({poster.vary_format("story", "riddle", rng) for _ in range(50)}, {"riddle"})

    def test_more_topics_are_tried_before_a_run_gives_up(self):
        self.assertGreaterEqual(poster.TOPIC_ATTEMPTS, 5)


class VisionOutageTest(unittest.TestCase):
    def test_an_api_outage_is_not_an_image_rejection(self):
        failure = content.APIError("DeepSeek HTTP 503: unavailable")
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "x.jpg"
            image.write_bytes(b"x")
            with patch.object(content, "_post", side_effect=failure):
                with self.assertRaises(content.APIError):
                    content.vision_check("key", image, "OSI model")
            with patch.object(content, "_post", return_value=answer("not json at all")):
                self.assertEqual(content.vision_check("key", image, "OSI model"), (False, "no verdict"))

    def test_an_outage_during_the_image_search_does_not_shelve_the_topic(self):
        stored = []

        class Store:
            def __init__(self, path):
                pass

            def unconfirmed(self):
                return []

            def published_on(self, day):
                return False

            def recent(self, limit=10):
                return []

            published = recent

            def ranked(self, limit=10):
                return []

            def latest_insight(self):
                return ""

            def inspirations(self, *args, **kwargs):
                return []

            def recent_topic_failures(self):
                return set()

            def record_topic_failure(self, topic):
                stored.append(topic)
        failure = content.APIError("DeepSeek HTTP 503: unavailable")
        with patch.object(poster, "Store", Store), \
                patch.object(poster, "load_topics", return_value=[("diagram", "OSI model", "")]), \
                patch.object(poster, "load_style", return_value=""), \
                patch.object(poster, "key_file", return_value=None), \
                patch.object(poster.content, "read_api_key", return_value="key"), \
                patch.object(poster.content, "choose_next", side_effect=content.LLMError("no choice")), \
                patch.object(poster.content, "correct_facts", side_effect=lambda key, text, fmt: text), \
                patch.object(poster.content, "generate", return_value={"text": POST, "topic": "OSI model",
                                                                      "format": "diagram", "image_queries": ["osi"]}), \
                patch.object(poster.images, "find_image", side_effect=failure), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(content.APIError):
                poster.publish(types.SimpleNamespace(topic=None, format=None, dry_run=False))
        self.assertEqual(stored, [])


class TextOutageTest(unittest.TestCase):
    def test_an_outage_while_drafting_stops_generate_with_the_api_error(self):
        with patch.object(content, "_post", side_effect=content.APIError("DeepSeek HTTP 503: unavailable")):
            with self.assertRaises(content.APIError):
                content.generate("key", "", "Retries", "story", [], [], "")

    def test_an_outage_while_drafting_stops_the_run_after_one_topic(self):
        calls = []

        def generate(*args, **kwargs):
            calls.append(args[2])
            raise content.APIError("DeepSeek HTTP 503: unavailable")

        class Store:
            def __init__(self, path):
                pass

            def unconfirmed(self):
                return []

            def published_on(self, day):
                return False

            def recent(self, limit=10):
                return []

            published = recent

            def ranked(self, limit=10):
                return []

            def latest_insight(self):
                return ""

            def inspirations(self, *args, **kwargs):
                return []

            def recent_topic_failures(self):
                return set()
        with patch.object(poster, "Store", Store), \
                patch.object(poster, "load_topics", return_value=[("diagram", f"Topic {i}", "") for i in range(5)]), \
                patch.object(poster, "load_style", return_value=""), \
                patch.object(poster, "key_file", return_value=None), \
                patch.object(poster.content, "read_api_key", return_value="key"), \
                patch.object(poster.content, "choose_next") as choose, \
                patch.object(poster.content, "generate", side_effect=generate), \
                contextlib.redirect_stderr(io.StringIO()):
            for choice in ([[(0, "diagram"), (1, "story")]], content.LLMError("no choice")):
                choose.side_effect = choice
                with self.subTest(choice=choice), self.assertRaises(content.APIError):
                    poster.publish(types.SimpleNamespace(topic=None, format=None, dry_run=False))
        self.assertEqual(len(calls), 2)


class ToastUrlTest(unittest.TestCase):
    def test_a_page_that_does_not_answer_gives_no_url_instead_of_an_error(self):
        from runner.browser import linkedin_ui

        class Broken:
            def evaluate(self, expression, **_):
                raise OSError("socket closed")
        self.assertEqual(linkedin_ui._toast_url(Broken()), "")


class ImageLanguageTest(unittest.TestCase):
    def test_titles_with_a_language_suffix_are_other_languages(self):
        for title in ("OSI Model encapsulation-ar", "File:OSI model (ru).svg", "TCP stack_zh.png", "Modell-de"):
            with self.subTest(title=title):
                self.assertTrue(images.is_other_language(title))
        for title in ("OSI Model encapsulation", "File:Kafka architecture.svg", "Load balancer diagram", "Radar",
                      "Read it", "Kubernetes in Go", "Logging to stdout id"):
            with self.subTest(title=title):
                self.assertFalse(images.is_other_language(title))

    def test_find_image_never_downloads_another_language(self):
        candidates = [{"url": "https://example.invalid/a.png", "title": "OSI Model encapsulation-ar"},
                      {"url": "https://example.invalid/b.png", "title": "OSI Model encapsulation"}]
        downloaded = []

        def download(candidate, destination):
            downloaded.append(candidate["title"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"x")
            return destination

        def normalize(source, destination, max_width=1600):
            destination.write_bytes(b"x")
            return destination
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(images, "commons_candidates", return_value=candidates), \
                patch.object(images, "openverse_candidates", return_value=[]), \
                patch.object(images, "download", side_effect=download), \
                patch.object(images, "normalize", side_effect=normalize), \
                patch.object(images.time, "sleep"):
            found = images.find_image("OSI model", ["osi"], Path(directory), lambda path, topic: (True, "OSI diagram"))
        self.assertEqual(downloaded, ["OSI Model encapsulation"])
        self.assertEqual(found["title"], "OSI Model encapsulation")


class DryRunFailureTest(unittest.TestCase):
    def test_a_failed_dry_run_saves_the_page_and_marks_the_draft_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = types.SimpleNamespace(
                evaluate=lambda expression, **_: ("https://example.invalid/" if "location.href" in expression
                                                  else "<html></html>"),
                screenshot=lambda path: Path(path).write_bytes(b"png"), close=lambda: None)
            picked = {"title": "File:Diagram.png", "path": str(root / "image.jpg"), "source": "Openverse",
                      "license": "CC0"}
            generated = {"text": POST, "topic": "Queues", "format": "story", "image_queries": ["queue diagram"]}
            error = poster.linkedin_ui.PublishError("LinkedIn composer did not open")
            with contextlib.ExitStack() as stack:
                for target, name, value in (
                    (poster, "DB_FILE", root / "posts.sqlite3"),
                    (poster, "IMAGE_DIR", root / "images"),
                    (poster, "DIAGNOSTICS_DIR", root / "diagnostics"),
                    (poster, "load_topics", lambda: [("story", "Queues", "")]),
                    (poster, "load_style", lambda: ""),
                    (poster, "key_file", lambda: None),
                    (poster.content, "read_api_key", lambda path: "key"),
                    (poster.content, "generate", lambda *a, **k: dict(generated)),
                    (poster.content, "correct_facts", lambda key, text, fmt: text),
                    (poster.images, "find_image", lambda *a, **k: dict(picked)),
                    (poster.cdp, "attach", lambda: session),
                    # Never the server's real browser lock: a running job would hold this test (and a deploy).
                    # Nor its real tabs: the suite runs on the server before every deploy.
                    (poster.tidy_tabs, "main", lambda argv=None: 0),
                    (poster, "browser_lock", lambda timeout=None: contextlib.nullcontext()),
                ):
                    stack.enter_context(patch.object(target, name, value))
                stack.enter_context(patch.object(poster.linkedin_ui, "prepare", side_effect=error))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                with self.assertRaises(poster.linkedin_ui.PublishError):
                    poster.publish(argparse.Namespace(topic=None, format="story", dry_run=True))
            self.assertEqual(poster.Store(root / "posts.sqlite3").recent()[0]["status"], "failed")
            self.assertEqual(len(list((root / "diagnostics").glob("*publish-failed.txt"))), 1)


def unit(name):
    values = {}
    for line in (UNITS / name).read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith(("#", "[")):
            key, value = line.split("=", 1)
            values.setdefault(key.strip(), []).append(value.strip())
    return values


class BrowserOnDemandTest(unittest.TestCase):
    def test_the_browser_stops_when_no_job_needs_it_and_does_not_start_at_boot(self):
        text = (UNITS / "scout-browser.service").read_text(encoding="utf-8")
        self.assertIn("StopWhenUnneeded=yes", text)
        self.assertNotIn("[Install]", text)

    def test_every_browser_job_pulls_the_browser_in_and_waits_for_it(self):
        for name in ("server-runner-invite.service", "server-runner-post.service", "server-runner-metrics.service"):
            with self.subTest(unit=name):
                values = unit(name)
                self.assertIn("scout-browser.service", " ".join(values.get("Wants", [])))
                self.assertIn("scout-browser.service", " ".join(values.get("After", [])))
                if name != "server-runner-post.service":
                    self.assertTrue(any("tidy-tabs" in line for line in values.get("ExecStartPre", [])))
        self.assertFalse(any("sleep" in line for line in unit("server-runner-invite.service")["ExecStartPre"]))
        # Publishing waits for the lock in code (up to PUBLISH_LOCK_WAIT_SECONDS), so no flock step may
        # stand before it that can fail the job: only the short fresh-browser step, whose failure is ignored.
        for line in unit("server-runner-post.service").get("ExecStartPre", []):
            if "flock" in line:
                self.assertTrue(line.startswith("-+") or line.startswith("+-"), line)
                self.assertIn("-w 120 ", line)
        source = (ROOT / "runner" / "poster" / "poster.py").read_text(encoding="utf-8")
        self.assertLess(source.index("tidy_tabs.main([])"), source.index("    session = cdp.attach()\n    try:\n        # The draft"))

    def test_the_login_unit_keeps_the_browser_up_for_a_bounded_time(self):
        values = unit("scout-browser-login.service")
        self.assertEqual(values["Wants"], ["scout-browser.service"])
        self.assertEqual(values["ExecStart"], ["/usr/bin/sleep 3600"])

    def test_tidy_tabs_waits_for_a_browser_that_is_still_starting(self):
        answers = [OSError("refused"), OSError("refused"), [{"id": "a", "type": "page", "url": "https://www.linkedin.com/feed/"}]]

        def pages():
            value = answers.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        with patch.object(tidy_tabs, "pages", side_effect=pages), patch.object(tidy_tabs.time, "sleep"):
            self.assertEqual(tidy_tabs.wait_for_pages(timeout=60)[0]["id"], "a")
        with patch.object(tidy_tabs, "pages", side_effect=OSError("down")), patch.object(tidy_tabs.time, "sleep"), \
                patch.object(tidy_tabs.time, "monotonic", side_effect=[0, 30, 61]):
            with self.assertRaises(OSError):
                tidy_tabs.wait_for_pages(timeout=60)

    def test_the_desktop_runs_no_demo_and_a_lighter_chrome(self):
        text = DESKTOP.read_text(encoding="utf-8")
        self.assertNotIn("demo-serve", text)
        self.assertNotIn("demo-seed", text)
        self.assertIn("1280x800", text)
        for flag in ("--mute-audio", "--disable-extensions", "--disable-sync", "--disable-component-update"):
            self.assertIn(flag, text)

    def test_the_screen_listens_on_no_network_port(self):
        # x11vnc has no password here: it must serve only its Unix socket, on IPv4 and IPv6 alike.
        text = DESKTOP.read_text(encoding="utf-8")
        start = text.index("\nx11vnc ")
        command = text[start:text.index("&\n", start)]
        for flag in ("-unixsock ", "-rfbport 0 ", "-rfbportv6 -1 ", "-noipv6 "):
            self.assertIn(flag, command)

    def test_chrome_refuses_devtools_connections_opened_by_web_pages(self):
        # A page from another site sends its own Origin header; Chrome refuses those without this flag.
        text = DESKTOP.read_text(encoding="utf-8")
        start = text.index("\ngoogle-chrome-stable ")
        flags = shlex.split(text[start:text.index(" >", start)].replace("\\\n", " "))[1:]
        self.assertFalse([flag for flag in flags if flag.startswith("--remote-allow-origins")])
        self.assertIn("--remote-debugging-port=9222", flags)
        # Two flags without a space between them would make one flag Chrome does not know.
        self.assertFalse([flag for flag in flags if flag.count("--") > 1 and not flag.startswith("--js-flags=")])

    def test_manual_runs_are_told_how_to_get_the_browser(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        manual = readme.index("post publish --dry-run")
        block = readme[readme.rindex("```sh", 0, manual):manual]
        self.assertIn("-p Wants=scout-browser.service -p After=scout-browser.service", block)
        self.assertIn("systemctl start scout-browser-login.service", readme[manual - 1500:manual])
        setup = (ROOT / "deploy" / "setup-new-server.sh").read_text(encoding="utf-8")
        dry_run = setup.index("--dry-run --no-pause")
        self.assertIn("systemctl start scout-browser-login.service", setup[dry_run - 400:dry_run])

    def test_setup_starts_the_login_unit_and_disables_an_old_boot_start(self):
        text = (ROOT / "deploy" / "setup-new-server.sh").read_text(encoding="utf-8")
        self.assertIn('"$SYSTEMCTL" start scout-browser-login.service', text)
        self.assertIn('"$SYSTEMCTL" disable scout-browser.service', text)
        self.assertNotIn("enable --now scout-browser.service", text)

    def test_an_update_drops_an_old_boot_start_of_the_browser(self):
        # tools/deploy.py updates go through the installer only, not through the setup script.
        text = (ROOT / "deploy" / "install-revision.sh").read_text(encoding="utf-8")
        disable = text.index('"$SYSTEMCTL" disable scout-browser.service')
        self.assertLess(text.index('install -m 0644 "$SOURCE"/deploy/systemd/'), disable)
        self.assertLess(disable, text.index('"$SYSTEMCTL" daemon-reload\n'))


class JobIsolationTest(unittest.TestCase):
    def test_every_job_is_isolated_and_capped_in_memory(self):
        for job in JOBS:
            with self.subTest(job=job):
                values = unit(f"server-runner-{job}.service")
                for key, value in (("NoNewPrivileges", "yes"), ("ProtectSystem", "strict"), ("ProtectHome", "yes"),
                                   ("PrivateTmp", "yes"), ("MemoryMax", "2G")):
                    self.assertEqual(values.get(key), [value], key)

    def test_the_job_data_and_the_browser_lock_stay_writable(self):
        # Where the code writes: its default data folders, the databases the units name and the lock.
        data = set()
        for source in (ROOT / "runner").rglob("*.py"):
            data.update(re.findall(r'os\.environ\.get\("\w+_DATA", "([^"]+)"\)', source.read_text(encoding="utf-8")))
        self.assertIn("/var/lib/server-runner", data)
        lock_source = (ROOT / "runner" / "browser" / "lock.py").read_text(encoding="utf-8")
        self.assertIn('Path("/run/lock/linkedin-browser.lock")', lock_source)
        for job in JOBS:
            with self.subTest(job=job):
                values = unit(f"server-runner-{job}.service")
                writable = values["ReadWritePaths"][0].split()
                written = set(data)
                for line in values.get("ExecStart", []):
                    written.update(str(Path(path).parent.as_posix()) for path in re.findall(r"--db (\S+)", line))
                if "scout-browser.service" in " ".join(values.get("Wants", [])):
                    written.add("/run/lock/linkedin-browser.lock")
                for path in written:
                    self.assertTrue(any(path == top or path.startswith(top + "/") for top in writable), path)


class RecordingBrowser:
    def __init__(self):
        self.calls = []

    def call(self, method, params=None, **_):
        self.calls.append((method, params))
        return {}

    def close(self):
        pass


class InviteMediaBlockTest(unittest.TestCase):
    def test_the_invitation_run_blocks_images_video_and_fonts_in_its_own_session(self):
        browser = RecordingBrowser()
        with tempfile.TemporaryDirectory() as directory:
            store = InviteStore(Path(directory) / "invites.sqlite3")
            with patch.object(scout_linkedin.cdp, "attach", return_value=browser), \
                    patch.object(scout_linkedin, "browser_lock", return_value=contextlib.nullcontext()), \
                    patch.object(scout_linkedin, "collect", return_value=[]), \
                    contextlib.redirect_stderr(io.StringIO()):
                scout_linkedin.run(store, "brief", limit=5, pause=False, today=date(2026, 3, 10))
        blocked = [params["urls"] for method, params in browser.calls if method == "Network.setBlockedURLs"]
        self.assertEqual(len(blocked), 1)
        self.assertIn("*.jpg", blocked[0])
        self.assertIn("*.woff2", blocked[0])
        self.assertIn("*.mp4", blocked[0])
        methods = [method for method, _ in browser.calls]
        self.assertLess(methods.index("Network.enable"), methods.index("Network.setBlockedURLs"))
        self.assertEqual(tuple(blocked[0]), linkedin_page.INVITE_BLOCKED_URLS)

    def test_the_poster_does_not_block_images(self):
        source = (ROOT / "runner" / "poster" / "poster.py").read_text(encoding="utf-8")
        self.assertNotIn("setBlockedURLs", source)
        self.assertNotIn("setBlockedURLs", (ROOT / "runner" / "browser" / "linkedin_ui.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
