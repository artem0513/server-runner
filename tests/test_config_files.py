import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scout_linkedin  # noqa: E402


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.saved = {}
        for name in ("RECRUITER_SCOUT_NOTES", "RECRUITER_SCOUT_QUERIES"):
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
        os.environ["RECRUITER_SCOUT_NOTES"] = str(path)
        self.assertEqual(scout_linkedin.note_variants("ai"), ("Hi {name}, short note one.",
                                                              "Hi {name}, short note two."))
        self.assertIn(scout_linkedin.build_note({"name": "Denys"}),
                      ("Hi Denys, short note one.", "Hi Denys, short note two."))

    def test_missing_notes_file_keeps_builtin_variants(self):
        os.environ["RECRUITER_SCOUT_NOTES"] = str(self.root / "missing.txt")
        self.assertIn("RAG", " ".join(scout_linkedin.note_variants("ai")))

    def test_queries_file_overrides_the_plan(self):
        path = self.root / "queries.txt"
        path.write_text("# queries\nIT recruiter Python Ukraine\ntechnical recruiter Go Poland\n", encoding="utf-8")
        os.environ["RECRUITER_SCOUT_QUERIES"] = str(path)
        self.assertEqual(scout_linkedin.search_queries("", 10),
                         ["IT recruiter Python Ukraine", "technical recruiter Go Poland"])

    def test_missing_queries_file_keeps_the_plan(self):
        os.environ["RECRUITER_SCOUT_QUERIES"] = str(self.root / "missing.txt")
        self.assertTrue(scout_linkedin.search_queries("", 3)[0].startswith("IT recruiter .NET"))


if __name__ == "__main__":
    unittest.main()
