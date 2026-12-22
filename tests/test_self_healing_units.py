"""Every job heals itself: a fresh browser before each run, and a failed run is tried again."""

import unittest
from pathlib import Path

UNIT_DIR = Path(__file__).resolve().parents[1] / "deploy" / "systemd"
BROWSER_JOBS = ("apply-companies", "apply-dou", "collect", "post", "engage", "metrics")
FRESH_BROWSER = ('ExecStartPre=-+/usr/bin/flock -w 120 /run/lock/linkedin-browser.lock /bin/sh -c '
                 '"systemctl is-active --quiet scout-browser-login.service || systemctl restart scout-browser.service"')


def lines(job: str) -> list[str]:
    return (UNIT_DIR / f"server-runner-{job}.service").read_text(encoding="utf-8").splitlines()


class SelfHealingUnitTest(unittest.TestCase):
    def test_every_browser_job_restarts_a_free_browser_first_and_then_makes_sure_it_runs(self):
        for job in BROWSER_JOBS:
            with self.subTest(job=job):
                text = lines(job)
                self.assertIn(FRESH_BROWSER, text)
                start = "ExecStartPre=+/usr/bin/systemctl start scout-browser.service"
                self.assertIn(start, text)
                self.assertLess(text.index(FRESH_BROWSER), text.index(start))
                first_exec = next(index for index, line in enumerate(text) if line.startswith("ExecStart="))
                self.assertLess(text.index(start), first_exec)

    def test_every_job_is_retried_within_a_start_limit(self):
        for job in BROWSER_JOBS + ("scout",):
            with self.subTest(job=job):
                text = lines(job)
                self.assertIn("Restart=on-failure", text)
                self.assertTrue(any(line.startswith("RestartSec=") for line in text))
                unit_part = text[:text.index("[Service]")]
                self.assertTrue(any(line.startswith("StartLimitIntervalSec=") for line in unit_part))
                self.assertTrue(any(line.startswith("StartLimitBurst=") for line in unit_part))

    def test_the_hourly_job_finishes_its_retries_before_the_next_hour(self):
        text = lines("apply-dou")
        self.assertIn("RestartSec=8min", text)
        self.assertIn("StartLimitIntervalSec=28min", text)
        self.assertIn("StartLimitBurst=3", text)

    def test_long_jobs_count_their_tries_over_a_long_window(self):
        # A window shorter than a few attempts never reaches the limit: a lasting failure would retry forever.
        for job, window in (("post", "20h"), ("collect", "12h"), ("engage", "12h")):
            with self.subTest(job=job):
                self.assertIn(f"StartLimitIntervalSec={window}", lines(job))

    def test_a_post_retry_comes_late_enough_to_settle_an_unconfirmed_post(self):
        import re
        text = "\n".join(lines("post"))
        minutes = int(re.search(r"^RestartSec=(\d+)min$", text, re.MULTILINE).group(1))
        self.assertGreaterEqual(minutes * 60, 20 * 60)

    def test_posts_and_comments_are_checked_against_the_owners_rules(self):
        for job in ("post", "engage"):
            with self.subTest(job=job):
                self.assertIn("Environment=SERVER_RUNNER_POLICY=on", lines(job))


if __name__ == "__main__":
    unittest.main()
