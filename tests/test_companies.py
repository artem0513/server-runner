"""runner/apply/companies.py: which vacancies of the listed companies are read, judged and applied to."""

import contextlib
import importlib
import importlib.util
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# The job imports the poster's model client, which needs requests; tests stub it where it is missing.
MODULES = ("runner.poster.content", "runner.apply.match", "runner.apply.jobs", "runner.apply.filler",
           "runner.apply.sites", "runner.apply.companies")
_modules_patch = None
companies = jobs = sites = None


def setUpModule():
    global _modules_patch, companies, jobs, sites
    stubs = {}
    if importlib.util.find_spec("requests") is None:
        requests = types.ModuleType("requests")
        requests.RequestException = type("RequestException", (OSError,), {})
        stubs["requests"] = requests
    _modules_patch = patch.dict(sys.modules, stubs)
    _modules_patch.start()
    for name in MODULES:
        sys.modules.pop(name, None)
    companies = importlib.import_module("runner.apply.companies")
    # The modules the job itself holds: another test file may have left older copies on the package.
    jobs, sites = companies.jobs, companies.sites


def tearDownModule():
    for name in MODULES:
        sys.modules.pop(name, None)
    _modules_patch.stop()


class BoardTest(unittest.TestCase):
    """Each hiring system's answer becomes url, apply link, title, location and text."""

    def read(self, system, answers):
        answers = [answers] if isinstance(answers, str) else list(answers)
        with patch.object(companies, "_get", side_effect=answers) as get:
            return companies.BOARDS[system]("acme"), [call.args[0] for call in get.call_args_list]

    def test_greenhouse(self):
        found, urls = self.read("greenhouse", json.dumps({"jobs": [{
            "id": 7, "title": "Lead .NET Engineer", "location": {"name": "Ukraine"},
            "content": "&lt;p&gt;C# &amp;amp; Azure&lt;/p&gt;&lt;ul&gt;&lt;li&gt;SQL&lt;/li&gt;&lt;/ul&gt;"}]}))
        self.assertEqual(urls, ["https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"])
        self.assertEqual(found, [{"url": "https://boards.greenhouse.io/acme/jobs/7",
                                  "apply": "https://boards.greenhouse.io/embed/job_app?for=acme&token=7",
                                  "title": "Lead .NET Engineer", "location": "Ukraine", "text": "C# & Azure\nSQL"}])

    def test_lever_on_both_hosts(self):
        posting = json.dumps([{"text": "Tech Lead", "hostedUrl": "https://jobs.lever.co/acme/1",
                               "applyUrl": "https://jobs.lever.co/acme/1/apply", "workplaceType": "remote",
                               "categories": {"location": "Kyiv", "allLocations": ["Kyiv", "Lviv"]},
                               "descriptionPlain": "Role", "lists": [{"text": "Must", "content": "<li>.NET</li>"}]}])
        for system, host in (("lever", "api.lever.co"), ("lever-eu", "api.eu.lever.co")):
            with self.subTest(system=system):
                found, urls = self.read(system, posting)
                self.assertEqual(urls, [f"https://{host}/v0/postings/acme?mode=json"])
                self.assertEqual((found[0]["location"], found[0]["text"]), ("Kyiv, Lviv (remote)", "Role\nMust\n.NET"))

    def test_ashby_and_teamtailor(self):
        found, _ = self.read("ashby", json.dumps({"jobs": [{
            "title": "Dev", "jobUrl": "https://jobs.ashbyhq.com/acme/1", "applyUrl": "https://jobs.ashbyhq.com/acme/1/application",
            "location": "Europe", "secondaryLocations": [{"location": "Kyiv"}], "isRemote": True, "descriptionPlain": "C#"}]}))
        self.assertEqual((found[0]["location"], found[0]["text"]), ("Europe, Kyiv (remote)", "C#"))
        found, _ = self.read("teamtailor", json.dumps({"items": [{
            "title": "Dev", "url": "https://acme.teamtailor.com/jobs/8794591-dev", "content_html": "<p>C#</p>",
            "_jobposting": {"jobLocation": [{"address": {"addressLocality": "Kyiv", "addressCountry": "UA"}}]}}]}))
        self.assertEqual((found[0]["url"], found[0]["apply"], found[0]["location"]),
                         ("https://acme.teamtailor.com/jobs/8794591",
                          "https://acme.teamtailor.com/jobs/8794591-dev/applications/new", "Kyiv UA"))

    def test_peopleforce_pages_end_when_nothing_new_comes(self):
        def link(number):
            return f'<a class="x" href="/careers/v/{number}-net-dev">\n .NET Dev {number}</a>'
        found, urls = self.read("peopleforce", [link(26201) + link(26202), link(26203), link(26203)])
        self.assertEqual([item["title"] for item in found], [".NET Dev 26201", ".NET Dev 26202", ".NET Dev 26203"])
        self.assertEqual((found[0]["url"], found[0]["page"]), ("https://acme.peopleforce.io/careers/v/26201",
                                                              "https://acme.peopleforce.io/careers/v/26201-net-dev"))
        self.assertEqual(len(urls), 3)

    def test_breezy_and_a_reworded_title_that_keeps_the_address(self):
        def board(slug):
            return json.dumps([{"name": "Dev", "url": f"https://acme.breezy.hr/p/7667ad792def-{slug}",
                                "location": {"name": "Kyiv, UA", "is_remote": True}}])
        found, _ = self.read("breezy", board("net-dev"))
        self.assertEqual((found[0]["location"], found[0]["apply"]),
                         ("Kyiv, UA (remote)", "https://acme.breezy.hr/p/7667ad792def-net-dev/apply"))
        self.assertEqual(found[0]["url"], self.read("breezy", board("senior-net-dev-remote"))[0][0]["url"])


