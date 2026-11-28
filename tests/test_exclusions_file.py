import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.scout.scout_linkedin import candidate_from_card, excluded_companies, is_excluded_company  # noqa: E402


def card(name, headline, location, summary=""):
    text = f"{name} • 2nd\n\n{headline}\n\n{location}\n\nConnect\n\n{summary}"
    return {"slug": name.lower().replace(" ", "-"), "text": text}


class ExclusionFileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "exclusions.txt"
        self.previous = os.environ.get("SERVER_RUNNER_SCOUT_EXCLUSIONS")
        os.environ["SERVER_RUNNER_SCOUT_EXCLUSIONS"] = str(self.path)

    def tearDown(self):
        if self.previous is None:
            os.environ.pop("SERVER_RUNNER_SCOUT_EXCLUSIONS", None)
        else:
            os.environ["SERVER_RUNNER_SCOUT_EXCLUSIONS"] = self.previous
        self.directory.cleanup()

    def test_missing_file_falls_back_to_the_builtin_empty_list(self):
        self.assertEqual(excluded_companies(), ())
        self.assertFalse(is_excluded_company("Recruiter at Acme"))

    def test_file_replaces_the_builtin_list(self):
        self.path.write_text("# свои компании\nAcme Corp\nGlobex\n", encoding="utf-8")
        self.assertEqual(excluded_companies(), ("acme corp", "globex"))
        self.assertTrue(is_excluded_company("Recruiter at ACME CORP"))
        self.assertFalse(is_excluded_company("Recruiter at Talentuch"))

    def test_empty_file_disables_exclusions(self):
        self.path.write_text("# пусто\n", encoding="utf-8")
        self.assertEqual(excluded_companies(), ())
        self.assertFalse(is_excluded_company("IT Recruiter at Acme"))

    def test_candidate_filter_uses_the_file(self):
        self.path.write_text("acme corp\n", encoding="utf-8")
        self.assertIsNone(candidate_from_card(card("Anna Petrova", "IT Recruiter at Acme Corp", "Kyiv, Ukraine")))
        self.assertIsNotNone(candidate_from_card(card("Olha Kovalenko", "IT Recruiter", "Kyiv, Ukraine",
                                                     "Hiring .NET engineers")))


if __name__ == "__main__":
    unittest.main()
