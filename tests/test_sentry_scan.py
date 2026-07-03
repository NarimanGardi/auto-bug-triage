"""Offline unit tests for the pure logic in sentry_scan.py.

These cover the parts that are testable without touching Sentry or GitHub:
  - the Sentry-ID dedup marker (the round trip that the duplicate-filing bug
    was hiding in: render a body, then extract the id back out of it),
  - issue-body rendering, including safe fallbacks for missing fields,
  - per-project threshold override resolution against fleet-config.example.yml.

The live API calls (fetch_sentry_issues, create_gh_issue, load_seen_sentry_ids)
are deliberately not mocked -- there's nothing honest to assert offline.

Run:  python -m unittest discover -s tests
"""
import os
import sys
import unittest
from pathlib import Path

# sentry_scan.py reads these at import time; give it dummy values so the
# module imports in a test process that has no real secrets.
os.environ.setdefault("SENTRY_AUTH_TOKEN", "test")
os.environ.setdefault("GITHUB_TOKEN", "test")
os.environ.setdefault("GITHUB_REPOSITORY", "owner/repo")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / ".github" / "scripts"))

import yaml  # noqa: E402
import sentry_scan  # noqa: E402


class TestSentryIdMarker(unittest.TestCase):
    def test_render_then_extract_round_trips(self):
        # The dedup check only works if the regex can read back exactly what
        # render_body writes. This is the contract the whole dedup relies on.
        body = sentry_scan.render_body(
            "acme", "api-project", {"shortId": "API-7F", "permalink": "https://x"}
        )
        match = sentry_scan.SENTRY_ID_RE.search(body)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "API-7F")

    def test_no_false_match_when_marker_absent(self):
        self.assertIsNone(sentry_scan.SENTRY_ID_RE.search("just some prose"))


class TestRenderBody(unittest.TestCase):
    def test_includes_key_fields(self):
        issue = {
            "shortId": "API-1",
            "permalink": "https://sentry.io/x",
            "count": 42,
            "userCount": 7,
            "metadata": {"type": "ValueError", "value": "boom"},
            "culprit": "app/handler",
        }
        body = sentry_scan.render_body("acme", "api-project", issue)
        self.assertIn("**Sentry-ID:** API-1", body)
        self.assertIn("acme/api-project", body)
        self.assertIn("ValueError", body)
        self.assertIn("boom", body)
        self.assertIn("42", body)

    def test_missing_fields_fall_back_safely(self):
        # A sparse Sentry payload must not raise; unknown fields render as "?".
        body = sentry_scan.render_body("acme", "api-project", {})
        self.assertIn("**Sentry-ID:** ?", body)


class TestThresholdOverrides(unittest.TestCase):
    """The example config documents the two overrides that earned their keep.
    Verify the documented resolution (project value wins, else default)."""

    @classmethod
    def setUpClass(cls):
        cfg = yaml.safe_load((REPO_ROOT / "fleet-config.example.yml").read_text())
        cls.defaults = cfg["defaults"]
        cls.projects = {p["name"]: p for p in cfg["projects"]}

    def resolve(self, project, key):
        return int(self.projects[project].get(key, self.defaults[key]))

    def test_api_falls_back_to_defaults(self):
        self.assertEqual(self.resolve("api", "min_event_count"), 5)
        self.assertEqual(self.resolve("api", "min_users_affected"), 1)

    def test_worker_and_mqtt_drop_user_requirement(self):
        self.assertEqual(self.resolve("worker", "min_users_affected"), 0)
        self.assertEqual(self.resolve("mqtt", "min_users_affected"), 0)

    def test_admin_lowers_event_threshold(self):
        self.assertEqual(self.resolve("admin", "min_event_count"), 2)


if __name__ == "__main__":
    unittest.main()
