import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.scout.scout_linkedin import (  # noqa: E402
    candidate_from_card, country_of, parse_card, rank, stack_score, tier_of,
)


class IsolatedConfig(unittest.TestCase):
    """Keep tests away from the host's /etc/server-runner/scout files."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.saved = {}
        for name in ("SERVER_RUNNER_SCOUT_STACK", "SERVER_RUNNER_SCOUT_EXCLUSIONS"):
            self.saved[name] = os.environ.get(name)
            os.environ[name] = str(Path(self.directory.name) / "missing.txt")

    def tearDown(self):
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.directory.cleanup()

CARD_UA = """София Дмитриева • 2nd

IT recruiter

Ukraine

Connect

IT recruiter at Recruitment agency in Ukraine since August 2016, with profile summary listing .NET Developer roles in Kiev.

Iryna Rebrova & 26 other mutual connections"""

CARD_UA_ABROAD = """Olena Koval • 2nd

Tech Recruiter at Nordhire

Berlin, Germany

Connect

Ukrainian IT recruiter hiring .NET and Angular engineers for EU clients"""

CARD_PH = """Maria Santos • 3rd

IT Recruiter

Manila, Philippines

Connect

Recruiter hiring cloud engineers for remote contracts"""

CARD_US = """John Smith • 2nd

Technical Recruiter at Acme

Austin, Texas, United States

Connect

Hiring .NET engineers for remote roles in the US"""

CARD_DE = """Klaus Weber • 2nd

Senior Recruiter

Munich, Germany

Connect

Recruiting automotive software engineers"""

CARD_NOT_RECRUITER = """Petro Ivanov • 2nd

Senior .NET Engineer

Kyiv, Ukraine

Connect

Backend developer with Azure experience"""


class ParseTests(IsolatedConfig):
    def test_parses_name_headline_and_location(self):
        parsed = parse_card(CARD_UA)
        self.assertEqual(parsed["name"], "София Дмитриева")
        self.assertEqual(parsed["headline"], "IT recruiter")
        self.assertEqual(parsed["location"], "Ukraine")

    def test_country_detection_handles_cities(self):
        self.assertEqual(country_of("Kyiv, Kyiv City, Ukraine"), "Ukraine")
        self.assertEqual(country_of("Austin, Texas, United States"), "United States")
        self.assertEqual(country_of("Somewhere"), "")


class TierTests(IsolatedConfig):
    def test_location_tiers(self):
        self.assertEqual(tier_of("Kyiv, Ukraine", "IT recruiter", ""), 1)
        self.assertEqual(tier_of("Manila, Philippines", "IT recruiter", ""), 3)
        self.assertEqual(tier_of("Austin, Texas, United States", "Technical Recruiter", ""), 4)

    def test_ukrainian_abroad_is_second_tier(self):
        self.assertEqual(tier_of("Berlin, Germany", "Tech Recruiter", "Ukrainian IT recruiter hiring .NET"), 2)

    def test_ukrainian_name_abroad_counts_as_second_tier(self):
        self.assertEqual(tier_of("Berlin, Germany", "IT Recruitment Specialist", "", "Mariia Arakelova"), 2)
        self.assertEqual(tier_of("Chicago, Illinois, United States", "Senior Tech Recruiter", "", "Uliana Zarusinska"), 2)

    def test_other_countries_come_last(self):
        self.assertEqual(tier_of("Munich, Germany", "Senior Recruiter", "automotive", "Klaus Weber"), 5)

    def test_recruiter_filter_rejects_engineers(self):
        card = {"slug": "petro", "text": CARD_NOT_RECRUITER}
        self.assertIsNone(candidate_from_card(card))

    def test_candidate_keeps_stack_score(self):
        candidate = candidate_from_card({"slug": "sofiya", "text": CARD_UA})
        self.assertEqual(candidate["tier"], 1)
        self.assertGreater(candidate["stack"], 0)
        self.assertEqual(candidate["profile_url"], "https://www.linkedin.com/in/sofiya")

    def test_stack_score_prefers_dotnet_and_ai(self):
        self.assertGreater(stack_score(".NET Azure AI RAG"), stack_score("Java"))
        self.assertGreater(stack_score("angular react typescript"), 0)


class RankTests(IsolatedConfig):
    def test_ukraine_first_then_ukrainians_abroad_then_philippines_then_us(self):
        people = [
            {"name": "US", "tier": 4, "stack": 9},
            {"name": "PH", "tier": 3, "stack": 9},
            {"name": "UA abroad", "tier": 2, "stack": 1},
            {"name": "UA", "tier": 1, "stack": 1},
        ]
        self.assertEqual([person["name"] for person in rank(people)], ["UA", "UA abroad", "PH", "US"])

    def test_stack_match_breaks_ties_inside_a_tier(self):
        people = [
            {"name": "generic", "tier": 1, "stack": 1},
            {"name": "dotnet", "tier": 1, "stack": 7},
        ]
        self.assertEqual([person["name"] for person in rank(people)], ["dotnet", "generic"])


if __name__ == "__main__":
    unittest.main()
