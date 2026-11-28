import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.scout.scout_linkedin import (  # noqa: E402
    EXCLUDED_COMPANIES, candidate_from_card, excluded_companies, is_excluded_company,
)

COMPANIES = ("acme", "globex", "initech", "umbrella inc", "hooli")


def card(name, headline, location, summary=""):
    text = f"{name} • 2nd\n\n{headline}\n\n{location}\n\nConnect\n\n{summary}"
    return {"slug": name.lower().replace(" ", "-"), "text": text}


class ExcludedCompanyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.previous = os.environ.get("SERVER_RUNNER_SCOUT_EXCLUSIONS")
        os.environ["SERVER_RUNNER_SCOUT_EXCLUSIONS"] = str(Path(self.directory.name) / "missing.txt")

    def tearDown(self):
        if self.previous is None:
            os.environ.pop("SERVER_RUNNER_SCOUT_EXCLUSIONS", None)
        else:
            os.environ["SERVER_RUNNER_SCOUT_EXCLUSIONS"] = self.previous
        self.directory.cleanup()

    def test_each_listed_company_is_detected(self):
        for company in ("Acme", "Globex Ltd", "Initech", "Umbrella Inc", "Hooli"):
            with self.subTest(company=company):
                self.assertTrue(is_excluded_company(f"IT Recruiter at {company}", COMPANIES))

    def test_company_spellings_without_spaces(self):
        self.assertTrue(is_excluded_company("Recruiter at UmbrellaInc", COMPANIES))
        self.assertTrue(is_excluded_company("Talent Partner at Acme Anywhere", COMPANIES))

    def test_other_companies_pass(self):
        self.assertFalse(is_excluded_company("IT Recruiter at Talentuch", COMPANIES))
        self.assertFalse(is_excluded_company("Recruiter at N-iX", COMPANIES))

    def test_candidates_from_excluded_companies_are_dropped(self):
        self.assertIsNone(candidate_from_card(
            card("Anna Petrova", "IT Recruiter at Acme", "Kyiv, Ukraine"), COMPANIES))
        self.assertIsNone(candidate_from_card(
            card("Ivan Kozak", "Tech Recruiter", "Lviv, Ukraine", "Recruiter at Globex since 2021"), COMPANIES))
        self.assertIsNotNone(candidate_from_card(
            card("Olena Kovalenko", "IT Recruiter", "Kyiv, Ukraine", "Hiring .NET engineers"), COMPANIES))

    def test_builtin_list_is_empty_so_a_fresh_install_writes_to_everyone(self):
        self.assertEqual(EXCLUDED_COMPANIES, ())
        self.assertEqual(excluded_companies(), ())


if __name__ == "__main__":
    unittest.main()
