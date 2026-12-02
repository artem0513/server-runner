import os
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.scout.candidates import (  # noqa: E402
    NOTE_LIMIT, build_note, is_hiring_for_stack, note_focus,
)


def person(name="Olena Kovalenko", focus="dotnet"):
    return {"name": name, "focus": focus}


class IsolatedConfig(unittest.TestCase):
    """Keep tests away from the host's /etc/server-runner/scout files."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.saved = {}
        for name in ("SERVER_RUNNER_SCOUT_NOTES", "SERVER_RUNNER_SCOUT_STACK", "SERVER_RUNNER_SCOUT_QUERIES",
                     "SERVER_RUNNER_SCOUT_EXCLUSIONS"):
            self.saved[name] = os.environ.get(name)
            os.environ[name] = str(Path(self.directory.name) / "missing.txt")

    def tearDown(self):
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.directory.cleanup()


class HiringSignalTests(IsolatedConfig):
    def test_hiring_text_with_stack_counts(self):
        self.assertTrue(is_hiring_for_stack("Hiring .NET engineers for a remote team"))
        self.assertTrue(is_hiring_for_stack("IT Recruiter, looking for C# devs"))
        self.assertTrue(is_hiring_for_stack("We are hiring: Azure data engineers"))

    def test_hiring_without_stack_is_not_enough(self):
        self.assertFalse(is_hiring_for_stack("Hiring sales managers in Kyiv"))
        self.assertFalse(is_hiring_for_stack("Senior .NET engineer with Azure experience"))

    def test_note_focus_follows_the_stack(self):
        self.assertEqual(note_focus("hiring RAG and LLM engineers"), "ai")
        self.assertEqual(note_focus("hiring Azure DevOps"), "azure")
        self.assertEqual(note_focus("hiring .NET developers"), "dotnet")
        self.assertEqual(note_focus("hiring people"), "generic")


class NoteTests(IsolatedConfig):
    def test_note_is_personal_and_within_the_limit(self):
        note = build_note(person("Olena Kovalenko"))
        self.assertTrue(note.startswith(("Hi Olena,", "Hello Olena,", "Olena, hi.")), note)
        self.assertNotIn("{name}", note)
        self.assertLessEqual(len(note), NOTE_LIMIT)

    def test_every_composed_note_fits_and_each_focus_has_many(self):
        from runner.scout.candidates import composed_notes
        for focus in ("dotnet", "ai", "azure", "generic"):
            notes = composed_notes(focus)
            self.assertGreaterEqual(len(set(notes)), 60)
            for note in notes:
                self.assertLessEqual(len(note.replace("{name}", "Maximilian")), NOTE_LIMIT, note)

    def test_recently_sent_templates_are_avoided(self):
        from runner.scout.candidates import composed_notes, note_template_of
        variants = composed_notes("dotnet")
        avoid = set(variants[:-1])
        note = build_note(person("Olena Kovalenko"), avoid=avoid)
        self.assertEqual(note_template_of(note, "Olena Kovalenko"), variants[-1])

    def test_all_templates_used_still_gives_a_note(self):
        from runner.scout.candidates import composed_notes
        note = build_note(person("Olena Kovalenko"), avoid=set(composed_notes("dotnet")))
        self.assertIn("Olena", note)

    def test_notes_vary_between_people(self):
        generator = random.Random(3)
        notes = {build_note(person("Olena"), rng=generator) for _ in range(20)}
        self.assertGreater(len(notes), 1)

    def test_focus_selects_matching_wording(self):
        ai_note = build_note(person(focus="ai"), rng=random.Random(1))
        self.assertTrue("RAG" in ai_note or "LLM" in ai_note or "AI" in ai_note)

    def test_explicit_template_still_works(self):
        note = build_note(person("Denys"), template="Hi {name}, quick question about remote roles.")
        self.assertEqual(note, "Hi Denys, quick question about remote roles.")


if __name__ == "__main__":
    unittest.main()
