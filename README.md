# auto-bug-triage

Once an hour, scan Sentry across a fleet of services, file the real recurring
errors as GitHub issues with full context, and hand each one to an AI coding
agent (GitHub Copilot) that opens a **draft** PR. A human reviews every draft.
The agent never merges.

It's the boring half of bug triage — scanning, spotting the bug that fires
three times a day under a couple hundred noisier ones, filing it, starting a
fix — as a cron job. The half that needs judgment (deciding whether a fix is
right) stays with you.

Extracted and generalized from a pipeline I run in production against a fleet
of Laravel services. Full write-up:
[The boring half of bug triage is a cron job now](https://gardi.dev/articles/bug-triage-is-a-cron-job).

## What's here

```
.github/
├── workflows/
│   ├── sentry-fleet-scan.yml       # hourly cron → scan Sentry, file issues
│   ├── sentry-assign-copilot.yml   # assign Copilot when an auto-bug issue opens
│   └── copilot-setup-steps.yml     # warm dependencies before Copilot's firewall
├── scripts/
│   ├── sentry_scan.py              # the scan + dedup + file-issue logic
│   └── assign_copilot.py           # assign Copilot's bot via GraphQL
└── pull_request_template.md
fleet-config.example.yml            # per-service config; copy and edit
```

Python is stdlib + `urllib` only, plus PyYAML for the config. No framework.

## Quickstart

1. Copy the `.github/` directory into the repo you want issues filed in.
2. Create your fleet config from the example:
   ```bash
   cp fleet-config.example.yml .github/fleet-config.yml
   ```
   Edit it: set `sentry_org`, then list each service's Sentry project slug and
   its labels. (`.github/fleet-config.yml` is gitignored so a real config with
   private project names never lands in git.)
3. Set the two secrets:
   ```bash
   gh secret set SENTRY_AUTH_TOKEN --body "$SENTRY_TOKEN"   # Sentry token, read scope
   gh secret set FLEET_GH_PAT      --body "$GH_PAT"         # GitHub PAT, issues:write
   ```
4. That's it — the scan runs hourly (or trigger it now from the Actions tab via
   *Run workflow*). Adding the next service later is a config edit, not a
   rebuild.

## How it works

`sentry-fleet-scan.yml` runs on a cron (hourly at `:15`). For each project in
the config, `sentry_scan.py` pulls unresolved Sentry issues, drops anything
below that service's thresholds, and files the survivors as GitHub issues
labeled `auto-bug` — each carrying the error type, message, culprit, occurrence
count, users affected, and a link back to Sentry.

Filing an issue with the `auto-bug` label triggers `sentry-assign-copilot.yml`,
which runs `assign_copilot.py` to assign GitHub's Copilot coding agent to it.
Copilot reads the context, explores the code, and opens a **draft** PR. From
there a person decides: merge it, push back on it, or close it and finish the
fix by hand using the agent's analysis as a head start.

No person is in the loop until the review. The machine does the finding and the
first draft; the engineer does the deciding.

## The config

Thresholds are per-service, because "fires a lot" isn't one number across a
fleet. `defaults` describe a normal user-facing service; any project can
override them:

```yaml
defaults:
  min_event_count: 5         # ignore errors that fired fewer times (lifetime)
  min_users_affected: 1      # ignore errors with no associated user
  base_labels: [auto-bug, sentry]

projects:
  - name: worker
    sentry_project: worker-project
    extra_labels: [service:worker]
    min_users_affected: 0    # a queue worker's errors have no user; requiring one filters out everything

  - name: admin
    sentry_project: admin-project
    extra_labels: [service:admin]
    min_event_count: 2       # low-traffic but high-stakes (refunds, billing): catch it before the default 5
```

The right threshold is a property of what the service does. A queue worker or
MQTT ingester has no user attached to its errors, so `min_users_affected: 1`
would filter out every one — those set it to `0`. An admin panel is low-traffic
but high-stakes, so it lowers the occurrence bar. See
[`fleet-config.example.yml`](./fleet-config.example.yml) for the full shape.

## Two gotchas worth knowing (they cost me time)

**Dedup uses the List API, not Search.** Each issue embeds a `Sentry-ID`
marker, and the scan skips ids it has already filed. The first version checked
with GitHub's Search API — which has minutes-to-hours indexing lag, so an issue
filed an hour ago wasn't searchable yet, the check came back empty, and it
filed the bug again on the next run. The fix is to *list* every `auto-bug`
issue (open and closed) and build the seen-set in memory. The List API returns
what's true now, not what's been indexed since.

**The setup job must be named exactly `copilot-setup-steps`.** Copilot's sandbox
turns on an outbound firewall *before* the agent starts working, so anything it
needs from the network has to be installed first. `copilot-setup-steps.yml`
does that — but only because the job carries that exact name, which Copilot
looks for by convention. Rename it and the optimization silently disappears: no
error, the agent just spends its time losing a fight with a blocked firewall (a
five-minute fix once took sixteen). The steps in that file install a PHP + npm
stack as a worked example — **swap them for your stack**; the reusable lesson is
the job name and the before-the-firewall timing.

## Guardrails

An AI agent writing code against your repo should make you slightly nervous, so
the guardrails are the design, not a footnote:

- The agent opens **draft** PRs only. It never merges, and never pushes to a
  branch that deploys.
- A human reviews every draft before it goes anywhere.
- Copilot runs in an isolated sandbox with no access to production systems,
  databases, or secrets; every action is logged.
- The scan files issues; it never resolves or edits your Sentry.

The pipeline removes the toil of finding and starting. It doesn't touch the
judgment of deciding.

## Prerequisites & limitations

- **Sentry** with an auth token (read scope) and one project per service you
  want scanned.
- **A GitHub repository** with Actions enabled, and a PAT (`FLEET_GH_PAT`) with
  `issues:write`. A PAT is used rather than the built-in `GITHUB_TOKEN` because
  assigning the Copilot bot is org-policy dependent with the built-in token.
- **A GitHub Copilot coding-agent subscription** for the fix half. This is the
  one part that is *not* portable: assigning Copilot uses the
  `replaceActorsForAssignable` GraphQL mutation (REST silently ignores bot
  assignees), and the bot login (`copilot-swe-agent`) is a GitHub-specific
  constant in `assign_copilot.py`.
- **The scan/file half is agent-agnostic** and useful on its own — run
  `sentry_scan.py` and skip the assign workflow to get auto-filed, deduplicated,
  context-rich issues without any AI agent.
- Error tracker is **Sentry only**. No other backends, no web UI — it's
  config-over-code by design.

## Tests

Offline unit tests cover the pure logic (dedup marker round-trip, body
rendering, threshold-override resolution). The live API calls aren't mocked —
there's nothing honest to assert offline.

```bash
pip install pyyaml
python -m unittest discover -s tests
```

## License

MIT — see [LICENSE](./LICENSE).
