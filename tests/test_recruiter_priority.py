import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.scout.candidates import (  # noqa: E402
    COUNTRY_ALIASES, NATIONALITIES, candidate_from_card, country_of, is_recruiter, note_language, parse_card, rank, report_once,
    tier_of,
)


class IsolatedConfig(unittest.TestCase):
    """Keep tests away from the host's /etc/server-runner/scout files."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.saved = {}
        for name in ("SERVER_RUNNER_SCOUT_STACK", "SERVER_RUNNER_SCOUT_EXCLUSIONS", "SERVER_RUNNER_SCOUT_RECRUITERS"):
            self.saved[name] = os.environ.get(name)
            os.environ[name] = str(Path(self.directory.name) / "missing.txt")

    def tearDown(self):
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.directory.cleanup()

    def recruiters(self, text):
        path = Path(self.directory.name) / "recruiters.txt"
        path.write_text(text, encoding="utf-8")
        os.environ["SERVER_RUNNER_SCOUT_RECRUITERS"] = str(path)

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
        for city, country in (("Kraków Metropolitan Area", "Poland"), ("Gdańsk", "Poland"), ("Greater München Area", "Germany"),
                              ("Köln", "Germany"), ("Iași", "Romania"), ("Zürich", "Switzerland"), ("Türkiye", "Turkey"),
                              ("São Paulo e Região", "Brazil"), ("Bogotá", "Colombia"), ("Chișinău", "Moldova"), ("Zagreb", "Croatia"),
                              ("Ljubljana", "Slovenia"), ("Sydney", "Australia")):
            with self.subTest(city=city):
                self.assertEqual(country_of(city), country)


class TierTests(IsolatedConfig):
    def setUp(self):
        super().setUp()
        self.recruiters("priority: Ukraine, Ukraine abroad, Philippines, United States\n")

    def test_without_a_file_or_a_priority_everybody_has_the_same_tier(self):
        def tiers():
            return {candidate_from_card({"slug": "x", "text": card})["tier"]
                    for card in (CARD_UA, CARD_UA_ABROAD, CARD_PH, CARD_US, CARD_DE)}
        self.assertEqual(tiers(), {1, 2, 3, 4, 5})
        for text in ("", "priority:\n", "notes: Ukraine uk\n"):
            with self.subTest(text=text):
                self.recruiters(text)
                self.assertEqual(tiers(), {1})
        os.environ["SERVER_RUNNER_SCOUT_RECRUITERS"] = str(Path(self.directory.name) / "missing.txt")
        self.assertEqual(tiers(), {1})

    def test_a_friends_own_countries(self):
        self.recruiters("# mine\nPriority: poland abroad, Poland,  Germany # and nobody else\n")
        self.assertEqual(tier_of("Berlin, Germany", "Polish IT recruiter", ""), 1)
        self.assertEqual(tier_of("London, United Kingdom", "IT recruiter", "hiring for teams in Poland"), 1)
        self.assertEqual(tier_of("Warsaw, Poland", "Polish IT recruiter", ""), 2)
        self.assertEqual(tier_of("Wrocław Metropolitan Area", "IT recruiter", ""), 2)
        self.assertEqual(tier_of("Berlin, Germany", "IT recruiter", ""), 3)
        self.assertEqual(tier_of("Berlin, Germany", "Ukrainian recruiter", "", "Mariia Arakelova"), 3)
        self.assertEqual(tier_of("Kyiv, Ukraine", "IT recruiter", ""), 4)
        self.assertEqual(tier_of("", "Polish IT recruiter", ""), 4)

    def test_an_unknown_country_or_line_is_reported_once_and_the_rest_works(self):
        self.recruiters("priority: Atlantis, Ukraine, , abroad\ncountries: Poland\nPoland\n")
        report_once.cache_clear()
        with contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertEqual([tier_of("Kyiv, Ukraine", "IT recruiter", "") for _ in range(3)], [1, 1, 1])
            self.assertEqual(tier_of("Warsaw, Poland", "IT recruiter", ""), 2)
        self.assertEqual(sorted(line.rpartition(": ")[2] for line in log.getvalue().splitlines()),
                         ["Atlantis", "Poland", "Poland", "abroad"])

    def test_every_country_can_be_named_in_the_file(self):
        self.assertEqual({name: country_of(name) for name in COUNTRY_ALIASES}, {name: name for name in COUNTRY_ALIASES})
        self.assertLessEqual(set(NATIONALITIES), set(COUNTRY_ALIASES))

    def test_location_tiers(self):
        self.assertEqual(tier_of("Kyiv, Ukraine", "IT recruiter", ""), 1)
        self.assertEqual(tier_of("Manila, Philippines", "IT recruiter", ""), 3)
        self.assertEqual(tier_of("Austin, Texas, United States", "Technical Recruiter", ""), 4)

    def test_ukrainian_abroad_is_second_tier(self):
        self.assertEqual(tier_of("Berlin, Germany", "Tech Recruiter", "Ukrainian IT recruiter hiring .NET"), 2)

    def test_ukrainian_name_abroad_counts_as_second_tier(self):
        self.assertEqual(tier_of("Berlin, Germany", "IT Recruitment Specialist", "", "Mariia Arakelova"), 2)
        self.assertEqual(tier_of("Chicago, Illinois, United States", "Senior Tech Recruiter", "", "Uliana Zarusinska"), 2)

    def test_a_ukrainian_flag_abroad_counts_as_second_tier(self):
        self.assertEqual(tier_of("Warsaw, Poland", "Recruitment Lead 🇺🇦", "", "Alina Moroz"), 2)
        self.assertEqual(tier_of("Manila, Philippines", "Recruiter", "", "🇺🇦 Ivan Santos"), 2)

    def test_in_the_philippines_a_first_name_alone_does_not_make_a_ukrainian(self):
        self.assertEqual(tier_of("Manila, Philippines", "IT recruiter", "", "Ivan Santos"), 3)
        self.assertEqual(tier_of("Manila, Philippines", "Ukrainian recruiter", "", "Ivan Santos"), 2)

    def test_other_countries_come_last(self):
        self.assertEqual(tier_of("Munich, Germany", "Senior Recruiter", "automotive", "Klaus Weber"), 5)

    def test_recruiters_are_recognised_in_other_languages(self):
        for headline in ("Rekruterka IT", "Recrutadora de TI", "Reclutador tecnico", "IT-Recruiterin", "Рекрутер"):
            with self.subTest(headline=headline):
                self.assertTrue(is_recruiter(headline))
        self.assertFalse(is_recruiter("Senior engineer"))

    def test_recruiter_filter_rejects_engineers(self):
        card = {"slug": "petro", "text": CARD_NOT_RECRUITER}
        self.assertIsNone(candidate_from_card(card))

    def test_candidate_keeps_stack_score(self):
        candidate = candidate_from_card({"slug": "sofiya", "text": CARD_UA}, terms={".net": 3, "java": 2})
        self.assertEqual((candidate["tier"], candidate["stack"]), (1, 3))
        self.assertEqual(candidate["profile_url"], "https://www.linkedin.com/in/sofiya")

    def test_the_language_of_the_note_sees_the_description_of_the_card(self):
        self.recruiters("notes: Ukraine abroad uk\n")
        for name in ("Olena Koval", "Alina Moroz"):
            candidate = candidate_from_card({"slug": "x", "text": CARD_UA_ABROAD.replace("Olena Koval", name)})
            with self.subTest(name=name):
                self.assertEqual(note_language(candidate), "uk")

    def test_the_flag_of_a_mutual_connection_says_nothing_about_the_person(self):
        self.recruiters("priority: Ukraine abroad\nnotes: Ukraine abroad uk\n")
        card = CARD_DE.replace("Recruiting automotive software engineers", "🇺🇦 Olena Koval and 12 other mutual connections")
        candidate = candidate_from_card({"slug": "x", "text": card})
        self.assertEqual((candidate["tier"], note_language(candidate)), (2, "en"))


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
