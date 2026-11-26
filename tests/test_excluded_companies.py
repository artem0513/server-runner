import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scout_linkedin import EXCLUDED_COMPANIES, candidate_from_card, is_excluded_company  # noqa: E402


def card(name, headline, location, summary=""):
    text = f"{name} • 2nd\n\n{headline}\n\n{location}\n\nConnect\n\n{summary}"
    return {"slug": name.lower().replace(" ", "-"), "text": text}


class ExcludedCompanyTests(unittest.TestCase):
    def test_each_listed_company_is_detected(self):
        for company in ("Avenga", "EPAM Systems", "3Shape", "Nucleus", "Team International"):
            with self.subTest(company=company):
                self.assertTrue(is_excluded_company(f"IT Recruiter at {company}"))

    def test_company_spellings_without_spaces(self):
        self.assertTrue(is_excluded_company("Recruiter at TeamInternational"))
        self.assertTrue(is_excluded_company("Talent Partner at EPAM Anywhere"))

    def test_other_companies_pass(self):
        self.assertFalse(is_excluded_company("IT Recruiter at Talentuch"))
        self.assertFalse(is_excluded_company("Recruiter at N-iX"))

    def test_candidates_from_excluded_companies_are_dropped(self):
        self.assertIsNone(candidate_from_card(card("Anna Petrova", "IT Recruiter at EPAM", "Kyiv, Ukraine")))
        self.assertIsNone(candidate_from_card(card("Ivan Kozak", "Tech Recruiter", "Lviv, Ukraine",
                                                  "Recruiter at Avenga since 2021")))
        self.assertIsNotNone(candidate_from_card(card("Olena Kovalenko", "IT Recruiter", "Kyiv, Ukraine",
                                                      "Hiring .NET engineers")))

    def test_list_is_shared_with_documentation(self):
        self.assertIn("epam", EXCLUDED_COMPANIES)


if __name__ == "__main__":
    unittest.main()
