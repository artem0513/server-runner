import concurrent.futures
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from runner.scout.scout_codex import candidates_from_codex
from runner.scout.scout_store import ScoutStore, canonical_profile, parse_candidates


ROOT = Path(__file__).resolve().parents[1]


def candidate(number):
    return {
        "profile_url": f"https://www.linkedin.com/in/scout-fixture-{number}",
        "name": f"Fixture {number}",
        "company": "Example Hiring",
        "role": "Technical Recruiter",
        "location": "Example City",
        "evidence_url": f"https://example.org/open-role/{number}",
        "match_reason": "Hiring for the target role",
    }


def plugin_event(*urls, first_name="Fixture", last_name="1"):
    return json.dumps({
        "type": "item.completed",
        "item": {
            "type": "mcp_tool_call",
            "server": "codex_apps",
            "tool": "linkedin.linkedin_search_people",
            "arguments": {"firstName": first_name, "lastName": last_name},
            "status": "completed",
            "result": {"structured_content": {"results": [{"url": url} for url in urls]}},
        },
    })


def web_event(*urls):
    return json.dumps({
        "type": "item.completed",
        "item": {"type": "web_search", "results": [{"url": url} for url in urls]},
    })


class CandidateTests(unittest.TestCase):
    def test_normalizes_localized_profile_links_and_tracking(self):
        self.assertEqual(
            canonical_profile("https://ro.linkedin.com/in/Ana%2DRecruiter/?trk=example#top"),
            "https://www.linkedin.com/in/ana-recruiter",
        )

    def test_rejects_non_profile_and_spoofed_urls(self):
        for url in ("https://linkedin.com.example.org/in/ana", "https://www.linkedin.com/jobs/ana",
                    "https://www.linkedin.com/in/ana/extra", "https://www.linkedin.com:123/in/ana"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                canonical_profile(url)

    def test_requires_hiring_evidence_for_each_person(self):
        item = candidate(1)
        item["evidence_url"] = ""
        with self.assertRaisesRegex(ValueError, "evidence_url"):
            parse_candidates({"candidates": [item]})

    def test_rejects_local_hiring_evidence(self):
        for url in ("https://localhost/vacancy", "https://127.0.0.1/vacancy", "https://board.local/vacancy"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "evidence_url"):
                parse_candidates({"candidates": [{**candidate(1), "evidence_url": url}]})

    def test_persists_only_urls_verified_by_the_linkedin_plugin(self):
        item = candidate(1)
        data = {"candidates": [item, candidate(2)]}
        events = "\n".join([
            plugin_event("https://ro.linkedin.com/in/scout-fixture-1/?trk=example"),
            web_event(item["evidence_url"]),
        ])
        verified = candidates_from_codex(data, events)
        self.assertEqual([profile.name for profile in verified], ["Fixture 1"])

    def test_profile_url_must_come_from_a_lookup_for_the_same_name(self):
        item = candidate(1)
        events = "\n".join([
            plugin_event(item["profile_url"], first_name="Other", last_name="Person"),
            web_event(item["evidence_url"]),
        ])
        self.assertEqual(candidates_from_codex({"candidates": [item]}, events), [])

    def test_hiring_link_must_have_appeared_in_public_search_results(self):
        item = candidate(1)
        events = "\n".join([plugin_event(item["profile_url"]), web_event("https://example.org/unrelated")])
        self.assertEqual(candidates_from_codex({"candidates": [item]}, events), [])

    def test_absent_or_failed_plugin_is_a_run_failure(self):
        event = json.loads(plugin_event())
        event["item"]["status"] = "failed"
        with self.assertRaisesRegex(RuntimeError, "LinkedIn"):
            candidates_from_codex({"candidates": []}, json.dumps(event))

    def test_same_tool_name_from_other_servers_does_not_verify_candidates(self):
        event = json.loads(plugin_event(candidate(1)["profile_url"]))
        event["item"]["server"] = "unexpected_server"
        with self.assertRaisesRegex(RuntimeError, "LinkedIn"):
            candidates_from_codex({"candidates": [candidate(1)]}, json.dumps(event))

    def test_no_public_named_leads_is_empty_without_queried_profiles(self):
        self.assertEqual(candidates_from_codex({"candidates": [], "search_status": "no_named_leads"}, ""), [])

    def test_no_named_leads_cannot_hide_a_failed_linkedin_call(self):
        event = json.loads(plugin_event())
        event["item"]["status"] = "failed"
        with self.assertRaisesRegex(RuntimeError, "LinkedIn"):
            candidates_from_codex({"candidates": [], "search_status": "no_named_leads"}, json.dumps(event))

    def test_successful_plugin_with_no_matches_is_an_empty_run(self):
        self.assertEqual(candidates_from_codex({"candidates": []}, plugin_event()), [])


class StoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "scout.sqlite3"
        self.store = ScoutStore(self.database)
        self.today = date(2026, 11, 25)
        self.tomorrow = date(2026, 11, 26)
        self.next_run = date(2026, 11, 27)

    def test_batch_is_capped_and_overflow_is_available_on_next_run(self):
        people = parse_candidates({"candidates": [candidate(i) for i in range(32)]})
        result = self.store.add_batch(people, self.today)
        self.assertEqual(len(result), 30)
        self.assertEqual(self.store.add_batch(people, self.tomorrow), [])
        next_names = [person.name for person in self.store.add_batch(people, self.next_run)]
        self.assertEqual(next_names, ["Fixture 30", "Fixture 31"])

    def test_deduplicates_in_one_batch_and_after_reopening_database(self):
        original = candidate(1)
        variant = {**original, "profile_url": "https://ro.linkedin.com/in/SCOUT-fixture-1/?trk=demo"}
        first = self.store.add_batch(parse_candidates({"candidates": [original, variant]}), self.today)
        self.assertEqual(len(first), 1)
        reopened = ScoutStore(self.database)
        self.assertEqual(reopened.add_batch(parse_candidates({"candidates": [variant]}), self.next_run), [])
        self.assertEqual(len(reopened.records()), 1)

    def test_empty_run_does_not_consume_the_schedule(self):
        self.assertEqual(self.store.add_batch([], self.today), [])
        self.assertTrue(self.store.is_due(self.today))
        self.assertEqual(len(self.store.add_batch(parse_candidates({"candidates": [candidate(1)]}), self.today)), 1)

    def test_concurrent_runs_share_limit_and_schedule(self):
        people = parse_candidates({"candidates": [candidate(i) for i in range(40)]})
        with concurrent.futures.ThreadPoolExecutor() as pool:
            results = list(pool.map(lambda _: self.store.add_batch(people, self.today), range(4)))
        self.assertEqual(sorted(map(len, results)), [0, 0, 0, 30])
        self.assertEqual(len(self.store.records()), 30)

    def test_simulated_invitation_is_persistent_and_idempotent(self):
        person = parse_candidates({"candidates": [candidate(1)]})[0]
        self.store.add_batch([person], self.today)
        self.assertTrue(self.store.simulate_invite(person.profile_url))
        self.assertFalse(self.store.simulate_invite(person.profile_url))
        self.assertFalse(self.store.simulate_invite(candidate(2)["profile_url"]))
        self.assertEqual(ScoutStore(self.database).records()[0]["status"], "simulated")

    def test_cli_fixture_works_without_codex_or_credentials(self):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "server_runner.py"), "scout", "--db", str(self.database),
             "demo-seed"], capture_output=True, text=True, check=True, cwd=ROOT,
        )
        self.assertEqual(json.loads(result.stdout)["added"], 30)
        self.assertEqual(len(self.store.records()), 30)


if __name__ == "__main__":
    unittest.main()
