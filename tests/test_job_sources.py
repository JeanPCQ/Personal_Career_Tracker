import json
import unittest
from email.message import Message
from urllib.error import HTTPError
from unittest.mock import call, patch

import job_sources


class JobSourceTests(unittest.TestCase):
    def test_detects_each_supported_career_board(self):
        examples = {
            "https://boards.greenhouse.io/acme": ("greenhouse", "acme"),
            "https://jobs.lever.co/acme": ("lever", "acme"),
            "https://jobs.ashbyhq.com/acme": ("ashby", "acme"),
            "https://acme.wd5.myworkdayjobs.com/en-US/External": (
                "workday",
                "acme|wd5|myworkdayjobs|External",
            ),
            "https://careers.pnc.com/global/en/search-results?keywords=Analyst": (
                "phenom",
                "careers.pnc.com|/global/en|search-results",
            ),
        }

        for url, expected in examples.items():
            with self.subTest(url=url):
                result = job_sources.parse_board_url(url)
                self.assertEqual((result["provider"], result["board_key"]), expected)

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

        with patch.object(job_sources, "_request_json", return_value=response) as request_json:
            jobs, complete = job_sources.fetch_jobs(source, server_search="Analyst")

        self.assertTrue(complete)
        self.assertEqual(jobs[0]["title"], "Analyst")
        self.assertEqual(jobs[0]["provider"], "workday")
        self.assertIsNone(jobs[0]["post_date"])
        self.assertEqual(request_json.call_args.args[1]["searchText"], "Analyst")

    def test_blank_workday_search_omits_search_text_to_fetch_all(self):
        source = job_sources.parse_board_url(
            "https://acme.wd5.myworkdayjobs.com/en-US/External"
        )
        source.update(name="Acme")
        response = {"total": 0, "jobPostings": []}

        with patch.object(job_sources, "_request_json", return_value=response) as request_json:
            jobs, complete = job_sources.fetch_jobs(source)

        self.assertTrue(complete)
        self.assertEqual(jobs, [])
        self.assertNotIn("searchText", request_json.call_args.args[1])

    def test_workday_url_filters_are_sent_as_applied_facets(self):
        plain = job_sources.parse_board_url(
            "https://acme.wd5.myworkdayjobs.com/en-US/External"
        )
        source = job_sources.parse_board_url(
            "https://acme.wd5.myworkdayjobs.com/en-US/External"
            "?locations=pa-remote-id&locations=us-remote-id"
            "&remoteType=remote_id&q=data+analyst&utm_source=mail"
        )
        source.update(name="Acme")
        response = {"total": 0, "jobPostings": []}

        with patch.object(job_sources, "_request_json", return_value=response) as request_json:
            job_sources.fetch_jobs(source)

        self.assertEqual(source["board_key"], plain["board_key"])
        self.assertEqual(request_json.call_args.args[1]["appliedFacets"], {
            "locations": ["pa-remote-id", "us-remote-id"],
            "remoteType": ["remote_id"],
        })

    def test_workday_location_filters_keep_each_companys_own_names(self):
        qvc = job_sources.parse_board_url(
            "https://qvc.wd5.myworkdayjobs.com/QRG"
            "?locations=4c5f10f6363c0125d00c4d3eb201684f"
            "&locations=4c5f10f6363c01fb76928b25b201064e"
        )
        mjh = job_sources.parse_board_url(
            "https://mjhlifesciences.wd1.myworkdayjobs.com/Careers"
            "?locationRegionStateProvince=9b56fe16bdf74b2cbad8b644cdf6015a"
        )

        self.assertEqual(qvc["config"]["facets"], {"locations": [
            "4c5f10f6363c0125d00c4d3eb201684f", "4c5f10f6363c01fb76928b25b201064e",
        ]})
        self.assertEqual(mjh["config"]["facets"], {
            "locationRegionStateProvince": ["9b56fe16bdf74b2cbad8b644cdf6015a"],
        })
        self.assertTrue(job_sources.filters_by_location(qvc["config"]))
        self.assertTrue(job_sources.filters_by_location(mjh["config"]))

    def test_non_location_workday_filters_do_not_count_as_location(self):
        for query in ("timeType=ft_id", "locationHierarchy1=brand_id", ""):
            config = job_sources.parse_board_url(
                f"https://acme.wd5.myworkdayjobs.com/External?{query}"
            )["config"]
            self.assertFalse(job_sources.filters_by_location(config), query)
        state = job_sources.parse_board_url(
            "https://acme.wd5.myworkdayjobs.com/External?Location_Region_State_Province=pa_id"
        )["config"]
        self.assertTrue(job_sources.filters_by_location(state))

    def test_workday_tracking_and_search_parameters_are_not_sent_as_filters(self):
        source = job_sources.parse_board_url(
            "https://acme.wd5.myworkdayjobs.com/External"
            "?source=LinkedIn&ref=newsletter&q=Analyst&timeType=ft_id"
        )

        self.assertEqual(source["config"]["facets"], {"timeType": ["ft_id"]})

    def test_workday_board_without_filters_sends_empty_facets(self):
        source = job_sources.parse_board_url(
            "https://acme.wd5.myworkdayjobs.com/en-US/External"
        )
        source.update(name="Acme")

        with patch.object(
            job_sources, "_request_json", return_value={"total": 0, "jobPostings": []}
        ) as request_json:
            job_sources.fetch_jobs(source)

        self.assertNotIn("facets", source["config"])
        self.assertEqual(request_json.call_args.args[1]["appliedFacets"], {})

    def test_workday_waits_two_seconds_between_result_pages(self):
        source = job_sources.parse_board_url(
            "https://acme.wd5.myworkdayjobs.com/en-US/External"
        )
        source.update(name="Acme")
        first_page = {
            "total": 21,
            "jobPostings": [{
                "id": f"R{index}",
                "title": f"Analyst {index}",
                "locationsText": "Remote",
                "externalPath": f"/job/analyst/R{index}",
            } for index in range(20)],
        }
        second_page = {
            "total": 21,
            "jobPostings": [{
                "id": "R20",
                "title": "Analyst 20",
                "locationsText": "Remote",
                "externalPath": "/job/analyst/R20",
            }],
        }

        with patch.object(
            job_sources, "_request_json", side_effect=[first_page, second_page]
        ), patch.object(job_sources.time, "sleep") as sleep:
            jobs, complete = job_sources.fetch_jobs(source)

        self.assertTrue(complete)
        self.assertEqual(len(jobs), 21)
        sleep.assert_has_calls([call(2)])
        self.assertEqual(sleep.call_count, 1)

    def test_workday_searches_multiple_terms_and_deduplicates_results(self):
        source = job_sources.parse_board_url(
            "https://acme.wd5.myworkdayjobs.com/en-US/External"
        )
        source.update(name="Acme")
        analyst_page = {
            "total": 1,
            "jobPostings": [{
                "id": "shared-job",
                "title": "Business Analyst",
                "locationsText": "Remote",
                "externalPath": "/job/analyst/shared-job",
            }],
        }
        supply_chain_page = {
            "total": 2,
            "jobPostings": [{
                "id": "shared-job",
                "title": "Business Analyst",
                "locationsText": "Remote",
                "externalPath": "/job/analyst/shared-job",
            }, {
                "id": "supply-chain-job",
                "title": "Supply Chain Analyst",
                "locationsText": "New Jersey",
                "externalPath": "/job/supply-chain/supply-chain-job",
            }],
        }

        with patch.object(
            job_sources, "_request_json", side_effect=[analyst_page, supply_chain_page]
        ) as request_json, patch.object(job_sources.time, "sleep") as sleep:
            jobs, complete = job_sources.fetch_jobs(
                source,
                server_search="Analyst\nSupply Chain\nanalyst",
            )

        self.assertTrue(complete)
        self.assertEqual({job["external_id"] for job in jobs}, {
            "shared-job", "supply-chain-job",
        })
        self.assertEqual(
            [call.args[1]["searchText"] for call in request_json.call_args_list],
            ["Analyst", "Supply Chain"],
        )
        sleep.assert_called_once_with(15)

    def test_rate_limit_error_uses_retry_after_header(self):
        headers = Message()
        headers["Retry-After"] = "120"
        error = HTTPError("https://example.com/jobs", 429, "Too Many Requests", headers, None)

        with patch.object(job_sources, "build_opener") as build_opener:
            build_opener.return_value.open.side_effect = error
            with self.assertRaises(job_sources.JobSourceRateLimitError) as raised:
                job_sources._request_json("https://example.com/jobs")

        self.assertEqual(raised.exception.retry_after_seconds, 120)

    def test_pnc_phenom_search_results_normalize_and_paginate_public_jobs(self):
        source = job_sources.parse_board_url(
            "https://careers.pnc.com/global/en/search-results?keywords=Analyst"
        )
        source["name"] = "PNC"

        def result_page(postings, total):
            return f"phApp.ddo = {json.dumps({'eagerLoadRefineSearch': {'status': 'success', 'totalHits': total, 'data': {'jobs': postings}}})};"

        first_page = [{
            "jobSeqNo": f"PNC1GLOBALR{index}",
            "jobId": f"R{index}",
            "title": f"Analyst {index}",
            "cityStateCountry": "East Brunswick, New Jersey, United States of America",
            "applyUrl": f"https://pnc.wd5.myworkdayjobs.com/External/job/R{index}/apply",
            "postedDate": "2026-12-16T00:00:00.000+0000",
        } for index in range(10)]
        second_page = [{
            "jobSeqNo": "PNC1GLOBALR10",
            "jobId": "R10",
            "title": "Business Analyst",
            "cityStateCountry": "Cranbury, New Jersey, United States of America",
            "applyUrl": "https://pnc.wd5.myworkdayjobs.com/External/job/R10/apply",
            "postedDate": "2026-12-17T00:00:00.000+0000",
        }]

        with patch.object(
            job_sources,
            "_request_text",
            side_effect=[result_page(first_page, 11), result_page(second_page, 11)],
        ) as request_text, patch.object(job_sources.time, "sleep") as sleep:
            jobs, complete = job_sources.fetch_jobs(source, server_search="Analyst")

        self.assertTrue(complete)
        self.assertEqual(len(jobs), 11)
        self.assertEqual(jobs[-1]["title"], "Business Analyst")
        self.assertEqual(jobs[-1]["location"], "Cranbury, New Jersey, United States of America")
        self.assertEqual(jobs[-1]["post_date"], "2026-12-17")
        self.assertEqual(jobs[-1]["provider"], "phenom")
        self.assertEqual(
            [call.args[0].split("?")[1] for call in request_text.call_args_list],
            ["keywords=Analyst&from=0&s=1", "keywords=Analyst&from=10&s=1"],
        )
        sleep.assert_called_once_with(2)

    def test_pnc_search_url_can_be_blank_to_search_all(self):
        source = job_sources.parse_board_url(
            "https://careers.pnc.com/global/en/search-results"
        )
        source["name"] = "PNC"
        page = 'phApp.ddo = {"eagerLoadRefineSearch":{"totalHits":0,"data":{"jobs":[]}}};'

        with patch.object(job_sources, "_request_text", return_value=page) as request_text:
            jobs, complete = job_sources.fetch_jobs(source)

        self.assertTrue(complete)
        self.assertEqual(jobs, [])
        self.assertEqual(request_text.call_args.args[0].split("?")[1], "from=0&s=1")

    def test_non_workday_server_search_filters_downloaded_feed_locally(self):
        source = job_sources.parse_board_url("https://boards.greenhouse.io/acme")
        source["name"] = "Acme"
        response = {
            "jobs": [{
                "id": 1,
                "title": "Supply Chain Analyst",
                "location": {"name": "New Jersey"},
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
            }, {
                "id": 2,
                "title": "Software Engineer",
                "location": {"name": "Remote"},
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/2",
            }],
        }

        with patch.object(job_sources, "_request_json", return_value=response):
            jobs, complete = job_sources.fetch_jobs(
                source, server_search="Analyst\nSupply Chain"
            )

        self.assertTrue(complete)
        self.assertEqual([job["external_id"] for job in jobs], ["1"])

    def test_rejects_non_https_and_unsupported_source_urls(self):
        for url in ("http://jobs.lever.co/acme", "https://example.com/careers"):
            with self.subTest(url=url), self.assertRaises(job_sources.JobSourceError):
                job_sources.parse_board_url(url)


if __name__ == "__main__":
    unittest.main()