SETTINGS = """# written by hand
regions: ua, eu
main: .NET, C#   # the main stack
stack: Azure, Angular, RAG, LLM
skip: junior, QA, Java, C++
"""


class ListTest(unittest.TestCase):
    def test_the_built_in_list_reads_whole_and_follows_the_regions_order(self):
        with patch.object(companies, "COMPANIES_FILE", Path("/nowhere/companies.txt")), \
                patch.object(jobs, "log") as log:
            first, second = companies.companies(["ua", "eu"]), companies.companies(["eu", "ua"])
            only = companies.companies(["eu"])
        log.assert_not_called()
        priorities = [item["priority"] for item in first]
        self.assertEqual(priorities, sorted(priorities))
        self.assertEqual(len({(item["system"], item["board"]) for item in first}), len(first))
        self.assertEqual({item["company"] for item in first}, {item["company"] for item in second})
        self.assertIn(second[0]["company"], {item["company"] for item in only})
        self.assertEqual({item["priority"] for item in only}, {1})
        self.assertLess(len(only), len(first))

    def test_a_broken_line_of_the_owners_list_is_skipped_and_named(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "companies.txt"
            path.write_text("# mine\neu | ashby | one | One\npl | lever | two | Two\nua | myspace | x | X\n"
                            "ua | lever | ../x | Bad\nus | lever | three | Not asked for\n", encoding="utf-8")
            with patch.object(companies, "COMPANIES_FILE", path), patch.object(jobs, "log") as log:
                self.assertEqual([item["company"] for item in companies.companies(["pl", "eu"])], ["Two", "One"])
            self.assertEqual(log.call_count, 2)


class SettingsTest(unittest.TestCase):
    def read(self, text):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "company-search.txt"
            if text is not None:
                path.write_text(text, encoding="utf-8")
            with patch.object(companies, "SETTINGS_FILE", path), patch.object(jobs, "log") as self.log:
                return companies.settings()

    def test_the_owners_choices(self):
        found = self.read(SETTINGS + "Daily  Limit: 3\ntitles: data engineer\n")
        self.assertEqual((found["regions"], found["daily_limit"]), (["ua", "eu"], 3))
        self.assertTrue(found["titles"].search("Senior Data Engineers"))
        self.assertFalse(found["titles"].search("Backend Developer"))
        self.assertEqual(self.read(SETTINGS)["daily_limit"], companies.DAILY_LIMIT)

    def test_words_match_on_their_own(self):
        found = self.read(SETTINGS)
        for text in ("Senior .NET Developer", "ASP.NET Core", "C# services", "(c#/.net)"):
            self.assertTrue(found["main"].search(text), text)
        for text in ("internet", "C++ and C", "planet.network"):
            self.assertFalse(found["main"].search(text), text)
        self.assertTrue(found["stack"].search("we use LLMs"))
        self.assertTrue(found["skip"].search("Java Developer"))
        self.assertTrue(found["skip"].search("Middle C++ Engineer"))
        self.assertFalse(found["skip"].search("JavaScript and .NET Developer"))

    def test_without_regions_or_stack_nothing_can_be_sent(self):
        for text in (None, "", "regions: ua\n", "main: Java\n", "regions:\nmain: Java\n"):
            with self.subTest(text=text):
                self.assertIsNone(self.read(text))
                self.log.assert_called()


def opening(number, title=".NET Developer", text="C# and Azure", **extra):
    return {"url": f"https://jobs.example.invalid/{number}", "apply": f"https://jobs.example.invalid/{number}/apply",
            "page": f"https://jobs.example.invalid/{number}/page", "title": title, "location": "Kyiv", "text": text, **extra}


class RunTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / "resume.pdf").write_bytes(b"%PDF")
        (root / "exclusions.txt").write_text("banned\n", encoding="utf-8")
        (root / "company-search.txt").write_text(SETTINGS, encoding="utf-8")
        (root / "companies.txt").write_text("eu | ashby | euroco | EuroCo\nua | ashby | banned | Banned\n"
                                            "ua | ashby | kyivco | KyivCo\n", encoding="utf-8")
        self.root = root
        self.store = companies.Store(root / "a.sqlite3")
        self.boards = {"banned": [opening("b1")], "kyivco": [opening("k1")], "euroco": [opening("e1")]}
        self.fits, self.sent, self.result = {}, [], "submitted"
        for target, name, value in (
            (jobs, "DB_FILE", root / "a.sqlite3"), (jobs, "RESUME_FILE", root / "resume.pdf"),
            (jobs, "key_file", lambda: None), (companies.content, "read_api_key", lambda path: "key"),
            (sites, "load_facts", lambda: {"resume": "r", "profile": "p", "answers": "a", "contacts": "c"}),
            (companies, "SETTINGS_FILE", root / "company-search.txt"),
            (companies, "COMPANIES_FILE", root / "companies.txt"),
            (companies, "BOARDS", {"ashby": lambda board: [dict(item) for item in self.boards[board]]}),
            (companies.match, "judge", self.judge), (sites, "send_external", self.send),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict("os.environ", {"SERVER_RUNNER_SCOUT_EXCLUSIONS": str(root / "exclusions.txt")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.judged = []

    def judge(self, key, profile, resume, vacancy, answers):
        self.judged.append(vacancy["url"][-2:])
        fit = self.fits.get(vacancy["url"][-2:], 9)
        return {"fit": fit, "remote": True, "reason": "r", "letter": "Dear" if fit >= 7 else "", "priority": 0}

    def send(self, store, key, facts, candidate, args, site):
        self.assertEqual(candidate["location"], "Kyiv")
        self.sent.append((candidate["company"], candidate["reason"], site))
        result = self.result.pop(0) if isinstance(self.result, list) else self.result
        store.move(candidate["url"], companies.READY_EXTERNAL, "failed" if result.startswith("stopped") else "sent")
        return result

    def once(self, limit=None):
        with contextlib.redirect_stderr(io.StringIO()):
            return companies.run(types.SimpleNamespace(daily_limit=limit, dry_run=False))

    def test_the_owners_first_region_goes_first_and_a_banned_company_never(self):
        self.once()
        self.once()
        self.once()
        self.assertEqual([entry[0] for entry in self.sent], ["KyivCo", "EuroCo"])
        self.assertEqual(self.sent[0][1:], ("https://jobs.example.invalid/k1/apply", companies.SITE))
        self.assertEqual(sorted(self.judged), ["e1", "k1"])

    def test_another_owner_can_turn_the_order_round_or_name_another_stack(self):
        (self.root / "company-search.txt").write_text("regions: eu, ua\nmain: Go\ndaily limit: 1\n", encoding="utf-8")
        self.boards = {"banned": [], "kyivco": [opening("k1", text="Go services")],
                       "euroco": [opening("e1"), opening("e2", "Go Developer", "Go")]}
        self.once()
        self.once()
        self.assertEqual([entry[0] for entry in self.sent], ["EuroCo"])
        self.assertEqual(self.judged, ["e2", "k1"])

    def test_without_the_owners_choices_nothing_is_read_or_sent(self):
        (self.root / "company-search.txt").unlink()
        self.assertEqual(self.once(), 1)
        self.assertEqual((self.judged, self.sent), ([], []))

    def test_the_daily_limit_stops_the_run_before_anything_is_read(self):
        self.once()
        self.judged.clear()
        self.once(limit=1)
        self.assertEqual((len(self.sent), self.judged), (1, []))

    def test_a_form_that_stops_leaves_the_turn_to_the_next_vacancy(self):
        self.result = ["stopped: unknown question", "submitted"]
        self.once()
        self.assertEqual([entry[0] for entry in self.sent], ["KyivCo", "EuroCo"])

    def test_a_site_that_waits_for_the_owner_costs_no_turn_and_its_company_waits(self):
        self.boards["kyivco"].append(opening("k2", "Tech Lead (.NET)"))

        def send(store, key, facts, candidate, args, site):
            asks = candidate["company"] == "KyivCo"
            self.sent.append(candidate["url"][-2:])
            store.move(candidate["url"], companies.READY_EXTERNAL, companies.NEEDS_OWNER if asks else "sent", "a code")
            return "needs the owner: a code" if asks else "submitted"
        with patch.object(sites, "send_external", side_effect=send):
            self.once()
            self.assertEqual(self.sent, ["k1", "e1"])
            self.assertEqual(self.store.sent_since(companies.SITE, 0), 1)
            self.once()
            self.assertEqual(self.sent, ["k1", "e1"])
            with patch.object(companies, "OWNER_STEP_DAYS", 0):
                self.once()
            self.assertEqual(self.sent, ["k1", "e1", "k2"])
        # The role counts as applied to: DOU does not send it again.
        self.assertEqual(jobs.skip_reason(self.store, "KyivCo", ".NET Developer"), "duplicate")

    def test_an_unconfirmed_send_ends_the_run(self):
        self.result = "unconfirmed"
        self.once()
        self.assertEqual(len(self.sent), 1)

    def test_companies_take_turns(self):
        (self.root / "companies.txt").write_text("ua | ashby | kyivco | KyivCo\nua | ashby | euroco | EuroCo\n",
                                                 encoding="utf-8")
        self.boards.update(kyivco=[opening(f"k{n}", f".NET Developer {n}") for n in range(3)],
                           euroco=[opening(f"e{n}", f"C# Developer {n}") for n in range(2)])
        self.store.record("https://jobs.dou.ua/x/1/", "dou", "Kyiv_Co", "Old role", "sent")
        self.once()
        self.assertEqual(self.judged, ["e0", "k0", "e1", "k1", "k2"])

    def test_a_role_sent_to_the_company_is_not_sent_again_through_dou_and_the_other_way(self):
        self.once()
        self.assertEqual(jobs.skip_reason(self.store, "Kyiv Co", ".NET developer"), "duplicate")
        self.assertEqual(jobs.skip_reason(self.store, "Kyiv Co", "Another role"), "")
        # Two DOU postings of one role stay two: the owner allowed that.
        self.store.record("https://jobs.dou.ua/x/1/", "dou", "Third", "Dev", "sent")
        self.assertEqual(jobs.skip_reason(self.store, "Third", "Dev"), "")
        self.assertEqual(jobs.skip_reason(self.store, "Third", "Dev", companies.SITE), "duplicate")

    def test_a_queued_role_that_dou_sent_meanwhile_leaves_the_queue(self):
        self.store.record("https://jobs.example.invalid/k1", companies.SITE, "KyivCo", ".NET Developer",
                          companies.READY_EXTERNAL, "https://jobs.example.invalid/k1/apply", "Dear", priority=1, location="Kyiv")
        self.store.record("https://jobs.dou.ua/x/1/", "dou", "KyivCo", ".NET Developer", "sent")
        self.once()
        self.assertEqual([entry[0] for entry in self.sent], ["EuroCo"])
        self.assertEqual(self.store.status("https://jobs.example.invalid/k1"), "duplicate")

    def test_a_twin_of_an_unfit_role_is_judged_next_time_not_called_a_duplicate(self):
        self.boards.update(kyivco=[opening("k1"), opening("k2")], euroco=[])
        self.fits["k1"] = 3
        self.once()
        self.assertEqual(self.store.status("https://jobs.example.invalid/k2"), "")
        self.once()
        self.assertEqual((self.judged, len(self.sent)), (["k1", "k2"], 1))

    def test_a_vacancy_another_run_sent_meanwhile_is_not_queued_again(self):
        def judge(key, profile, resume, vacancy, answers):
            self.store.record(vacancy["url"], companies.SITE, vacancy["company"], vacancy["title"], "sent")
            return self.judge(key, profile, resume, vacancy, answers)
        self.boards["euroco"] = []
        with patch.object(companies.match, "judge", judge):
            self.once()
        self.assertEqual((self.sent, self.store.status("https://jobs.example.invalid/k1")), ([], "sent"))

    def test_closed_vacancies_and_dropped_companies_leave_the_queue(self):
        for number, company in (("k9", "KyivCo"), ("x9", "Gone Co")):
            self.store.record(f"https://jobs.example.invalid/{number}", companies.SITE, company, f"Role {number}",
                              companies.READY_EXTERNAL, "https://jobs.example.invalid/apply", "Dear", priority=1, location="Kyiv")
        self.once()
        self.assertEqual({self.store.status(f"https://jobs.example.invalid/{n}") for n in ("k9", "x9")}, {"closed"})
        self.assertEqual([entry[1] for entry in self.sent], ["https://jobs.example.invalid/k1/apply"])

    def test_a_vacancy_listed_again_comes_back_and_an_empty_or_unread_list_closes_nothing(self):
        url = "https://jobs.example.invalid/k1"
        self.boards["euroco"] = []
        self.result = "taken"
        with patch.object(sites, "send_external", side_effect=lambda *a: "taken"):
            self.once()
            self.assertEqual(self.store.status(url), companies.READY_EXTERNAL)
            for broken in ([], [{"unexpected": 1}]):
                with patch.dict(self.boards, kyivco=broken):
                    self.once()
                self.assertEqual(self.store.status(url), companies.READY_EXTERNAL)
            (self.root / "company-search.txt").write_text(SETTINGS.replace("ua, eu", "ukraine"), encoding="utf-8")
            with patch.object(sites, "send_external") as send:
                self.assertEqual(self.once(), 1)
            send.assert_not_called()
            self.assertEqual(self.store.status(url), companies.READY_EXTERNAL)
            (self.root / "company-search.txt").write_text(SETTINGS, encoding="utf-8")
            with patch.dict(self.boards, kyivco=[opening("k7", "Go Developer", "Go")]):
                self.once()
            self.assertEqual(self.store.status(url), "closed")
            self.once()
        row = self.store.ready(companies.SITE, companies.READY_EXTERNAL)[0]
        self.assertEqual((row["url"], row["reason"], row["letter"]), (url, url + "/apply", "Dear"))

    def test_a_company_with_two_boards_keeps_the_vacancies_of_both(self):
        (self.root / "companies.txt").write_text("ua | ashby | kyivco | KyivCo\nua | ashby | euroco | KyivCo\n", encoding="utf-8")
        with patch.object(sites, "send_external", side_effect=lambda *a: "taken"):
            self.boards.update(kyivco=[opening("k1", "C# Developer One")], euroco=[opening("e1", "C# Developer Two")])
            self.once()
            self.once()
        self.assertEqual(len(self.store.ready(companies.SITE, companies.READY_EXTERNAL)), 2)

    def test_a_vacancy_without_a_place_is_judged_too(self):
        self.boards.update(kyivco=[opening("k1", location=None)], euroco=[])
        with patch.object(sites, "send_external", side_effect=lambda *a: "taken"):
            self.once()
        self.assertEqual(self.store.ready(companies.SITE, companies.READY_EXTERNAL)[0]["location"], "")

    def test_a_region_without_companies_is_named(self):
        (self.root / "company-search.txt").write_text(SETTINGS.replace("ua, eu", "ua, european"), encoding="utf-8")
        with patch.object(jobs, "log") as log:
            companies.discover(self.store, companies.settings())
        self.assertIn("'european'", " ".join(call.args[0] for call in log.call_args_list))

    def test_a_ban_also_covers_the_name_in_the_companys_address(self):
        (self.root / "companies.txt").write_text("ua | ashby | banned | Під іншою назвою\n", encoding="utf-8")
        self.once()
        self.assertEqual((self.judged, self.sent), ([], []))

    def test_a_dry_run_or_a_busy_model_ends_the_run(self):
        for result in ("stopped: unknown question", sites.MODEL_UNAVAILABLE):
            with self.subTest(result=result), \
                    patch.object(sites, "send_external", side_effect=lambda *a: self.sent.append(a) or result):
                self.sent.clear()
                self.once()
                self.assertEqual(len(self.sent), 1)

    def test_the_same_role_in_two_cities_or_already_sent_through_dou_gets_one_application(self):
        self.store.record("https://jobs.dou.ua/companies/k/vacancies/1/", "dou", "Kyiv_Co", "Senior .NET Developer", "sent")
        self.boards["kyivco"] = [opening("k1", "Senior .NET Developer"), opening("k2", "Tech Lead (.NET)"),
                                 opening("k3", "Tech Lead (.NET)")]
        self.boards["euroco"] = []
        for _ in range(3):
            self.once()
        self.assertEqual([entry[1] for entry in self.sent], ["https://jobs.example.invalid/k2/apply"])
        self.assertEqual(self.store.status("https://jobs.example.invalid/k1"), "duplicate")
        self.assertEqual(self.store.status("https://jobs.example.invalid/k3"), "duplicate")

    def test_only_engineering_roles_in_the_stack_reach_the_model_and_net_goes_first(self):
        self.boards["kyivco"] = [opening("k1", "QA Engineer"), opening("k2", "Junior .NET Developer"),
                                 opening("k3", "Backend Engineer", "Go and Kafka"), opening("k4", "Java Developer", "C# is a plus"),
                                 opening("k5", "AI Engineer", "RAG on Azure"), opening("k6", "JavaScript and .NET Developer")]
        self.boards["euroco"] = []
        self.once()
        self.assertEqual(self.judged, ["k6", "k5"])

    def test_a_page_read_for_its_text_is_not_read_again_when_the_stack_differs(self):
        self.boards.update(kyivco=[opening("k1", "Backend Engineer", "")], euroco=[])
        with patch.object(companies, "_get", return_value="<p>Go only</p>") as get:
            self.once()
            self.once()
        get.assert_called_once()
        self.assertEqual(self.store.status("https://jobs.example.invalid/k1"), "unfit")

    def test_a_board_that_does_not_answer_or_changed_stops_only_its_company(self):
        def answers(problem):
            def boards(board):
                if board != "kyivco":
                    return self.boards[board]
                if isinstance(problem, Exception):
                    raise problem
                return problem
            return boards
        for number, problem in enumerate((OSError("timed out"), companies.http.client.IncompleteRead(b"x"),
                                          [opening("k1", title=None)], [{"unexpected": 1}])):
            with self.subTest(problem=problem), patch.object(companies, "BOARDS", {"ashby": answers(problem)}):
                self.boards["euroco"] = [opening(f"e{number}", f"C# Developer {number}")]
                self.sent.clear()
                self.once(limit=99)
                self.assertEqual([entry[0] for entry in self.sent], ["EuroCo"])

    def test_missing_facts_stop_the_run(self):
        with patch.object(sites, "load_facts", lambda: None):
            self.assertEqual(self.once(), 1)
        self.assertEqual(self.judged, [])


if __name__ == "__main__":
    unittest.main()
