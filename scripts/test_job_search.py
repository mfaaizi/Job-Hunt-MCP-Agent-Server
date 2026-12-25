"""Offline checks with a temporary database. Run python scripts/test_job_search.py."""
import sys
from contextlib import ExitStack
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlmodel import create_engine

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.config import settings
from server.db import session
from server.tools.job_search import get_job_details, search_jobs, search_us_jobs


def response(payload):
    return httpx.Response(200, json=payload, request=httpx.Request("GET", "https://example.org"))


class JobSearchTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(session, "_engine", engine))
        session.init_db()
        self.get = stack.enter_context(patch("server.tools.job_search.httpx.get"))
        stack.enter_context(patch.object(settings, "THEJOBSAPI_KEY", "test-key"))
        stack.enter_context(patch.object(settings, "THEJOBSAPI_MODE", "demo"))

    def test_weekly_ceiling_stays_out_of_annual_fields(self):
        self.get.return_value = response({"jobs": [{
            "id": 7, "title": "Engineer",
            "salary": {"min": 0, "max": 1500, "period": "WEEK", "currency": "USD"},
        }]})
        job = get_job_details(search_us_jobs("Engineer")["jobs"][0]["id"])
        self.assertIsNone(job["salary_min"])
        self.assertIsNone(job["salary_max"])
        self.assertEqual(job["posted_salary"], {"min": None, "max": 1500, "period": "WEEK", "currency": "USD"})

    def test_demo_dedupes_without_colliding_with_jsearch(self):
        with patch.object(settings, "JSEARCH_API_KEY", "jsearch-key"):
            self.get.return_value = response({"data": {"jobs": [{"job_id": "1", "job_title": "Nurse"}]}})
            self.assertEqual(search_jobs("Nurse")["newly_saved"], 1)
        self.get.return_value = response({"sample": {"size": 500}, "jobs": [{
            "id": 1, "title": "Engineer", "organization": "Acme", "locations": [{"label": "Denver, CO"}],
            "salary": {"min": 30, "period": "HOUR"}, "url": "https://example.org/job",
        }]})
        result = search_us_jobs("Engineer", city="Denver")
        self.assertEqual(result["sample"]["size"], 500)
        self.assertEqual(self.get.call_args.kwargs["headers"], {})
        self.assertEqual(self.get.call_args.kwargs["params"]["city"], "Denver")
        job = get_job_details(result["jobs"][0]["id"])
        self.assertEqual(job["location"], "Denver, CO")
        self.assertIsNone(job["salary_min"])
        self.assertEqual(search_us_jobs("Engineer")["already_in_database"], 1)

    def test_account_requires_key_and_keeps_demo_separate(self):
        settings.THEJOBSAPI_MODE = "account"
        with patch.object(settings, "THEJOBSAPI_KEY", ""):
            with self.assertRaises(RuntimeError):
                search_us_jobs("Engineer")
        self.get.assert_not_called()
        self.get.return_value = response({"jobs": []})
        search_us_jobs("Engineer", remote_only=True)
        self.get.assert_called_once_with(
            "https://api.thejobsapi.com/v1/jobs",
            params={"title": "Engineer", "remote": "true", "country": "US", "description": "text", "limit": "25"},
            headers={"Authorization": "Bearer test-key"}, timeout=30.0)


if __name__ == "__main__":
    unittest.main()
