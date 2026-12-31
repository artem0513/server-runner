import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.scout import candidates, scout_harvest, search_profile  # noqa: E402

ANSWER = {
    "queries": ["technical recruiter Java Poland", "talent acquisition Kotlin remote", "x" * 200],
    "stack": {"Java": 3, "kotlin": 3, "spring": 2, "kafka": 1, "bad": 7},
    "harvest_terms": ["Java", "Kotlin", "Spring"],
    "locations": ["Poland", "remote Europe"],
    "pitches": ["I am a Senior Java engineer building Spring services, open to remote roles.",
                "I build Kotlin and Java backends with Kafka, looking for a remote team.",
                "I have a {placeholder} here.",
                "See my site https://example.test for more about my Java work.",
                "Write to me at someone@example.test about Java roles."],
}


def reply(document, finish="stop"):
    return {"choices": [{"finish_reason": finish, "message": {"content": json.dumps(document)}}]}


class Isolated(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.derived = self.root / "derived"
        self.key = self.root / "key"
        self.key.write_text("sk-test", encoding="utf-8")
        missing = str(self.root / "missing.txt")
        environment = {name: missing for name in (
            "SERVER_RUNNER_SCOUT_NOTES", "SERVER_RUNNER_SCOUT_STACK", "SERVER_RUNNER_SCOUT_QUERIES",
            "SERVER_RUNNER_SCOUT_EXCLUSIONS", "SERVER_RUNNER_SCOUT_PITCHES", "SERVER_RUNNER_SCOUT_HARVEST",
            "SERVER_RUNNER_SCOUT_LOCATIONS", "SERVER_RUNNER_SCOUT_RECRUITERS")}
        environment["SERVER_RUNNER_SCOUT_DERIVED"] = str(self.derived)
        patcher = patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)


class SearchProfileTest(Isolated):
    def ensure(self, answer=ANSWER, profile="Senior Java engineer, Kotlin, Spring, Poland, remote"):
        with patch.object(search_profile, "request_json", return_value=reply(answer)) as call:
            status = search_profile.ensure(profile, self.key, self.derived)
        return status, call

    def test_without_queries_txt_the_search_follows_the_profile(self):
        status, call = self.ensure()
        self.assertEqual(status, "derived")
        self.assertEqual(call.call_args.args[2]["model"], "deepseek-flash")
        self.assertEqual(candidates.search_queries(), ["technical recruiter Java Poland",
                                                       "talent acquisition Kotlin remote"])
        self.assertEqual(candidates.stack_terms(), {"java": 3, "kotlin": 3, "spring": 2, "kafka": 1})
        self.assertNotIn(".net", " ".join(candidates.search_queries()).casefold())
        harvest = scout_harvest.recruiter_queries()
        self.assertEqual(len(harvest), 6)
        self.assertTrue(all(any(term in query for query in harvest) for term in ("Java", "Kotlin", "Spring")))
        self.assertFalse([query for query in harvest if ".NET" in query or "Ukraine" in query])
        self.assertTrue(all("Poland" in query or "remote Europe" in query for query in harvest))

    def test_notes_use_the_derived_pitches_and_stay_varied(self):
        self.ensure()
        notes = candidates.composed_notes()
        self.assertGreaterEqual(len(notes), 2 * len(candidates.NOTE_GREETINGS) * len(candidates.NOTE_CLOSINGS))
        self.assertTrue(all(".NET" not in note for note in notes))
        self.assertTrue(all(len(note.replace("{name}", "Maximilian")) <= candidates.NOTE_LIMIT for note in notes))
        for unsafe in ("placeholder", "http", "@"):
            self.assertTrue(all(unsafe not in note for note in notes), unsafe)

    def test_an_unchanged_profile_is_not_derived_again(self):
        self.ensure()
        status, call = self.ensure()
        self.assertEqual(status, "cached")
        call.assert_not_called()

    def test_a_changed_profile_is_derived_again(self):
        self.ensure()
        status, call = self.ensure(profile="Senior Go engineer")
        self.assertEqual(status, "derived")
        call.assert_called_once()

    def own_files(self, **texts):
        for name, text in texts.items():
            path = self.root / f"{name}.txt"
            path.write_text(text + "\n", encoding="utf-8")
            os.environ[f"SERVER_RUNNER_SCOUT_{name.upper()}"] = str(path)

    def test_own_files_for_the_whole_search_skip_the_derivation(self):
        self.own_files(queries="IT recruiter Rust", stack="3 rust", harvest="Rust", locations="Norway remote")
        self.assertEqual(self.ensure()[0], "derived")
        shutil.rmtree(self.derived)
        self.own_files(notes="Hi {name}, I write Rust.")
        status, call = self.ensure()
        self.assertEqual(status, "configured")
        call.assert_not_called()
        self.assertFalse(self.derived.exists())
        self.assertEqual(candidates.search_queries(), ["IT recruiter Rust"])
        self.assertTrue(all("Rust Norway" in query for query in scout_harvest.recruiter_queries()))

    def test_what_own_files_leave_open_follows_the_profile(self):
        self.own_files(queries="IT recruiter Rust", stack="3 rust")
        self.assertEqual(self.ensure()[0], "derived")
        self.assertEqual((candidates.search_queries(), candidates.stack_terms()), (["IT recruiter Rust"], {"rust": 3}))
        self.assertTrue(all("Poland" in query or "remote Europe" in query for query in scout_harvest.recruiter_queries()))

    def test_each_derived_file_that_is_gone_is_derived_again(self):
        for name in candidates.DERIVED_FILES:
            with self.subTest(name=name):
                self.ensure()
                (self.derived / name).unlink()
                self.assertEqual(self.ensure()[0], "derived")
                self.assertTrue((self.derived / name).is_file())

    def test_without_own_files_nothing_of_another_profession_is_searched(self):
        self.assertEqual(scout_harvest.recruiter_queries(), [])
        self.assertEqual((candidates.search_queries(), candidates.stack_terms()), ([], {}))

    def test_a_failed_derivation_names_the_files_to_write(self):
        self.own_files(queries="IT recruiter Rust", stack="3 rust")
        with self.assertRaisesRegex(RuntimeError, "write harvest.txt, locations.txt, pitches.txt in"):
            self.ensure(answer=dict(ANSWER, locations=[]))

    def test_a_config_file_wins_over_a_derived_one(self):
        self.ensure()
        stack = self.root / "stack.txt"
        stack.write_text("3 rust\n", encoding="utf-8")
        with patch.dict(os.environ, {"SERVER_RUNNER_SCOUT_STACK": str(stack)}):
            self.assertEqual(candidates.stack_terms(), {"rust": 3})

    def test_failure_without_earlier_settings_refuses_instead_of_the_authors_queries(self):
        with patch.object(search_profile, "request_json", side_effect=RuntimeError("DeepSeek HTTP 401.")):
            with self.assertRaisesRegex(RuntimeError, "queries.txt"):
                search_profile.ensure("profile", self.key, self.derived)
        self.assertFalse((self.derived / "queries.txt").exists())

    def test_failure_keeps_earlier_settings(self):
        self.ensure()
        with patch.object(search_profile, "request_json", side_effect=RuntimeError("timeout")), \
                contextlib.redirect_stderr(io.StringIO()):
            status = search_profile.ensure("a new profile", self.key, self.derived)
        self.assertEqual(status, "cached")
        self.assertEqual(candidates.search_queries()[0], "technical recruiter Java Poland")

    def test_an_answer_without_queries_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "queries.txt"):
            self.ensure(answer={"queries": [], "stack": {"java": 3}})

    def test_an_unfinished_answer_is_rejected(self):
        with patch.object(search_profile, "request_json", return_value=reply(ANSWER, finish="length")):
            with self.assertRaises(RuntimeError):
                search_profile.ensure("profile", self.key, self.derived)

    def test_a_weak_answer_never_falls_back_to_the_authors_built_ins(self):
        for part, value in (("pitches", ["only one usable pitch about Java."]), ("harvest_terms", []),
                            ("locations", []), ("stack", {})):
            with self.subTest(part=part):
                with self.assertRaisesRegex(RuntimeError, "queries.txt"):
                    self.ensure(answer=dict(ANSWER, **{part: value}))
                self.assertFalse((self.derived / "pitches.txt").exists())

    def test_a_weak_answer_after_a_profile_edit_keeps_the_earlier_files(self):
        self.ensure()
        with contextlib.redirect_stderr(io.StringIO()):
            status, _ = self.ensure(answer=dict(ANSWER, pitches=[]), profile="edited profile")
        self.assertEqual(status, "cached")
        self.assertTrue((self.derived / "pitches.txt").exists())


