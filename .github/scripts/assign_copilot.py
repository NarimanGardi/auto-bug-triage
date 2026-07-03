#!/usr/bin/env python3
"""
Assign Copilot Coding Agent to a GitHub issue (Routine 1 v2).

Triggered by .github/workflows/sentry-assign-copilot.yml when a new issue
is opened (or labeled) with the `auto-bug` label.

Why GraphQL and not REST?
-------------------------
Copilot is a bot actor, not a regular user. The REST endpoint
  POST /repos/{owner}/{repo}/issues/{n}/assignees
silently ignores bot logins. Only the GraphQL mutation
`replaceActorsForAssignable` supports assigning bots.

Idempotency
-----------
We read the issue's current assignees first; if Copilot is already in
the list, we exit successfully without making any changes. Other
assignees are preserved (we union, not replace).

Required env vars (provided by the workflow):
  GITHUB_TOKEN         PAT with issues:write
  ISSUE_NODE_ID        GraphQL node ID of the triggering issue
                       (passed as ${{ github.event.issue.node_id }})
  GITHUB_REPOSITORY    "owner/name" (auto-set by GitHub Actions)
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

GH_TOKEN = os.environ["GITHUB_TOKEN"]
ISSUE_NODE_ID = os.environ["ISSUE_NODE_ID"]
REPO = os.environ["GITHUB_REPOSITORY"]
GRAPHQL_URL = "https://api.github.com/graphql"

# Copilot Coding Agent's bot login. As of this writing, GitHub uses the
# login `copilot-swe-agent` for the assignable bot. If GitHub renames it
# in the future, the script will print the available actors so we can
# update this constant.
COPILOT_LOGIN = "copilot-swe-agent"


def gql(query: str, variables: dict | None = None) -> dict:
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(
        GRAPHQL_URL,
        method="POST",
        headers={
            "Authorization": f"Bearer {GH_TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/vnd.github+json",
        },
        data=body,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            result = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"::error::GraphQL HTTP {e.code}: {e.read().decode('utf-8', 'replace')}")
        sys.exit(1)

    if "errors" in result:
        print(f"::error::GraphQL errors: {json.dumps(result['errors'], indent=2)}")
        sys.exit(1)

    return result["data"]


def find_copilot_actor_id() -> str:
    owner, name = REPO.split("/", 1)
    data = gql(
        """
        query($owner: String!, $name: String!) {
          repository(owner: $owner, name: $name) {
            suggestedActors(capabilities: [CAN_BE_ASSIGNED], first: 100) {
              nodes {
                login
                __typename
                ... on Bot { id }
                ... on User { id }
              }
            }
          }
        }
        """,
        {"owner": owner, "name": name},
    )

    actors = data["repository"]["suggestedActors"]["nodes"]
    copilot = next((a for a in actors if a.get("login") == COPILOT_LOGIN), None)
    if not copilot:
        available = [a.get("login") for a in actors]
        print(
            f"::error::Copilot bot ({COPILOT_LOGIN!r}) not in assignable actors. "
            f"Available: {available}. "
            f"Possible causes: Coding Agent not enabled at repo level; "
            f"PAT lacks Copilot scope; bot login renamed."
        )
        sys.exit(1)

    return copilot["id"]


def fetch_current_assignee_ids(issue_node_id: str) -> tuple[int, list[str]]:
    data = gql(
        """
        query($id: ID!) {
          node(id: $id) {
            ... on Issue {
              number
              assignees(first: 20) { nodes { id login } }
            }
          }
        }
        """,
        {"id": issue_node_id},
    )
    issue = data["node"]
    return issue["number"], [a["id"] for a in issue["assignees"]["nodes"]]


def assign_actors(issue_node_id: str, actor_ids: list[str]) -> None:
    gql(
        """
        mutation($assignableId: ID!, $actorIds: [ID!]!) {
          replaceActorsForAssignable(input: {
            assignableId: $assignableId,
            actorIds: $actorIds
          }) {
            assignable {
              ... on Issue {
                number
                assignees(first: 10) { nodes { login } }
              }
            }
          }
        }
        """,
        {"assignableId": issue_node_id, "actorIds": actor_ids},
    )


def main() -> None:
    copilot_id = find_copilot_actor_id()
    issue_number, current_ids = fetch_current_assignee_ids(ISSUE_NODE_ID)

    if copilot_id in current_ids:
        print(f"Copilot already assigned to issue #{issue_number}; nothing to do.")
        return

    new_ids = current_ids + [copilot_id]
    assign_actors(ISSUE_NODE_ID, new_ids)
    print(
        f"Assigned Copilot to issue #{issue_number} "
        f"(preserving {len(current_ids)} existing assignees)."
    )


if __name__ == "__main__":
    main()
