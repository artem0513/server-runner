import contextlib
import io
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.scout.candidates import (  # noqa: E402
    NOTE_LIMIT, build_note, is_hiring_for_stack, report_once,
)


def person(name="Olena Kovalenko", location=""):
    return {"name": name, "location": location}


class IsolatedConfig(unittest.TestCase):
    """Keep tests away from the host's /etc/server-runner/scout files."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.saved = {}
        for name in ("SERVER_RUNNER_SCOUT_NOTES", "SERVER_RUNNER_SCOUT_STACK", "SERVER_RUNNER_SCOUT_QUERIES",
                     "SERVER_RUNNER_SCOUT_EXCLUSIONS", "SERVER_RUNNER_SCOUT_NOTES_UK", "SERVER_RUNNER_SCOUT_PITCHES",
                     "SERVER_RUNNER_SCOUT_NOTES_PL", "SERVER_RUNNER_SCOUT_RECRUITERS"):
            self.saved[name] = os.environ.get(name)
            os.environ[name] = str(Path(self.directory.name) / "missing.txt")

    def tearDown(self):
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.directory.cleanup()

    def config(self, name, text):
        path = Path(self.directory.name) / name
        path.write_text(text, encoding="utf-8")
        os.environ[f"SERVER_RUNNER_SCOUT_{path.stem.upper().replace('-', '_')}"] = str(path)


class HiringSignalTests(IsolatedConfig):
    TERMS = {".net": 3, "c#": 3, "azure": 2}

    def test_hiring_text_with_stack_counts(self):
        self.assertTrue(is_hiring_for_stack("Hiring .NET engineers for a remote team", self.TERMS))
        self.assertTrue(is_hiring_for_stack("IT Recruiter, looking for C# devs", self.TERMS))
        self.assertTrue(is_hiring_for_stack("We are hiring: Azure data engineers", self.TERMS))

    def test_hiring_without_stack_is_not_enough(self):
        self.assertFalse(is_hiring_for_stack("Hiring sales managers in Kyiv", self.TERMS))
        self.assertFalse(is_hiring_for_stack("Senior .NET engineer with Azure experience", self.TERMS))


class NoteTests(IsolatedConfig):
    def test_note_is_personal_and_within_the_limit(self):
        note = build_note(person("Olena Kovalenko"))
        self.assertTrue(note.startswith(("Hi Olena,", "Hello Olena,", "Hey Olena,")), note)
        self.assertNotIn("{name}", note)
        self.assertLessEqual(len(note), NOTE_LIMIT)

    def test_every_composed_note_fits_and_there_are_many(self):
        from runner.scout.candidates import composed_notes
        notes = composed_notes()
        self.assertGreaterEqual(len(set(notes)), 60)
        for note in notes:
            self.assertLessEqual(len(note.replace("{name}", "Maximilian")), NOTE_LIMIT, note)

    def test_the_built_in_notes_say_nothing_about_the_author(self):
        from runner.scout.candidates import composed_notes
        self.assertIn("Hi {name}, I came across your profile and decided to add you. "
                      "Let's stay in touch, maybe we'll work together some day \U0001F642", composed_notes())
        for note in composed_notes():
            self.assertNotRegex(note, r"\bI'm\b|\.NET|(?i:developer)")
            self.assertTrue(note.endswith(" \U0001F642"), note)

    def test_recently_sent_templates_are_avoided(self):
        from runner.scout.candidates import composed_notes, note_template_of
        variants = composed_notes()
        avoid = set(variants[:-1])
        note = build_note(person("Olena Kovalenko"), avoid=avoid)
        self.assertEqual(note_template_of(note, "Olena Kovalenko"), variants[-1])

    def test_all_templates_used_still_gives_a_note(self):
        from runner.scout.candidates import composed_notes
        note = build_note(person("Olena Kovalenko"), avoid=set(composed_notes()))
        self.assertIn("Olena", note)

    def test_a_country_gets_the_notes_of_its_language_and_the_rest_english_ones(self):
        self.config("recruiters.txt", "notes: Ukraine uk, Poland pl, Spain Spanish, Germany\n")
        self.config("notes-uk.txt", "Вітаю! Додаюся до вас.\n")
        english = ("Hi Olena,", "Hello Olena,", "Hey Olena,")
        report_once.cache_clear()
        with contextlib.redirect_stderr(io.StringIO()) as log:
            for location, start in (("Kyiv, Ukraine", "Вітаю!"), ("Warsaw, Poland", english), ("Madrid, Spain", english),
                                    ("Berlin, Germany", english), ("", english)):
                with self.subTest(location=location):
                    self.assertTrue(build_note(person(location=location)).startswith(start))
            self.assertTrue(build_note({"name": "Olena", "headline": "Recruiter in Kyiv"}).startswith("Вітаю!"))
        self.assertEqual([line.rpartition(": ")[2] for line in log.getvalue().splitlines()], ["Spain Spanish", "Germany"])

    def test_people_from_a_country_living_abroad_get_its_language_when_the_setting_says_so(self):
        self.config("notes-uk.txt", "Вітаю! Додаюся до вас.\n")
        self.config("notes-pl.txt", "Dzień dobry!\n")
        people = {
            "first name": {"name": "Nataliia Demchenko", "headline": "IT Recruiter", "location": "Limassol, Cyprus"},
            "first name in Ukrainian": {"name": "Олена Мороз", "headline": "Recruiter", "location": "Berlin, Germany"},
            "Ukrainian letters": {"name": "Alina Moroz", "headline": "Рекрутерка з України", "location": "Berlin, Germany"},
            "Ukraine in Russian": {"name": "Алина Мороз", "headline": "Рекрутер, Украина", "location": "Berlin, Germany"},
            "flag in the headline": {"name": "Alina Moroz", "headline": "Recruitment Lead 🇩🇪🇺🇦", "location": "Berlin, Germany"},
            "flag in the name": {"name": "🇺🇦 Alina Moroz", "headline": "Recruiter", "location": "Berlin, Germany"},
            "word in the description": {"name": "Alina Moroz", "headline": "Recruiter", "location": "Berlin, Germany",
                                        "summary": "Ukrainian IT recruiter in Berlin"},
        }
        others = {
            "no sign": {"name": "Klaus Weber", "headline": "Recruiter", "location": "Berlin, Germany"},
            "two other flags side by side": {"name": "Anna Weber", "headline": "Recruiter 🇪🇺🇦🇪", "location": "Dubai"},
            "Cyrillic that is not Ukrainian": {"name": "Анна Петрова", "headline": "Рекрутер", "location": "Sofia, Bulgaria"},
            "a letter shared with Kazakh": {"name": "Айгерім Нурланова", "headline": "IT рекрутер", "location": "Almaty, Kazakhstan"},
            "place not known": {"name": "Olha Demchenko", "headline": "Recruiter", "location": ""},
            "a first name in the Philippines": {"name": "Ivan Santos", "headline": "Recruiter", "location": "Manila, Philippines"},
        }
        for setting, abroad_start in (("notes: Ukraine uk\n", "H"), ("notes: Ukraine uk, Ukraine abroad  uk\n", "Вітаю!"),
                                      ("notes: Ukraine uk, Poland abroad pl\n", "H")):
            self.config("recruiters.txt", setting)
            for sign, somebody in people.items():
                with self.subTest(setting=setting, sign=sign):
                    self.assertTrue(build_note(somebody).startswith(abroad_start))
            for sign, somebody in others.items():
                with self.subTest(setting=setting, sign=sign):
                    self.assertTrue(build_note(somebody).startswith("H"))
            self.assertTrue(build_note(person(location="Kyiv, Ukraine")).startswith("Вітаю!"))
        self.config("recruiters.txt", "notes: Ukraine abroad uk\n")
        self.assertTrue(build_note(person(location="Kyiv, Ukraine")).startswith("H"))
        for setting, start in (("Poland pl, Ukraine abroad uk", "Dzień"), ("Ukraine abroad uk, Poland pl", "Вітаю!")):
            self.config("recruiters.txt", f"notes: {setting}\n")
            with self.subTest(setting=setting):
                self.assertTrue(build_note(person(location="Warsaw, Poland")).startswith(start))

    def test_without_the_setting_everybody_gets_english_notes(self):
        self.config("notes-uk.txt", "Вітаю! Додаюся до вас.\n")
        self.assertIn("Olena", build_note(person(location="Kyiv, Ukraine")))

    def test_a_sent_note_in_another_language_is_recognised(self):
        from runner.scout.candidates import note_template_of
        self.config("recruiters.txt", "notes: Poland pl\n")
        self.config("notes-pl.txt", "Witam! Witam {name}.\nWitam!\n")
        self.assertEqual(note_template_of("Witam! Witam Witam.", "Witam Nowak"), "Witam! Witam {name}.")
        self.assertEqual(note_template_of("Witam!", "Witam Nowak"), "Witam!")

    def test_notes_vary_between_people(self):
        generator = random.Random(3)
        notes = {build_note(person("Olena"), rng=generator) for _ in range(20)}
        self.assertGreater(len(notes), 1)

    def test_explicit_template_still_works(self):
        note = build_note(person("Denys"), template="Hi {name}, quick question about remote roles.")
        self.assertEqual(note, "Hi Denys, quick question about remote roles.")


if __name__ == "__main__":
    unittest.main()
