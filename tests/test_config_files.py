import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.scout import candidates  # noqa: E402


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.saved = {}
        for name in ("SERVER_RUNNER_SCOUT_NOTES", "SERVER_RUNNER_SCOUT_QUERIES", "SERVER_RUNNER_SCOUT_STACK",
                     "SERVER_RUNNER_SCOUT_NOTES_UK", "SERVER_RUNNER_SCOUT_PITCHES"):
            self.saved[name] = os.environ.get(name)

    def tearDown(self):
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.directory.cleanup()

    def test_notes_file_overrides_the_builtin_variants(self):
        path = self.root / "notes.txt"
        path.write_text("# мои тексты\nHi {name}, short note one.\nHi {name}, short note two.\n", encoding="utf-8")
        os.environ["SERVER_RUNNER_SCOUT_NOTES"] = str(path)
        self.assertEqual(candidates.note_variants("ai"), ("Hi {name}, short note one.",
                                                              "Hi {name}, short note two."))
        self.assertIn(candidates.build_note({"name": "Denys"}),
                      ("Hi Denys, short note one.", "Hi Denys, short note two."))

    def test_own_ukrainian_notes_go_to_recruiters_who_read_ukrainian(self):
        os.environ["SERVER_RUNNER_SCOUT_NOTES"] = str(self.root / "missing.txt")
        os.environ["SERVER_RUNNER_SCOUT_PITCHES"] = str(self.root / "missing.txt")
        path = self.root / "notes-uk.txt"
        path.write_text("Вітаю, пані {name}! Мій власний текст.\n", encoding="utf-8")
        os.environ["SERVER_RUNNER_SCOUT_NOTES_UK"] = str(path)
        self.assertEqual(candidates.build_note({"name": "Olena", "tier": 1}), "Вітаю, пані Olena! Мій власний текст.")
        self.assertTrue(candidates.build_note({"name": "Anna", "tier": 5}).startswith(("Hi Anna,", "Hello Anna,", "Anna, hi.")))

    def test_own_english_texts_are_not_replaced_by_the_authors_ukrainian_ones(self):
        os.environ["SERVER_RUNNER_SCOUT_NOTES_UK"] = str(self.root / "missing.txt")
        notes = self.root / "notes.txt"
        notes.write_text("Hi {name}, my own note.\n", encoding="utf-8")
        os.environ["SERVER_RUNNER_SCOUT_NOTES"] = str(notes)
        os.environ["SERVER_RUNNER_SCOUT_PITCHES"] = str(self.root / "missing.txt")
        self.assertEqual(candidates.build_note({"name": "Olena", "tier": 1}), "Hi Olena, my own note.")
        os.environ["SERVER_RUNNER_SCOUT_NOTES"] = str(self.root / "missing.txt")
        pitches = self.root / "pitches.txt"
        pitches.write_text("I build my own kind of things.\n", encoding="utf-8")
        os.environ["SERVER_RUNNER_SCOUT_PITCHES"] = str(pitches)
        self.assertIn("I build my own kind of things.", candidates.build_note({"name": "Olena", "tier": 1}))

    def test_pitches_derived_from_the_profile_also_keep_the_english_notes(self):
        for name in ("SERVER_RUNNER_SCOUT_NOTES", "SERVER_RUNNER_SCOUT_NOTES_UK", "SERVER_RUNNER_SCOUT_PITCHES"):
            os.environ[name] = str(self.root / "missing.txt")
        derived = self.root / "derived"
        derived.mkdir()
        (derived / "pitches.txt").write_text("I run data platforms for logistics.\n", encoding="utf-8")
        saved = os.environ.get("SERVER_RUNNER_SCOUT_DERIVED")
        os.environ["SERVER_RUNNER_SCOUT_DERIVED"] = str(derived)
        try:
            self.assertIn("I run data platforms for logistics.", candidates.build_note({"name": "Olena", "tier": 1}))
        finally:
            if saved is None:
                os.environ.pop("SERVER_RUNNER_SCOUT_DERIVED", None)
            else:
                os.environ["SERVER_RUNNER_SCOUT_DERIVED"] = saved

    def test_missing_notes_file_keeps_builtin_variants(self):
        os.environ["SERVER_RUNNER_SCOUT_NOTES"] = str(self.root / "missing.txt")
        self.assertIn("RAG", " ".join(candidates.note_variants("ai")))

    def test_queries_file_overrides_the_plan(self):
        path = self.root / "queries.txt"
        path.write_text("# queries\nIT recruiter Python Ukraine\ntechnical recruiter Go Poland\n", encoding="utf-8")
        os.environ["SERVER_RUNNER_SCOUT_QUERIES"] = str(path)
        self.assertEqual(candidates.search_queries("", 10),
                         ["IT recruiter Python Ukraine", "technical recruiter Go Poland"])

    def test_missing_queries_file_keeps_the_plan(self):
        os.environ["SERVER_RUNNER_SCOUT_QUERIES"] = str(self.root / "missing.txt")
        self.assertTrue(candidates.search_queries("", 3)[0].startswith("IT recruiter .NET"))

    def test_stack_file_replaces_the_builtin_keywords(self):
        path = self.root / "stack.txt"
        path.write_text("# мой стек\n5 java\n2 spring\n", encoding="utf-8")
        os.environ["SERVER_RUNNER_SCOUT_STACK"] = str(path)
        terms = candidates.stack_terms()
        self.assertEqual(terms, {"java": 5, "spring": 2})
        self.assertEqual(candidates.stack_score("Java Spring Boot", terms), 7)
        self.assertEqual(candidates.stack_score(".NET Azure", terms), 0)

    def test_stack_terms_match_whole_words_only(self):
        path = self.root / "stack.txt"
        path.write_text("3 ai\n", encoding="utf-8")
        os.environ["SERVER_RUNNER_SCOUT_STACK"] = str(path)
        terms = candidates.stack_terms()
        self.assertEqual(candidates.stack_score("AI engineer", terms), 3)
        self.assertEqual(candidates.stack_score("Ukraine recruiter", terms), 0)

    def test_hiring_check_follows_the_stack_file(self):
        path = self.root / "stack.txt"
        path.write_text("4 go\n", encoding="utf-8")
        os.environ["SERVER_RUNNER_SCOUT_STACK"] = str(path)
        terms = candidates.stack_terms()
        self.assertTrue(candidates.is_hiring_for_stack("Hiring Go engineers", terms))
        self.assertFalse(candidates.is_hiring_for_stack("Hiring sales people", terms))


if __name__ == "__main__":
    unittest.main()
