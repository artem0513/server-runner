import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server_runner
from runner.scout import scout_deepseek
from runner.scout.scout_store import ScoutStore


PERSON = {
    "profile_url": "https://www.linkedin.com/in/demo-recruiter",
    "name": "Demo Recruiter",
    "company": "Example Hiring",
    "role": "Talent Acquisition Specialist",
    "location": "Example City",
    "evidence_url": "https://example.org/current-opening",
    "match_reason": "The recruiter is named in the job posting.",
}


def response_for(person=PERSON):
    return {
        "status": "completed",
        "output": [
            {
                "type": "web_search_call",
                "status": "completed",
                "kind": "search",
                "action": {"type": "search", "sources": [
                    {"type": "url", "url": "https://ro.linkedin.com/in/DEMO-RECRUITER/?trk=listing"},
                ]},
            },
            {
                "type": "web_search_call",
                "status": "completed",
                "kind": "read_link",
                "action": {"type": "open_page", "url": "https://example.org/current-opening"},
                "page": {"url": "https://example.org/current-opening"},
            },
            {
                "type": "message",
                "content": [{"type": "output_text", "text": json.dumps({"candidates": [person]})}],
            },
        ],
    }


class DeepSeekSearchTests(unittest.TestCase):
    def test_stores_profile_and_evidence_from_successful_web_calls(self):
        result = scout_deepseek.candidates_from_response(response_for())
        self.assertEqual([person.name for person in result], ["Demo Recruiter"])
        self.assertEqual(result[0].profile_url, PERSON["profile_url"])

    def test_filters_invented_profile_or_hiring_source(self):
        for field, url in (("profile_url", "https://www.linkedin.com/in/unseen-person"),
                           ("evidence_url", "https://example.org/unseen-opening")):
            with self.subTest(field=field):
                self.assertEqual(scout_deepseek.candidates_from_response(response_for({**PERSON, field: url})), [])

    def test_does_not_treat_a_linkedin_personal_profile_as_a_job_listing(self):
        for url in (PERSON["profile_url"], "https://www.linkedin.com:443/in/demo-recruiter",
                    "https://www.linkedin.com./in/demo-recruiter", "https://ro.linkedin.com/%69n/another-recruiter"):
            with self.subTest(url=url):
                payload = response_for({**PERSON, "evidence_url": url})
                payload["output"][1]["page"]["url"] = url
                self.assertEqual(scout_deepseek.candidates_from_response(payload), [])

    def test_missing_or_failed_search_is_not_an_empty_shortlist(self):
        payload = response_for()
        payload["output"][0]["status"] = "failed"
        with self.assertRaisesRegex(RuntimeError, "web search"):
            scout_deepseek.candidates_from_response(payload)

    def test_incomplete_response_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            scout_deepseek.candidates_from_response({**response_for(), "status": "incomplete"})

    def test_accepts_an_empty_shortlist_after_successful_search(self):
        payload = response_for()
        payload["output"][-1]["content"][0]["text"] = '```json\n{"candidates": []}\n```'
        self.assertEqual(scout_deepseek.candidates_from_response(payload), [])

    def test_configured_queries_search_before_ranking_and_verify_the_recruiter(self):
        profile = "Senior .NET\n\n## Web search queries\n\n- recruiters hiring Senior .NET remotely\n"
        hiring_result = {"results": [{"url": PERSON["evidence_url"], "title": "Senior .NET opening",
                                      "content": "Demo Recruiter at Example Hiring is recruiting for this role."}]}
        rank = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"candidates": [PERSON]})}}]}
        named_results = {"results": [
            {"url": "https://www.linkedin.com/in/wrong-company", "title": "Demo Recruiter at Different Company"},
            {"url": "https://www.linkedin.com/in/former-company", "title": "Demo Recruiter, formerly at Example Hiring"},
            {"url": PERSON["profile_url"], "title": "Demo Recruiter at Example Hiring"},
        ]}
        with patch.object(scout_deepseek, "request_json", side_effect=[hiring_result, rank, named_results]) as network:
            result = scout_deepseek.discover_from_queries("x", profile, [], ["recruiters hiring Senior .NET remotely"])
        self.assertEqual([entry.profile_url for entry in result], [PERSON["profile_url"]])
        self.assertEqual(network.call_args_list[0].args[0], scout_deepseek.SEARCH_ENDPOINT)
        self.assertEqual(network.call_args_list[1].args[0], scout_deepseek.CHAT_ENDPOINT)
        self.assertIn('"Demo Recruiter"', network.call_args_list[2].args[2]["query"])

    def test_unseen_hiring_evidence_does_not_trigger_a_profile_lookup(self):
        hiring_result = {"results": [{"url": "https://example.org/unrelated", "title": "Unrelated"}]}
        rank = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"candidates": [PERSON]})}}]}
        with patch.object(scout_deepseek, "request_json", side_effect=[hiring_result, rank]) as network:
            result = scout_deepseek.discover_from_queries("x", "Senior .NET", [], ["test"])
        self.assertEqual(result, [])
        self.assertEqual(network.call_count, 2)

    def test_observed_vacancy_must_name_the_recruiter_to_trigger_profile_lookup(self):
        hiring_result = {"results": [{"url": PERSON["evidence_url"], "title": "Senior .NET opening",
                                      "content": "Someone Else is recruiting for this role."}]}
        rank = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"candidates": [PERSON]})}}]}
        with patch.object(scout_deepseek, "request_json", side_effect=[hiring_result, rank, {"results": []}]) as network:
            result = scout_deepseek.discover_from_queries("x", "Senior .NET", [], ["test"])
        self.assertEqual(result, [])
        self.assertEqual(network.call_count, 2)

    def test_cli_defaults_to_deepseek_and_writes_to_existing_store(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile.md"
            profile.write_text("Python backend jobs in Example City", encoding="utf-8")
            key_file = root / "api-key.txt"
            key_file.write_text("test-key\n", encoding="utf-8")
            database = root / "scout.sqlite3"
            argv = ["server_runner.py", "scout", "--db", str(database), "run", "--profile", str(profile),
                    "--deepseek-key-file", str(key_file)]
            with patch.object(sys, "argv", argv), patch.object(scout_deepseek, "request_response", return_value=response_for()) as network:
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(server_runner.main(), 0)
            api_key, request = network.call_args.args
            self.assertEqual(api_key, "test-key")
            self.assertIn("Python backend jobs", request["input"])
            self.assertEqual(json.loads(output.getvalue())["added"], 1)
            self.assertEqual(ScoutStore(database).records()[0]["name"], "Demo Recruiter")
