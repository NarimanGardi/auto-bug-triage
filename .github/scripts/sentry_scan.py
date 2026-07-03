#!/usr/bin/env python3
"""
Sentry -> GitHub issue sync (Routine 1).

Reads .github/fleet-config.yml, fetches unresolved Sentry issues for each
configured project, and creates GitHub issues for new ones.

Dedup strategy
--------------
Each GitHub issue body contains a `Sentry-ID: <shortId>` marker. Before
creating any issues, we fetch ALL repo issues labeled `auto-bug` (state=all)
via the Issues List API and build an in-memory set of seen Sentry-IDs.

We use the List API (not Search API) because GitHub Search has indexing
lag of minutes-to-hours, which previously caused this script to create
duplicate issues on every hourly run -- the just-created issue wasn't yet
searchable, so the dedup check returned false negatives.

Required env vars (provided by the workflow):
  SENTRY_AUTH_TOKEN   Sentry personal/internal-integration token
  GITHUB_TOKEN        GitHub PAT with issues:write on this repo
  GITHUB_REPOSITORY   "owner/name" (auto-set by GitHub Actions)
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

SENTRY_ID_RE = re.compile(r"\*\*Sentry-ID:\*\*\s*(\S+)")
DEDUP_LABEL = "auto-bug"
DEDUP_MAX_PAGES = 20  # 100/page * 20 = 2000 issue cap, plenty of headroom

SENTRY_API = "https://sentry.io/api/0"
SENTRY_TOKEN = os.environ["SENTRY_AUTH_TOKEN"]
GH_TOKEN = os.environ["GITHUB_TOKEN"]
REPO = os.environ["GITHUB_REPOSITORY"]
CONFIG_PATH = Path(".github/fleet-config.yml")


def http(method: str, url: str, headers: dict, body: dict | None = None):
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = r.read()
            return r.status, (json.loads(payload) if payload else None)
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            parsed = json.loads(payload) if payload else None
        except json.JSONDecodeError:
            parsed = {"raw": payload.decode("utf-8", "replace")}
        return e.code, parsed


def fetch_sentry_issues(org: str, project: str) -> list[dict]:
    url = (
        f"{SENTRY_API}/projects/{org}/{project}/issues/"
        f"?query=is%3Aunresolved&limit=50"
    )
    status, data = http("GET", url, {"Authorization": f"Bearer {SENTRY_TOKEN}"})
    if status != 200:
        print(f"::error::Sentry API failed for {project}: {status} {data}")
        sys.exit(1)
    return data or []


def load_seen_sentry_ids() -> set[str]:
    """Fetch every auto-bug issue (open + closed) and extract Sentry-IDs from
    bodies. Uses the Issues List API rather than Search to avoid indexing lag.
    """
    seen: set[str] = set()
    headers = {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    for page in range(1, DEDUP_MAX_PAGES + 1):
        url = (
            f"https://api.github.com/repos/{REPO}/issues"
            f"?state=all&labels={DEDUP_LABEL}&per_page=100&page={page}"
        )
        status, data = http("GET", url, headers)
        if status != 200 or not isinstance(data, list):
            print(f"::warning::Issues list page {page} failed: {status} {data}")
            break
        if not data:
            break
        for item in data:
            # The Issues List API returns PRs too; skip them.
            if item.get("pull_request"):
                continue
            body = item.get("body") or ""
            match = SENTRY_ID_RE.search(body)
            if match:
                seen.add(match.group(1))
        if len(data) < 100:
            break
    return seen


def create_gh_issue(
    title: str, body: str, labels: list[str], assignees: list[str]
) -> dict | None:
    url = f"https://api.github.com/repos/{REPO}/issues"
    status, data = http(
        "POST",
        url,
        {
            "Authorization": f"Bearer {GH_TOKEN}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
        body={
            "title": title,
            "body": body,
            "labels": labels,
            "assignees": assignees,
        },
    )
    if status not in (200, 201):
        print(f"::error::GitHub create issue failed: {status} {data}")
        return None
    return data


def render_body(sentry_org: str, project_slug: str, issue: dict) -> str:
    short_id = issue.get("shortId", "?")
    perma = issue.get("permalink", "")
    count = issue.get("count", "?")
    user_count = issue.get("userCount", "?")
    last_seen = issue.get("lastSeen", "?")
    culprit = issue.get("culprit") or ""
    metadata = issue.get("metadata") or {}
    err_type = metadata.get("type", "")
    err_value = metadata.get("value", "")

    return (
        "<!-- managed by sentry-fleet-scan workflow; do not edit the marker below -->\n"
        f"**Sentry-ID:** {short_id}\n\n"
        f"**Source:** [{sentry_org}/{project_slug}]({perma})\n"
        f"**Type:** `{err_type}`\n"
        f"**Message:** `{err_value}`\n"
        f"**Culprit:** `{culprit}`\n"
        f"**Occurrences:** {count}\n"
        f"**Users affected:** {user_count}\n"
        f"**Last seen:** {last_seen}\n\n"
        "---\n\n"
        f"View full event in Sentry: {perma}\n\n"
        "> Filed automatically by the Sentry fleet scan workflow.\n"
        "> Resolving this GitHub issue does NOT resolve it in Sentry.\n"
    )


def main() -> None:
    if not CONFIG_PATH.exists():
        print(f"::error::Config not found at {CONFIG_PATH}")
        sys.exit(1)

    cfg = yaml.safe_load(CONFIG_PATH.read_text())
    org = cfg["sentry_org"]
    defaults = cfg.get("defaults", {}) or {}
    default_min_count = int(defaults.get("min_event_count", 5))
    default_min_users = int(defaults.get("min_users_affected", 1))
    base_labels = list(defaults.get("base_labels", []))
    assignees = list(defaults.get("assignees", []))

    summary = {"checked": 0, "below_threshold": 0, "duplicate": 0, "created": 0}

    seen = load_seen_sentry_ids()
    print(f"Loaded {len(seen)} previously-seen Sentry-IDs from auto-bug issues")

    for proj in cfg.get("projects", []):
        slug = proj["sentry_project"]
        labels = base_labels + list(proj.get("extra_labels", []))

        # Per-project threshold overrides; fall back to defaults if not set.
        # Useful for services that don't have user context (queue workers,
        # MQTT brokers, cron, webhooks) where requiring `min_users_affected
        # >= 1` would filter out every error.
        proj_min_count = int(proj.get("min_event_count", default_min_count))
        proj_min_users = int(proj.get("min_users_affected", default_min_users))

        print(
            f"\n=== Scanning {slug} "
            f"(thresholds: events>={proj_min_count}, users>={proj_min_users}) ==="
        )
        issues = fetch_sentry_issues(org, slug)
        for issue in issues:
            summary["checked"] += 1
            short_id = issue.get("shortId", "")
            count = int(issue.get("count", 0) or 0)
            user_count = int(issue.get("userCount", 0) or 0)

            if count < proj_min_count or user_count < proj_min_users:
                summary["below_threshold"] += 1
                continue

            if short_id in seen:
                summary["duplicate"] += 1
                continue

            title = f"[{slug}] {(issue.get('title') or short_id)[:200]}"
            body = render_body(org, slug, issue)
            created = create_gh_issue(title, body, labels, assignees)
            if created:
                print(f"  created #{created['number']}: {title}")
                summary["created"] += 1
                # Add to the seen-set so a duplicate within the same scan
                # (e.g. the same Sentry-ID under two projects) is caught.
                seen.add(short_id)

    print("\n=== Summary ===")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