class CliTest(Isolated):
    def invite(self, **ensure):
        import server_runner
        profile = self.root / "profile.md"
        profile.write_text("Senior Java engineer", encoding="utf-8")
        argv = ["scout", "--db", str(self.root / "db" / "scout.sqlite3"), "invite", "--profile", str(profile),
                "--deepseek-key-file", str(self.key)]
        seen = {}

        def fake_run(*args, **kwargs):
            seen["derived"] = os.environ.get("SERVER_RUNNER_SCOUT_DERIVED")
            seen["queries"] = candidates.search_queries()
            return {"status": "ok", "sent": 0}
        with patch.dict(os.environ, {}), patch.object(search_profile, "request_json", **ensure) as call,                 patch("runner.scout.cli.run_invites", side_effect=fake_run) as run_call,                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            os.environ.pop("SERVER_RUNNER_SCOUT_DERIVED")
            try:
                code = server_runner.main(argv)
            except SystemExit as exit_:
                code = exit_.code
            left = os.environ.get("SERVER_RUNNER_SCOUT_DERIVED")
        return code, call, run_call, seen, left

    def test_the_invite_run_searches_by_settings_derived_next_to_the_database(self):
        code, call, _, seen, left = self.invite(return_value=reply(ANSWER))
        self.assertEqual(code, 0)
        self.assertEqual(seen["derived"], str(self.root / "db" / "derived"))
        self.assertEqual(seen["queries"][0], "technical recruiter Java Poland")
        self.assertEqual(call.call_args.args[1], "sk-test")
        self.assertIsNone(left)

    def test_no_invitations_when_the_search_cannot_follow_the_profile(self):
        code, _, run_call, _, left = self.invite(side_effect=RuntimeError("DeepSeek HTTP 402."))
        self.assertNotEqual(code, 0)
        run_call.assert_not_called()
        self.assertIsNone(left)

    def test_the_invite_unit_passes_the_deepseek_key(self):
        root = Path(__file__).resolve().parents[1]
        unit = (root / "deploy" / "systemd" / "server-runner-invite.service").read_text(encoding="utf-8")
        self.assertIn("LoadCredential=deepseek-api-key:/etc/server-runner/deepseek-api-key", unit)
        self.assertIn("--deepseek-key-file %d/deepseek-api-key", unit)


if __name__ == "__main__":
    unittest.main()
