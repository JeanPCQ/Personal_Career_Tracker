import datetime as dt
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app as tracker


class JobHuntingTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        data_dir = Path(self.temporary_directory.name) / "job-data"
        self.saved_state = {
            name: getattr(tracker, name)
            for name in (
                "DATA_DIR", "FILES_DIR", "DB_PATH", "STORAGE_CONFIGURED",
                "STORAGE_ERROR", "STORAGE_INITIALIZED",
            )
        }
        tracker.DATA_DIR = data_dir
        tracker.FILES_DIR = data_dir / "files"
        tracker.DB_PATH = data_dir / "jobs.db"
        tracker.STORAGE_CONFIGURED = True
        tracker.STORAGE_ERROR = None
        tracker.STORAGE_INITIALIZED = False
        tracker.init_db(data_dir)
        tracker.STORAGE_INITIALIZED = True
        self.addCleanup(self.restore_storage_state)
        self.client = tracker.app.test_client()

    def restore_storage_state(self):
        for name, value in self.saved_state.items():
            setattr(tracker, name, value)

    def add_job_opening(self, **extra):
        source = self.client.post("/api/job-hunting/sources", json={
            "name": "Example Co",
            "source_url": "https://boards.greenhouse.io/example",
        }).get_json()
        fetched = [{
            "external_id": "example-analyst",
            "provider": "greenhouse",
            "company": "Example Co",
            "title": "Analyst",
            "location": extra.get("location", "Remote"),
            "post_date": extra.get("post_date"),
            "job_url": extra.get("job_url", "https://example.com/jobs/analyst"),
        }]
        with patch.object(tracker, "fetch_jobs", return_value=(fetched, True)):
            response = self.client.post(f"/api/job-hunting/sources/{source['id']}/refresh")
        self.assertEqual(response.status_code, 200)
        return self.client.get("/api/job-hunting/jobs").get_json()[0]

    def test_marking_opening_applied_creates_application_and_log(self):
        job = self.add_job_opening(post_date="2026-12-01", location="Remote")

        response = self.client.post(f"/api/job-hunting/jobs/{job['id']}/apply")

        self.assertEqual(response.status_code, 200)
        application = response.get_json()["application"]
        self.assertEqual(application["status"], "Applied")
        self.assertEqual(application["applied_date"], dt.date.today().isoformat())
        self.assertEqual(application["post_date"], "2026-12-01")
        self.assertEqual(len(application["logs"]), 1)
        self.assertIn("Applied via Job Hunting (Greenhouse)", application["logs"][0]["notes"])
        jobs = self.client.get("/api/job-hunting/jobs").get_json()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["id"], job["id"])
        self.assertEqual(jobs[0]["application_id"], application["id"])
        self.assertEqual(jobs[0]["status"], "Applied")

        repeated = self.client.post(f"/api/job-hunting/jobs/{job['id']}/apply")
        self.assertEqual(repeated.status_code, 200)
        self.assertFalse(repeated.get_json()["created"])
        self.assertEqual(repeated.get_json()["application"]["id"], application["id"])
        self.assertEqual(len(repeated.get_json()["application"]["logs"]), 1)

    def test_marking_duplicate_url_applied_reuses_existing_application_without_changing_status(self):
        existing = self.client.post("/api/applications", json={
            "company": "Example Co",
            "title": "Analyst",
            "status": "Rejected",
            "job_url": "https://example.com/jobs/analyst",
        }).get_json()
        job = self.add_job_opening()

        response = self.client.post(f"/api/job-hunting/jobs/{job['id']}/apply")

        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertFalse(result["created"])
        self.assertEqual(result["application"]["id"], existing["id"])
        self.assertEqual(result["application"]["status"], "Rejected")
        self.assertEqual(result["application"]["logs"], [])
        linked_job = self.client.get("/api/job-hunting/jobs").get_json()[0]
        self.assertEqual(linked_job["id"], job["id"])
        self.assertEqual(linked_job["application_id"], existing["id"])
        self.assertEqual(linked_job["status"], "Rejected")

    def test_linking_opening_to_existing_application_does_not_create_or_change_application(self):
        existing = self.client.post("/api/applications", json={
            "company": "Example Co",
            "title": "Analyst",
            "status": "Interviewing",
            "applied_date": "2026-11-20",
            "initial_log": "Interview scheduled",
        }).get_json()
        job = self.add_job_opening()

        response = self.client.post(
            f"/api/job-hunting/jobs/{job['id']}/link",
            json={"application_id": existing["id"]},
        )

        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertTrue(result["linked"])
        self.assertEqual(result["application"]["id"], existing["id"])
        self.assertEqual(result["application"]["status"], "Interviewing")
        self.assertEqual(result["application"]["applied_date"], "2026-11-20")
        self.assertEqual(result["application"]["logs"], existing["logs"])
        self.assertEqual(len(self.client.get("/api/applications").get_json()), 1)
        linked_job = self.client.get("/api/job-hunting/jobs").get_json()[0]
        self.assertEqual(linked_job["application_id"], existing["id"])
        self.assertEqual(linked_job["status"], "Interviewing")

    def test_linking_requires_an_existing_application_and_an_opening(self):
        job = self.add_job_opening()

        missing_application = self.client.post(
            f"/api/job-hunting/jobs/{job['id']}/link",
            json={"application_id": 999},
        )
        self.assertEqual(missing_application.status_code, 404)

        self.client.post(f"/api/job-hunting/jobs/{job['id']}/apply")
        already_linked = self.client.post(
            f"/api/job-hunting/jobs/{job['id']}/link",
            json={"application_id": 999},
        )
        self.assertEqual(already_linked.status_code, 409)

    def test_manual_job_hunting_listings_are_not_accepted(self):
        response = self.client.post("/api/job-hunting/jobs", json={
            "company": "Example Co",
            "title": "Analyst",
        })

        self.assertEqual(response.status_code, 405)
        self.assertEqual(self.client.get("/api/job-hunting/jobs").get_json(), [])

    def test_custom_criteria_are_saved_and_used_by_refresh(self):
        source = self.client.post("/api/job-hunting/sources", json={
            "name": "Acme",
            "source_url": "https://boards.greenhouse.io/acme",
            "server_search": "Analyst",
        }).get_json()
        criteria_response = self.client.put("/api/job-hunting/criteria", json={
            "title_terms": "Data Engineer\nSQL",
            "locations": "New York\nRemote",
        })
        fetched = [{
            "external_id": f"job-{index}",
            "provider": "greenhouse",
            "company": "Acme",
            "title": title,
            "location": location,
            "post_date": None,
            "job_url": f"https://boards.greenhouse.io/acme/jobs/{index}",
        } for index, (title, location) in enumerate([
            ("Senior Data Engineer", "New York, NY"),
            ("Data Engineer", "California"),
            ("Marketing Manager", "Remote"),
            ("SQL Analyst", "Remote"),
            ("SQL Engineer", "Albany, NY"),
        ])]

        with patch.object(tracker, "fetch_jobs", return_value=(fetched, True)) as fetch:
            refresh = self.client.post(f"/api/job-hunting/sources/{source['id']}/refresh")

        self.assertEqual(criteria_response.status_code, 200)
        self.assertEqual(criteria_response.get_json()["title_terms"], ["Data Engineer", "SQL"])
        self.assertEqual(criteria_response.get_json()["locations"], ["New York", "Remote"])
        self.assertNotIn("workday_search_text", criteria_response.get_json())
        self.assertEqual(refresh.status_code, 200)
        self.assertEqual(refresh.get_json()["found"], 2)
        self.assertEqual(refresh.get_json()["discarded"], 3)
        self.assertEqual(fetch.call_args.kwargs["server_search"], "Analyst")
        self.assertEqual(
            {job["external_id"] for job in self.client.get("/api/job-hunting/jobs").get_json()},
            {"job-0", "job-3"},
        )

        tracker.init_db(tracker.DATA_DIR)
        self.assertEqual(self.client.get("/api/job-hunting/criteria").get_json(), {
            "title_terms": ["Data Engineer", "SQL"],
            "locations": ["New York", "Remote"],
        })

    def test_company_server_search_can_be_updated_or_cleared(self):
        source = self.client.post("/api/job-hunting/sources", json={
            "name": "Acme",
            "source_url": "https://boards.greenhouse.io/acme",
            "server_search": "Analyst\nSupply Chain",
        }).get_json()

        updated = self.client.patch(
            f"/api/job-hunting/sources/{source['id']}",
            json={"server_search": ""},
        )

        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.get_json()["server_search"], "")
        self.assertEqual(
            self.client.get("/api/job-hunting/sources").get_json()[0]["server_search"],
            "",
        )

    def test_company_name_and_board_can_be_edited(self):
        source = self.client.post("/api/job-hunting/sources", json={
            "name": "Acme",
            "source_url": "https://boards.greenhouse.io/acme",
        }).get_json()

        updated = self.client.patch(f"/api/job-hunting/sources/{source['id']}", json={
            "name": "Acme Corp",
            "source_url": "https://jobs.lever.co/acmecorp",
            "server_search": "Analyst",
        })

        self.assertEqual(updated.status_code, 200)
        data = updated.get_json()
        self.assertEqual(data["id"], source["id"])
        self.assertEqual(data["name"], "Acme Corp")
        self.assertEqual(data["provider"], "lever")
        self.assertEqual(data["server_search"], "Analyst")

    def test_company_board_edit_rejects_board_tracked_by_another_company(self):
        self.client.post("/api/job-hunting/sources", json={
            "name": "Acme", "source_url": "https://boards.greenhouse.io/acme",
        })
        other = self.client.post("/api/job-hunting/sources", json={
            "name": "Beta", "source_url": "https://boards.greenhouse.io/beta",
        }).get_json()

        clash = self.client.patch(f"/api/job-hunting/sources/{other['id']}", json={
            "source_url": "https://boards.greenhouse.io/acme",
        })

        self.assertEqual(clash.status_code, 409)

    def workday_posting(self, external_id, title, location):
        return {
            "external_id": external_id,
            "provider": "workday",
            "company": "QVC",
            "title": title,
            "location": location,
            "post_date": None,
            "job_url": f"https://qvc.wd5.myworkdayjobs.com/QRG/job/{external_id}",
        }

    def test_location_filtered_workday_board_keeps_multi_location_jobs(self):
        filtered = self.client.post("/api/job-hunting/sources", json={
            "name": "QVC",
            "source_url": "https://qvc.wd5.myworkdayjobs.com/QRG"
                          "?locations=4c5f10f6363c0125d00c4d3eb201684f",
        }).get_json()
        unfiltered = self.client.post("/api/job-hunting/sources", json={
            "name": "Acme",
            "source_url": "https://acme.wd5.myworkdayjobs.com/External",
        }).get_json()
        postings = [
            self.workday_posting("R1", "Marketing Analyst", "2 Locations"),
            self.workday_posting("R2", "Store Associate", "2 Locations"),
        ]

        with patch.object(tracker, "fetch_jobs", return_value=(postings, True)):
            kept = self.client.post(f"/api/job-hunting/sources/{filtered['id']}/refresh")
            dropped = self.client.post(f"/api/job-hunting/sources/{unfiltered['id']}/refresh")

        # Title terms still apply; only the location check is left to the board.
        self.assertEqual(kept.get_json()["found"], 1)
        self.assertEqual(dropped.get_json()["found"], 0)
        saved = self.client.put("/api/job-hunting/criteria", json={
            "title_terms": "Analyst", "locations": "New Jersey",
        })
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(
            [job["title"] for job in self.client.get("/api/job-hunting/jobs").get_json()],
            ["Marketing Analyst"],
        )

    def test_refresh_reads_filters_from_saved_url_for_older_boards(self):
        url = ("https://qvc.wd5.myworkdayjobs.com/QRG"
               "?locations=4c5f10f6363c0125d00c4d3eb201684f")
        source = self.client.post("/api/job-hunting/sources", json={
            "name": "QVC", "source_url": url,
        }).get_json()
        with tracker.app.app_context():
            conn = tracker.db()
            # As stored before URL filters were kept.
            conn.execute(
                "UPDATE job_hunt_sources SET config_json = ? WHERE id = ?",
                ('{"tenant": "qvc", "host": "wd5", "domain": "myworkdayjobs", "board": "QRG"}',
                 source["id"]),
            )
            conn.commit()

        with patch.object(tracker, "fetch_jobs", return_value=([], True)) as fetch:
            self.client.post(f"/api/job-hunting/sources/{source['id']}/refresh")

        self.assertEqual(fetch.call_args.args[0]["config"]["facets"], {
            "locations": ["4c5f10f6363c0125d00c4d3eb201684f"],
        })

    def test_editing_criteria_prunes_listings_but_preserves_application(self):
        job = self.add_job_opening()
        self.client.post(f"/api/job-hunting/jobs/{job['id']}/apply")

        response = self.client.put("/api/job-hunting/criteria", json={
            "title_terms": "Database",
            "locations": "New Jersey",
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["discarded"], 1)
        self.assertEqual(self.client.get("/api/job-hunting/jobs").get_json(), [])
        self.assertEqual(len(self.client.get("/api/applications").get_json()), 1)

    def test_database_migration_adds_phenom_provider_without_losing_job_links(self):
        legacy_dir = Path(self.temporary_directory.name) / "legacy-data"
        legacy_dir.mkdir()
        legacy_schema = tracker.SCHEMA.replace(", 'phenom'", "").replace(
            "    rate_limited_until REAL,\n", ""
        ).replace("    server_search   TEXT NOT NULL DEFAULT '',\n", "").replace(
            "    locations       TEXT NOT NULL,\n",
            "    locations       TEXT NOT NULL,\n"
            "    workday_search_text TEXT NOT NULL DEFAULT '',\n",
        )
        with sqlite3.connect(legacy_dir / "jobs.db") as conn:
            conn.executescript(legacy_schema)
            conn.execute(
                """INSERT INTO job_hunt_criteria
                   (id, title_terms, locations, workday_search_text, updated_at)
                   VALUES (1, '["Analyst"]', '["Remote"]', 'Analyst\nSupply Chain', ?)""",
                (tracker.now(),),
            )
            conn.execute(
                """INSERT INTO job_hunt_sources
                   (id, name, provider, board_key, source_url, config_json, active,
                    last_checked_at, last_error, created_at)
                   VALUES (1, 'Acme', 'greenhouse', 'acme',
                           'https://boards.greenhouse.io/acme', '{}', 1, NULL, '', ?)""",
                (tracker.now(),),
            )
            conn.execute(
                """INSERT INTO job_hunt_sources
                   (id, name, provider, board_key, source_url, config_json, active,
                    last_checked_at, last_error, created_at)
                   VALUES (2, 'Workday Co', 'workday', 'workday-key',
                           'https://workday.example/board',
                           '{"tenant":"workday","host":"wd5","domain":"myworkdayjobs","board":"External"}',
                           1, NULL, '', ?)""",
                (tracker.now(),),
            )
            conn.execute(
                """INSERT INTO job_hunt_jobs
                   (id, source_id, external_id, provider, company, title, location,
                    post_date, job_url, first_seen_at, last_seen_at, is_open)
                   VALUES (1, 1, 'job-1', 'greenhouse', 'Acme', 'Analyst', 'Remote',
                           NULL, 'https://boards.greenhouse.io/acme/jobs/1', ?, ?, 1)""",
                (tracker.now(), tracker.now()),
            )

        tracker.init_db(legacy_dir)

        with sqlite3.connect(legacy_dir / "jobs.db") as conn:
            source = conn.execute(
                "SELECT provider FROM job_hunt_sources WHERE id = 1"
            ).fetchone()
            workday_search = conn.execute(
                "SELECT server_search FROM job_hunt_sources WHERE id = 2"
            ).fetchone()[0]
            job = conn.execute(
                "SELECT source_id, external_id FROM job_hunt_jobs WHERE id = 1"
            ).fetchone()
            conn.execute(
                """INSERT INTO job_hunt_sources
                   (name, provider, board_key, source_url, created_at)
                   VALUES ('PNC', 'phenom', 'pnc', 'https://careers.pnc.com/global/en/search-results?keywords=Analyst', ?)""",
                (tracker.now(),),
            )
            foreign_key_errors = conn.execute("PRAGMA foreign_key_check").fetchall()

        self.assertEqual(source[0], "greenhouse")
        self.assertEqual(workday_search, "Analyst\nSupply Chain")
        self.assertEqual(tuple(job), (1, "job-1"))
        self.assertEqual(foreign_key_errors, [])

    def test_server_search_migration_preserves_existing_phenom_keyword(self):
        legacy_dir = Path(self.temporary_directory.name) / "legacy-phenom-data"
        legacy_dir.mkdir()
        legacy_schema = tracker.SCHEMA.replace(
            "    server_search   TEXT NOT NULL DEFAULT '',\n", ""
        )
        with sqlite3.connect(legacy_dir / "jobs.db") as conn:
            conn.executescript(legacy_schema)
            conn.execute(
                """INSERT INTO job_hunt_sources
                   (name, provider, board_key, source_url, config_json, created_at)
                   VALUES ('PNC', 'phenom', 'pnc', 'https://careers.pnc.com/global/en/search-results',
                           '{"host":"careers.pnc.com","search_path":"/global/en/search-results","search_text":"Analyst"}',
                           ?)""",
                (tracker.now(),),
            )

        tracker.init_db(legacy_dir)

        with sqlite3.connect(legacy_dir / "jobs.db") as conn:
            search = conn.execute(
                "SELECT server_search FROM job_hunt_sources WHERE provider = 'phenom'"
            ).fetchone()[0]
        self.assertEqual(search, "Analyst")

    def test_criteria_cannot_be_saved_without_title_terms_or_locations(self):
        before = self.client.get("/api/job-hunting/criteria").get_json()

        response = self.client.put("/api/job-hunting/criteria", json={
            "title_terms": "  ",
            "locations": "Remote",
        })

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get("/api/job-hunting/criteria").get_json(), before)

    def test_refresh_keeps_only_matching_title_and_location_combinations(self):
        source = self.client.post("/api/job-hunting/sources", json={
            "name": "Acme",
            "source_url": "https://boards.greenhouse.io/acme",
        }).get_json()
        titles_and_locations = [
            ("Analyst", "Newark, NJ", True),
            ("SQL Developer", "New Jersey", True),
            ("Database Administrator", "Remote - US", True),
            ("Power BI Analyst", "Jersey City, N.J.", True),
            ("Software Engineer", "Remote", True),
            ("Supply Chain Analyst", "New Jersey", True),
            ("Buyer", "Remote, United States", True),
            ("Planner", "Remote", True),
            ("Purchasing Manager", "New Jersey", True),
            ("Buyer", "New York, NY", False),
            ("Marketing Manager", "Remote", False),
            ("Support Engineer", "California", False),
        ]
        fetched = [{
            "external_id": f"job-{index}",
            "provider": "greenhouse",
            "company": "Acme",
            "title": title,
            "location": location,
            "post_date": None,
            "job_url": f"https://boards.greenhouse.io/acme/jobs/{index}",
        } for index, (title, location, _expected) in enumerate(titles_and_locations)]

        with patch.object(tracker, "fetch_jobs", return_value=(fetched, True)):
            response = self.client.post(f"/api/job-hunting/sources/{source['id']}/refresh")

        result = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(result["found"], 9)
        self.assertEqual(result["discarded"], 3)
        jobs = self.client.get("/api/job-hunting/jobs").get_json()
        self.assertEqual(
            {job["external_id"] for job in jobs},
            {f"job-{index}" for index, (_title, _location, keep) in enumerate(titles_and_locations) if keep},
        )

    def test_nonmatching_refresh_discards_listing_but_preserves_application(self):
        job = self.add_job_opening()
        application = self.client.post(f"/api/job-hunting/jobs/{job['id']}/apply").get_json()["application"]
        source_id = job["source_id"]
        fetched = [{
            "external_id": job["external_id"],
            "provider": "greenhouse",
            "company": "Example Co",
            "title": "Marketing Manager",
            "location": "New York, NY",
            "post_date": None,
            "job_url": job["job_url"],
        }]

        with patch.object(tracker, "fetch_jobs", return_value=(fetched, True)):
            response = self.client.post(f"/api/job-hunting/sources/{source_id}/refresh")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["discarded"], 1)
        self.assertEqual(self.client.get("/api/job-hunting/jobs").get_json(), [])
        self.assertEqual(len(self.client.get("/api/applications").get_json()), 1)
        with tracker.app.app_context():
            count = tracker.db().execute("SELECT COUNT(*) FROM job_hunt_jobs").fetchone()[0]
        self.assertEqual(count, 0)

    def test_database_initialization_prunes_nonmatching_listings_only(self):
        job = self.add_job_opening()
        self.client.post(f"/api/job-hunting/jobs/{job['id']}/apply")
        with tracker.app.app_context():
            conn = tracker.db()
            conn.execute(
                "UPDATE job_hunt_jobs SET title = ?, location = ? WHERE id = ?",
                ("Marketing Manager", "New York, NY", job["id"]),
            )
            conn.commit()

        tracker.init_db(tracker.DATA_DIR)

        self.assertEqual(self.client.get("/api/job-hunting/jobs").get_json(), [])
        self.assertEqual(len(self.client.get("/api/applications").get_json()), 1)

    def test_refresh_stores_provider_openings(self):
        source = self.client.post("/api/job-hunting/sources", json={
            "name": "Acme",
            "source_url": "https://boards.greenhouse.io/acme",
        }).get_json()
        fetched = [{
            "external_id": "job-1",
            "company": "Acme",
            "title": "Engineer",
            "location": "Remote",
            "post_date": None,
            "job_url": "https://boards.greenhouse.io/acme/jobs/job-1",
            "provider": "greenhouse",
        }]

        with patch.object(tracker, "fetch_jobs", return_value=(fetched, True)):
            response = self.client.post(f"/api/job-hunting/sources/{source['id']}/refresh")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["new"], 1)
        jobs = self.client.get("/api/job-hunting/jobs").get_json()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source"], "Greenhouse")
        self.assertEqual(jobs[0]["company"], "Acme")

    def test_pnc_phenom_source_refreshes_and_stores_public_postings(self):
        source_response = self.client.post("/api/job-hunting/sources", json={
            "name": "PNC",
            "source_url": "https://careers.pnc.com/global/en/search-results?keywords=Analyst",
        })
        self.assertEqual(source_response.status_code, 201)
        source = source_response.get_json()
        self.assertEqual(source["provider_label"], "Phenom")
        fetched = [{
            "external_id": "PNC1GLOBALR244520",
            "provider": "phenom",
            "company": "PNC",
            "title": "Business Analyst",
            "location": "East Brunswick, New Jersey, United States of America",
            "post_date": "2026-12-16",
            "job_url": "https://pnc.wd5.myworkdayjobs.com/External/job/R244520/apply",
        }]

        with patch.object(tracker, "fetch_jobs", return_value=(fetched, True)) as fetch:
            response = self.client.post(
                f"/api/job-hunting/sources/{source['id']}/refresh"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(fetch.call_args.kwargs["server_search"], "Analyst")
        jobs = self.client.get("/api/job-hunting/jobs").get_json()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source"], "Phenom")
        self.assertEqual(jobs[0]["title"], "Business Analyst")
        self.assertEqual(jobs[0]["job_url"], fetched[0]["job_url"])

    def test_refresh_persists_rate_limit_cooldown_without_retry_after(self):
        source = self.client.post("/api/job-hunting/sources", json={
            "name": "Acme",
            "source_url": "https://boards.greenhouse.io/acme",
        }).get_json()

        with patch.object(
            tracker,
            "fetch_jobs",
            side_effect=tracker.JobSourceRateLimitError(
                "The job board is rate-limiting requests. Try again later."
            ),
        ) as fetch:
            first_response = self.client.post(
                f"/api/job-hunting/sources/{source['id']}/refresh"
            )
            second_response = self.client.post(
                f"/api/job-hunting/sources/{source['id']}/refresh"
            )

        self.assertEqual(first_response.status_code, 502)
        self.assertIn("15 minutes", first_response.get_json()["error"])
        self.assertEqual(second_response.status_code, 429)
        self.assertIn("15 minutes", second_response.get_json()["error"])
        self.assertEqual(fetch.call_count, 1)
        with tracker.app.app_context():
            rate_limited_until = tracker.db().execute(
                "SELECT rate_limited_until FROM job_hunt_sources WHERE id = ?",
                (source["id"],),
            ).fetchone()[0]
        self.assertGreater(rate_limited_until, time.time())

    def test_incomplete_refresh_does_not_close_unseen_openings(self):
        source = self.client.post("/api/job-hunting/sources", json={
            "name": "Acme",
            "source_url": "https://boards.greenhouse.io/acme",
        }).get_json()
        fetched = [{
            "external_id": "job-1",
            "company": "Acme",
            "title": "Engineer",
            "location": "Remote",
            "post_date": None,
            "job_url": "https://boards.greenhouse.io/acme/jobs/job-1",
            "provider": "greenhouse",
        }]

        with patch.object(tracker, "fetch_jobs", return_value=(fetched, True)):
            self.client.post(f"/api/job-hunting/sources/{source['id']}/refresh")
        with patch.object(tracker, "fetch_jobs", return_value=([], False)):
            response = self.client.post(f"/api/job-hunting/sources/{source['id']}/refresh")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.client.get("/api/job-hunting/jobs").get_json()), 1)


if __name__ == "__main__":
    unittest.main()
