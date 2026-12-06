import unittest
from unittest.mock import patch

import job_sources


class JobSourceTests(unittest.TestCase):
    def test_detects_each_supported_career_board(self):
        examples = {
            "https://boards.greenhouse.io/acme": ("greenhouse", "acme"),
            "https://jobs.lever.co/acme": ("lever", "acme"),
            "https://jobs.ashbyhq.com/acme": ("ashby", "acme"),
            "https://acme.wd5.myworkdayjobs.com/en-US/External": ("workday", "acme"),
        }

        for url, expected in examples.items():
            with self.subTest(url=url):
                result = job_sources.parse_board_url(url)
                self.assertEqual((result["provider"], result["board_key"].split("|")[0]), expected)

    def test_rejects_non_supported_hosts(self):
        with self.assertRaises(job_sources.JobSourceError):
            job_sources.parse_board_url("https://www.linkedin.com/jobs/")

    def test_greenhouse_jobs_normalize_to_tracker_fields(self):
        source = {
            "provider": "greenhouse",
            "board_key": "acme",
            "name": "Acme",
            "source_url": "https://boards.greenhouse.io/acme",
        }
        with patch.object(job_sources, "_request_json", return_value={"jobs": [{
            "id": 42,
            "title": "Engineer",
            "location": {"name": "Remote"},
            "absolute_url": "https://boards.greenhouse.io/acme/jobs/42",
        }]}):
            jobs, complete = job_sources.fetch_jobs(source)

        self.assertTrue(complete)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["external_id"], "42")
        self.assertEqual(jobs[0]["title"], "Engineer")
        self.assertEqual(jobs[0]["location"], "Remote")
        self.assertIsNone(jobs[0]["post_date"])

    def test_lever_and_ashby_keep_provider_post_dates(self):
        examples = (
            ({
                "provider": "lever",
                "board_key": "acme",
                "name": "Acme",
                "source_url": "https://jobs.lever.co/acme",
            }, [{
                "id": "lever-1",
                "text": "Designer",
                "categories": {"location": "Remote"},
                "hostedUrl": "https://jobs.lever.co/acme/lever-1",
                "createdAt": 1796083200000,
            }], "2026-12-01"),
            ({
                "provider": "ashby",
                "board_key": "acme",
                "name": "Acme",
                "source_url": "https://jobs.ashbyhq.com/acme",
            }, {"jobs": [{
                "id": "ashby-1",
                "title": "Engineer",
                "location": "Remote",
                "jobUrl": "https://jobs.ashbyhq.com/acme/ashby-1",
                "publishedAt": "2026-12-02T12:30:00Z",
            }]}, "2026-12-02"),
        )

        for source, response, expected_date in examples:
            with self.subTest(provider=source["provider"]), patch.object(
                job_sources, "_request_json", return_value=response
            ):
                jobs, complete = job_sources.fetch_jobs(source)
                self.assertTrue(complete)
                self.assertEqual(jobs[0]["post_date"], expected_date)

    def test_workday_source_uses_company_board_and_reports_complete_feed(self):
        source = job_sources.parse_board_url(
            "https://acme.wd5.myworkdayjobs.com/en-US/External"
        )
        source.update(name="Acme")
        response = {
            "total": 1,
            "jobPostings": [{
                "id": "R123",
                "title": "Analyst",
                "locationsText": "Remote",
                "externalPath": "/job/analyst/R123",
                "postedOn": "Posted 30+ Days Ago",
            }],
        }

        with patch.object(job_sources, "_request_json", return_value=response):
            jobs, complete = job_sources.fetch_jobs(source)

        self.assertTrue(complete)
        self.assertEqual(jobs[0]["title"], "Analyst")
        self.assertEqual(jobs[0]["provider"], "workday")
        self.assertIsNone(jobs[0]["post_date"])

    def test_rejects_non_https_and_unsupported_source_urls(self):
        for url in ("http://jobs.lever.co/acme", "https://example.com/careers"):
            with self.subTest(url=url), self.assertRaises(job_sources.JobSourceError):
                job_sources.parse_board_url(url)


if __name__ == "__main__":
    unittest.main()
